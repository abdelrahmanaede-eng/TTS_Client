"""Local and online auto-update support for TimeTracker.

Supports both:
1. Online sources (e.g. GitHub Releases / raw manifest URL).
2. Offline sources (local folder or UNC network share).

Manifest format (``version.json``)::

    {
      "version": "1.4.0",
      "installer": "TimeTracker_Setup.exe",
      "download_url": "https://github.com/owner/repo/releases/download/v1.4.0/TimeTracker_Setup.exe",
      "sha256": "<hex sha256 of the installer file>",
      "notes": "Optional release notes"
    }

The SHA-256 checksum is mandatory: an installer whose hash does not match the
manifest is never executed.

When ``required_update_publisher`` is set, the manifest itself must also be
signed (its ``"signature"`` field, written by ``scripts/signing.py``) by a
certificate the machine trusts and whose subject contains that publisher.
Without the pin the signature is ignored and trust stays hash-only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from time_tracker.paths import get_app_root
from time_tracker.system.http_safe import safe_https_urlopen as urlopen

logger = logging.getLogger(__name__)

MANIFEST_FILENAME = "version.json"
#: The manifest field that carries its signature (see ``manifest_signing_payload``).
MANIFEST_SIGNATURE_KEY = "signature"
SILENT_INSTALL_ARGS = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"]

# SEC-02: remote manifests and installers are HTTPS-only; a manifest hash is
# integrity, not authenticity, so cleartext HTTP is never accepted.
HTTPS_URL_RE = re.compile(r"^https://[^\s/]+(?:/[^\s]*)?$", re.IGNORECASE)
MAX_INSTALLER_BYTES = 200 * 1024 * 1024  # 200 MiB, well above a real installer

# SEC-03: anchored, digits-and-dots only — a version is also used to build a
# temp filename, so a prefix-only match would allow path traversal.
VERSION_REGEX = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?$")
GITHUB_REPO_REGEX = re.compile(r"^(?:https://github\.com/)?([a-zA-Z0-9_\-\.]+)/([a-zA-Z0-9_\-\.]+?)(?:\.git)?/?$")
RAW_GITHUB_REGEX = re.compile(r"^https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/([^?#]+)", re.IGNORECASE)


@dataclass
class UpdateInfo:
    version: str
    installer_path: Path | None = None
    download_url: str = ""
    sha256: str = ""
    notes: str = ""


def parse_version(value: str) -> tuple[int, ...]:
    """Parse ``1.2.3`` (or ``v1.2``) into a comparable tuple."""
    match = VERSION_REGEX.match((value or "").strip())
    if not match:
        return (0,)
    parts = [int(p) if p is not None else 0 for p in match.groups()]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer(remote_version: str, current_version: str) -> bool:
    """Return True if remote_version is strictly newer than current_version."""
    return parse_version(remote_version) > parse_version(current_version)


def is_valid_version(value: str) -> bool:
    """SEC-03: only a strict ``v?N[.N...]`` version is accepted from a manifest."""
    return bool(VERSION_REGEX.fullmatch((value or "").strip()))


def safe_version_slug(value: str) -> str:
    """SEC-03: filename-safe version (digits and dots only, no traversal)."""
    cleaned = (value or "").strip().lstrip("vV")
    if not is_valid_version(value):
        return "0.0.0"
    return cleaned.replace(".", "_")


def is_https_url(url: str) -> bool:
    """SEC-02: HTTPS only, with a host and no whitespace/control characters."""
    return bool(HTTPS_URL_RE.fullmatch((url or "").strip()))


def verify_authenticode(path: Path, expected_publisher: str = "") -> bool:
    """Opt-in publisher check (SEC-02). Returns True when no publisher is required.

    Hash equality proves the bytes match the manifest, not who published them.
    Callers that ship signed installers can require a valid Authenticode
    signature and, optionally, a substring match of the signer's subject.
    Unsigned builds keep the historical hash-only behaviour by passing "".
    """
    if not expected_publisher:
        return True
    if sys.platform != "win32":
        logger.warning("Authenticode verification requested on a non-Windows host; refusing update.")
        return False
    try:
        status, subject = query_signature(path)
    except Exception as exc:
        logger.warning("Authenticode verification failed: %s", exc)
        return False
    if status != "Valid":
        logger.warning("Installer Authenticode status is %r, expected Valid", status)
        return False
    if expected_publisher.lower() not in subject.lower():
        logger.warning("Installer publisher %r does not match %r", subject, expected_publisher)
        return False
    return True


#: Reads the signature state of ``%TT_SIGN_PATH%`` and prints
#: ``STATUS`` or ``STATUS<newline>SUBJECT``.
#:
#: The path travels through the environment on purpose. Arguments appended after
#: ``-Command`` are concatenated into the command *text* and executed as extra
#: statements, so ``$args`` is always empty and ``$args[0]`` is ``$null`` — the
#: previous implementation asked PowerShell for the status of nothing, got an
#: empty string back, and rejected every update. Nothing is interpolated into
#: this string, so a path with spaces or quotes cannot break it either.
_SIGNATURE_QUERY = (
    "$s = Get-AuthenticodeSignature -LiteralPath $env:TT_SIGN_PATH "
    "-ErrorAction SilentlyContinue; "
    "if ($null -eq $s) { 'Unavailable' } "
    "elseif ($s.SignerCertificate) { "
    "$s.Status.ToString() + [char]10 + $s.SignerCertificate.Subject } "
    "else { $s.Status.ToString() }"
)


def _powershell_path() -> str:
    """Absolute path to Windows PowerShell, never resolved through PATH.

    A bare ``powershell.exe`` would run whichever binary appears first on the
    search path; pinning the system copy removes that hijack surface.
    """
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = (
        Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    return str(candidate) if candidate.is_file() else "powershell.exe"


def query_signature(path: Path) -> tuple[str, str]:
    """Return ``(status, subject)`` for a file's Authenticode signature.

    ``status`` is a ``SignatureStatus`` name such as ``Valid``, ``NotSigned`` or
    ``HashMismatch``; ``subject`` is empty for anything unsigned.
    """
    env = dict(os.environ)
    env["TT_SIGN_PATH"] = str(path)
    result = subprocess.run(
        [
            _powershell_path(), "-NoProfile", "-NonInteractive",
            "-Command", _SIGNATURE_QUERY,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
    )
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    status = lines[0] if lines else "Unavailable"
    subject = lines[1] if len(lines) > 1 else ""
    return status, subject


def manifest_signing_payload(manifest: dict) -> bytes:
    """The exact bytes a manifest's ``"signature"`` field covers.

    Every field except ``signature``, sorted keys, no insignificant whitespace
    -- byte-for-byte the same rule ``scripts/signing.py`` signs with
    (``test_update_signing.py`` keeps the two in step).
    """
    body = {key: value for key, value in manifest.items() if key != MANIFEST_SIGNATURE_KEY}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


#: Verifies the signature a manifest carries. The certificate comes from the
#: manifest, so it proves nothing on its own: ``trusted`` is true only when
#: that certificate chains to a root installed on *this* machine -- which, for
#: the company's self-signed certificate, means the employee ran
#: ``certificate/Install-Certificate.cmd``. Revocation is not checked (a
#: self-signed certificate has no CRL) and the validity window is ignored: the
#: manifest is fetched fresh every time, and installers are protected by their
#: own RFC 3161 timestamps. Like ``_SIGNATURE_QUERY``, nothing is interpolated
#: into this string; all inputs travel through the environment.
_MANIFEST_VERIFY = (
    "$c = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new("
    "[Convert]::FromBase64String($env:TT_CERT)); "
    "$chain = [System.Security.Cryptography.X509Certificates.X509Chain]::new(); "
    "$chain.ChainPolicy.RevocationMode = "
    "[System.Security.Cryptography.X509Certificates.X509RevocationMode]::NoCheck; "
    "$chain.ChainPolicy.VerificationFlags = "
    "[System.Security.Cryptography.X509Certificates.X509VerificationFlags]::IgnoreNotTimeValid; "
    "$trusted = $chain.Build($c); "
    "$rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($c); "
    "$valid = $rsa.VerifyData([Convert]::FromBase64String($env:TT_PAYLOAD), "
    "[Convert]::FromBase64String($env:TT_SIG), "
    "[System.Security.Cryptography.HashAlgorithmName]::SHA256, "
    "[System.Security.Cryptography.RSASignaturePadding]::Pkcs1); "
    "ConvertTo-Json -Compress -InputObject ([pscustomobject]@{ "
    "Trusted = $trusted; Valid = $valid; "
    "Subject = if ($rsa) { $c.Subject } else { '' } })"
)


def verify_manifest_signature(manifest: dict, expected_publisher: str = "") -> bool:
    """Return True when ``manifest`` is signed by the required, trusted publisher.

    Returns True when no publisher is required (hash-only trust, the default).
    Otherwise the manifest must carry an RSA-SHA256 signature that matches its
    contents, chain to a root this machine trusts, and name the publisher.
    """
    expected = (expected_publisher or "").strip()
    if not expected:
        return True
    if not isinstance(manifest, dict):
        logger.warning("Update manifest is not an object; refusing update.")
        return False
    signature = manifest.get(MANIFEST_SIGNATURE_KEY)
    if not isinstance(signature, dict) or not signature.get("value") or not signature.get("certificate"):
        logger.warning("Update manifest carries no signature but %r is required.", expected)
        return False
    if sys.platform != "win32":
        logger.warning("Manifest signature verification requested on a non-Windows host; refusing update.")
        return False
    env = dict(os.environ)
    env["TT_CERT"] = str(signature["certificate"])
    env["TT_SIG"] = str(signature["value"])
    env["TT_PAYLOAD"] = base64.b64encode(manifest_signing_payload(manifest)).decode("ascii")
    try:
        result = subprocess.run(
            [
                _powershell_path(), "-NoProfile", "-NonInteractive",
                "-Command", _MANIFEST_VERIFY,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            env=env,
        )
        answer = json.loads((result.stdout or "").strip() or "null")
    except Exception as exc:
        logger.warning("Manifest signature verification failed: %s", exc)
        return False
    if not isinstance(answer, dict):
        logger.warning("Manifest signature verification returned no answer.")
        return False
    if not answer.get("Valid"):
        logger.warning("Manifest signature does not match the manifest contents.")
        return False
    subject = str(answer.get("Subject") or "")
    if not answer.get("Trusted"):
        logger.warning(
            "Manifest signer %r is not trusted on this machine; install the publisher's certificate.",
            subject,
        )
        return False
    if expected.lower() not in subject.lower():
        logger.warning("Manifest publisher %r does not match %r", subject, expected)
        return False
    return True


def _launch_post_update_prompt(
    installer_pid: int,
    application_path: Path,
    language: str,
    *,
    auto_relaunch: bool = False,
    cleanup_installer_path: Path | None = None,
) -> bool:
    """Show an out-of-process prompt (or auto-relaunch) after the silent installer exits.

    The script is executed directly from the installed bundle
    (``<bundle>/scripts/post_update_prompt.ps1``).  It used to be copied into
    ``%TEMP%`` and run from there, which opened a tampering window between the
    write and the execution; running the signed/installed copy closes it.
    """
    bundle_root = get_app_root()
    prompt_script = bundle_root / "scripts" / "post_update_prompt.ps1"
    if not prompt_script.is_file():
        logger.error("Post-update prompt script not found: %s", prompt_script)
        return False

    try:
        cmd = [
            _powershell_path(),
            "-NoProfile",
            "-STA",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "RemoteSigned",
            "-File",
            str(prompt_script),
            "-InstallerProcessId",
            str(installer_pid),
            "-ApplicationPath",
            str(application_path),
            "-Language",
            language if language in ("en", "ar") else "en",
        ]
        if auto_relaunch:
            cmd.append("-AutoRelaunch")
        if cleanup_installer_path is not None:
            cmd.extend(["-CleanupInstallerPath", str(cleanup_installer_path)])

        subprocess.Popen(
            cmd,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        logger.info(
            "Started post-update %s for installer process %s",
            "auto-relaunch" if auto_relaunch else "prompt",
            installer_pid,
        )
        return True
    except OSError as exc:
        logger.error("Could not start post-update prompt: %s", exc)
        return False


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected: str) -> bool:
    """Return True only if the file hash matches ``expected`` (hex, case-insensitive)."""
    expected_clean = (expected or "").strip().lower()
    if not expected_clean or len(expected_clean) != 64:
        return False
    try:
        actual = sha256_file(path).lower()
    except OSError as exc:
        logger.warning("Could not hash installer %s: %s", path, exc)
        return False
    return actual == expected_clean


def is_url(source: str) -> bool:
    """True only for a HTTPS URL (SEC-02: cleartext HTTP is never accepted)."""
    return is_https_url((source or "").strip())


def normalize_update_source(source: str) -> str:
    """Normalize a source string into either a manifest URL or local path.

    Accepts:
    - Direct manifest URL: ``https://.../version.json``
    - GitHub repository URL: ``https://github.com/owner/repo``
    - Short repo name: ``owner/repo``
    - Local directory path: ``C:\\Updates`` or ``\\\\Server\\Share``
    """
    clean = (source or "").strip()
    if not clean:
        return ""
    if clean.lower().startswith("http://"):
        logger.warning("Rejected cleartext HTTP update source (HTTPS required): %s", clean)
        return ""

    # Check if short repo format owner/repo or github url
    m = GITHUB_REPO_REGEX.match(clean)
    if m:
        owner, repo = m.groups()
        # Avoid matching local paths with single slash on windows if not github
        if "/" in clean or "github.com" in clean:
            return f"https://raw.githubusercontent.com/{owner}/{repo}/main/version.json"

    # If it's a URL ending in slash or without version.json
    if is_url(clean) and not clean.lower().endswith(".json"):
        clean = clean.rstrip("/") + "/" + MANIFEST_FILENAME

    return clean


def read_manifest(source_path: str | Path) -> dict | None:
    """Read ``version.json`` from either an online URL or a local folder.
    
    For GitHub raw URLs, queries the GitHub Contents API directly to bypass Fastly
    CDN's 5-minute caching on raw.githubusercontent.com, with fallback to direct HTTP
    fetching using cache-busting headers and query parameters.
    """
    source_str = str(source_path or "").strip()
    if not source_str:
        return None

    norm_source = normalize_update_source(source_str)

    if is_url(norm_source):
        # 1. GitHub Raw URL: bypass Fastly CDN cache by querying GitHub API directly
        m_raw = RAW_GITHUB_REGEX.match(norm_source)
        if m_raw:
            owner, repo, branch, path = m_raw.groups()
            api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}&_nocache={int(time.time())}"
            req_api = urllib.request.Request(
                api_url,
                headers={
                    "User-Agent": "TimeTracker-AutoUpdater",
                    "Accept": "application/vnd.github.raw+json",
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                },
            )
            try:
                with urlopen(req_api, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict):
                        logger.debug("Fetched fresh manifest from GitHub API for %s/%s", owner, repo)
                        return data
            except Exception as exc:
                logger.debug("GitHub API fetch fallback for %s: %s", api_url, exc)

        # 2. Direct HTTP fetch with cache-busting query parameter and headers
        sep = "&" if "?" in norm_source else "?"
        url_with_cb = f"{norm_source}{sep}_nocache={int(time.time())}"
        req = urllib.request.Request(
            url_with_cb,
            headers={
                "User-Agent": "TimeTracker-AutoUpdater",
                "Accept": "application/json",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
            },
        )
        try:
            with urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("Could not fetch remote update manifest from %s: %s", norm_source, exc)
            return None
        if not isinstance(data, dict):
            logger.warning("Remote update manifest at %s is not a JSON object", norm_source)
            return None
        return data

    # Local file path
    source = Path(source_str)
    manifest_path = source / MANIFEST_FILENAME
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        logger.info("No update manifest found at %s", manifest_path)
        return None
    except Exception as exc:
        logger.warning("Could not read update manifest %s: %s", manifest_path, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("Update manifest at %s is not a JSON object", manifest_path)
        return None
    return data


def is_plain_filename(name: str) -> bool:
    """True when ``name`` is a bare file name (no path separators, drive, ..)."""
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or ":" in name:
        return False
    if name != Path(name).name:
        return False
    return not Path(name).is_absolute()


def resolve_installer_path(source: Path, installer_name: str) -> Path | None:
    """Resolve the installer strictly inside ``source`` (P0-7).

    Returns ``None`` when the manifest name is not a plain basename or when the
    resolved path is not a direct child of the update source. This keeps a
    manifest from pointing at an arbitrary executable elsewhere on the machine.
    """
    if not is_plain_filename(installer_name):
        return None
    try:
        source_resolved = source.resolve()
        installer_path = (source_resolved / installer_name).resolve()
    except OSError as exc:
        logger.warning("Could not resolve update installer path: %s", exc)
        return None
    if installer_path.parent != source_resolved:
        return None
    return installer_path


def check_for_update(
    source_path: str | Path,
    current_version: str,
    on_reject: Callable[[str], None] | None = None,
    required_publisher: str = "",
) -> UpdateInfo | None:
    """Return an :class:`UpdateInfo` when the source holds a newer, valid release.

    Supports both online (GitHub / HTTP URL) and offline (local/UNC folder) sources.
    Returns ``None`` when the setting is empty, manifest is missing/invalid,
    the version is not newer, or the installer fails verification.
    ``required_publisher`` (from ``required_update_publisher``) additionally
    demands a signed, trusted manifest; empty keeps hash-only trust.
    """

    def _reject(reason: str) -> None:
        logger.warning("Update rejected: %s", reason)
        if on_reject is not None:
            try:
                on_reject(reason)
            except Exception as exc:
                logger.error("Update rejection callback failed: %s", exc)

    source_str = str(source_path or "").strip()
    if not source_str:
        return None

    manifest = read_manifest(source_str)
    if not manifest:
        return None

    # SEC-02: a pinned publisher must have signed the manifest itself, not
    # just the installer -- otherwise whoever can rewrite version.json can
    # still choose which (validly signed) installer every employee runs.
    if required_publisher and not verify_manifest_signature(manifest, required_publisher.strip()):
        _reject("manifest is not signed by the required publisher")
        return None

    remote_version = str(manifest.get("version") or "").strip()
    if not is_valid_version(remote_version):
        _reject(f"invalid manifest version {remote_version!r}")
        return None
    if not is_newer(remote_version, current_version):
        logger.info("Update source version %s is not newer than %s", remote_version, current_version)
        return None

    sha_expected = str(manifest.get("sha256") or "").strip().lower()
    if len(sha_expected) != 64:
        _reject("manifest has no valid SHA-256 checksum")
        return None

    norm_source = normalize_update_source(source_str)

    # 1. Online URL Source
    if is_url(norm_source):
        download_url = str(manifest.get("download_url") or "").strip()
        installer_name = str(manifest.get("installer") or "TimeTracker_Setup.exe").strip()
        if not is_plain_filename(installer_name):
            _reject(f"unsafe installer name {installer_name!r}")
            return None

        # If download_url was not explicitly given, try constructing from GitHub repo.
        # The tag keeps its dots (``v1.5.4``): ``safe_version_slug`` is for temp
        # *filenames* only, and turning the dots into underscores produced a tag
        # that does not exist (SEC-03 stays intact, the release path is fixed).
        if not download_url and "raw.githubusercontent.com" in norm_source:
            parts = norm_source.split("/")
            if len(parts) >= 5:
                owner, repo = parts[3], parts[4]
                tag = remote_version.strip().lstrip("vV")
                download_url = f"https://github.com/{owner}/{repo}/releases/download/v{tag}/{installer_name}"

        if download_url and not is_https_url(download_url):
            _reject(f"download URL must be HTTPS: {download_url!r}")
            return None

        return UpdateInfo(
            version=remote_version,
            installer_path=None,
            download_url=download_url,
            sha256=sha_expected,
            notes=str(manifest.get("notes") or ""),
        )

    # 2. Local Folder Source
    source = Path(source_str)
    installer_name = str(manifest.get("installer") or "").strip()
    if not installer_name:
        _reject("manifest has no installer filename")
        return None

    installer_path = resolve_installer_path(source, installer_name)
    if installer_path is None:
        _reject(f"unsafe installer name {installer_name!r}")
        return None

    if not installer_path.is_file():
        _reject(f"installer not found: {installer_name}")
        return None

    if not verify_sha256(installer_path, sha_expected):
        _reject("installer checksum mismatch")
        return None

    return UpdateInfo(
        version=remote_version,
        installer_path=installer_path,
        download_url="",
        sha256=sha_expected,
        notes=str(manifest.get("notes") or ""),
    )


def download_installer(
    download_url: str,
    dest_path: Path,
    expected_sha256: str,
    progress_callback: Callable[[int, int], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
) -> bool:
    """Download installer file from URL to dest_path with progress and SHA-256 verification.

    Returns True if downloaded and verified successfully.
    """
    if not download_url or not is_https_url(download_url):
        logger.error("Refusing non-HTTPS download URL: %r", download_url)
        return False

    # SEC-03: never let a manifest-controlled value write outside %TEMP%.
    try:
        temp_root = Path(tempfile.gettempdir()).resolve()
        resolved_dest = dest_path.resolve()
        if not resolved_dest.is_relative_to(temp_root):
            logger.error("Refusing download destination outside %s: %s", temp_root, resolved_dest)
            return False
    except OSError as exc:
        logger.error("Could not validate download destination: %s", exc)
        return False

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_file = dest_path.with_suffix(dest_path.suffix + ".part")

    req = urllib.request.Request(
        download_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TimeTracker-Updater",
            "Accept": "*/*",
        },
    )

    try:
        with urlopen(req, timeout=30) as resp, open(temp_file, "wb") as out_f:
            # SEC-02: a redirect to plain HTTP must not downgrade the download.
            geturl = getattr(resp, "geturl", None)
            final_url = geturl() if callable(geturl) else None
            if isinstance(final_url, str) and not is_https_url(final_url):
                logger.error("Download redirected to a non-HTTPS URL: %s", final_url)
                out_f.close()
                temp_file.unlink(missing_ok=True)
                return False

            total_size = int(resp.headers.get("Content-Length") or 0)
            if total_size > MAX_INSTALLER_BYTES:
                logger.error("Installer too large (%d bytes); refusing download", total_size)
                out_f.close()
                temp_file.unlink(missing_ok=True)
                return False
            downloaded = 0
            hasher = hashlib.sha256()

            while chunk := resp.read(64 * 1024):
                downloaded += len(chunk)
                if downloaded > MAX_INSTALLER_BYTES:
                    logger.error("Installer exceeded %d bytes; aborting download", MAX_INSTALLER_BYTES)
                    out_f.close()
                    temp_file.unlink(missing_ok=True)
                    return False
                if cancel_flag and cancel_flag():
                    logger.info("Download cancelled by user.")
                    out_f.close()
                    if temp_file.exists():
                        temp_file.unlink()
                    return False

                out_f.write(chunk)
                hasher.update(chunk)

                if progress_callback:
                    try:
                        progress_callback(downloaded, total_size)
                    except Exception:
                        logger.debug("Ignored exception on a best-effort path", exc_info=True)

        # Verify checksum
        actual_hash = hasher.hexdigest().lower()
        expected_clean = (expected_sha256 or "").strip().lower()

        if expected_clean and actual_hash != expected_clean:
            logger.error("Downloaded file checksum mismatch: got %s, expected %s", actual_hash, expected_clean)
            if temp_file.exists():
                temp_file.unlink()
            return False

        if dest_path.exists():
            dest_path.unlink()
        temp_file.rename(dest_path)
        logger.info("Installer downloaded and verified successfully: %s", dest_path)
        return True

    except Exception as exc:
        logger.error("Download failed from %s: %s", download_url, exc)
        if temp_file.exists():
            try:
                temp_file.unlink()
            except OSError:
                pass
        return False


def launch_installer(
    target: UpdateInfo | Path | str,
    sha256: str = "",
    required_publisher: str = "",
    prompt_after_install: bool = False,
    language: str = "en",
    auto_relaunch: bool = False,
    cleanup_temp_installer: bool = False,
) -> bool:
    """Re-verify checksum (and optionally Authenticode) then launch silently."""
    if isinstance(target, UpdateInfo):
        installer_path = target.installer_path
        expected_sha = target.sha256
    else:
        installer_path = Path(target)
        expected_sha = sha256

    if installer_path is None or not installer_path.is_file():
        logger.error("Installer executable not found: %s", installer_path)
        return False

    if expected_sha and not verify_sha256(installer_path, expected_sha):
        logger.error("Installer checksum changed after verification; aborting update.")
        return False

    # SEC-02: opt-in authenticity check. Unsigned builds keep hash-only trust.
    if not verify_authenticode(installer_path, (required_publisher or "").strip()):
        logger.error("Installer publisher verification failed; aborting update.")
        return False

    cleanup_path: Path | None = None
    if cleanup_temp_installer:
        try:
            temp_root = Path(tempfile.gettempdir()).resolve()
            resolved_installer = installer_path.resolve()
            if resolved_installer.is_relative_to(temp_root):
                cleanup_path = resolved_installer
        except OSError:
            cleanup_path = None

    try:
        installer_process = subprocess.Popen(
            [str(installer_path), *SILENT_INSTALL_ARGS],
            close_fds=True,
        )
        logger.info("Launched silent installer: %s", installer_path)
        if auto_relaunch:
            _launch_post_update_prompt(
                installer_process.pid,
                Path(sys.executable).resolve(),
                language,
                auto_relaunch=True,
                cleanup_installer_path=cleanup_path,
            )
        elif prompt_after_install:
            _launch_post_update_prompt(
                installer_process.pid,
                Path(sys.executable).resolve(),
                language,
            )
        return True
    except Exception as exc:
        logger.error("Could not launch installer %s: %s", installer_path, exc)
        return False
