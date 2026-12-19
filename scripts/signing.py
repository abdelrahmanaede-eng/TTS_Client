"""Build-time code-signing helper for TimeTracker.

This module is the single place that answers the questions the release
pipeline keeps asking:

1. *Which certificate should this build use?* -- ``resolve_certificate()``
   reads ``signing.json`` (git-ignored), then the environment, then falls back
   to scanning the certificate store for anything with a Code Signing EKU.
2. *Is the installer we are about to publish actually signed?* --
   ``signature_info()`` shells out to ``Get-AuthenticodeSignature`` and returns
   the status and the signer subject.
3. *Would publishing it break every installed client?* -- ``release_guard()``
   compares the signature against ``required_update_publisher``. When that
   setting is pinned, the updater refuses any installer whose publisher does
   not match, so shipping an unsigned build would strand every employee on the
   old version with no way forward.
4. *Where does a certificate come from in the first place?* --
   ``bootstrap`` creates a free self-signed Code Signing certificate, exports
   its public half into ``certificate/`` (the folder sent to employees) and
   records the thumbprint in ``signing.json``.
5. *Sign a release in one step.* -- ``sign`` signs ``TimeTracker.exe``,
   ``TimeTracker_Setup.exe`` and the update manifest ``dist/version.json``.

Why the timestamp matters: ``signtool sign`` without ``/tr`` produces a
signature that stops being valid the moment the certificate expires, so every
installer ever published would start failing ``Get-AuthenticodeSignature``
(``NotTimeValid``) on that day. Every signing call here passes an RFC 3161
timestamp server for that reason.

Why the manifest carries its own signature: ``signtool`` only signs PE files,
so ``version.json`` gets a detached RSA signature embedded in its
``"signature"`` field. It covers every other field of the manifest, in a
canonical JSON form (``manifest_signing_payload``). A client that pins
``required_update_publisher`` verifies it before trusting the hash, which
closes the last gap -- an attacker who can rewrite the manifest can no longer
point every employee at a different installer.

Usage (called by ``build_installer.bat`` and ``upload_release.py``)::

    python scripts/signing.py bootstrap        # once: create the self-signed certificate
    python scripts/signing.py trust            # once: trust it on this build machine
    python scripts/signing.py sign             # exe + Setup.exe + version.json
    python scripts/signing.py manifest         # rewrite a signed dist/version.json
    python scripts/signing.py backup-key       # password-protected .pfx backup
    python scripts/signing.py doctor           # full state report
    python scripts/signing.py resolve          # THUMBPRINT=... / SUBJECT=...
    python scripts/signing.py verify <file>    # exit 0 only when Valid
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

#: Where the operator's certificate configuration lives. Deliberately outside
#: git: it holds a thumbprint that only means something on the build machine.
SIGNING_CONFIG_PATH = PROJECT_DIR / "signing.json"

#: The folder sent to employees: the public half of the certificate plus the
#: scripts that install it. Nothing private is ever written here.
CERTIFICATE_DIR = PROJECT_DIR / "certificate"
PUBLIC_CERT_PATH = CERTIFICATE_DIR / "Bussma-CodeSigning.cer"
CERTIFICATE_INSTALLER = CERTIFICATE_DIR / "install_certificate.ps1"

#: Identity of the self-signed certificate. ``publisher`` is the string to pin
#: in ``required_update_publisher`` once signing works.
DEFAULT_CERT_SUBJECT = "CN=Bussma EA, O=Bussma, C=EG"
DEFAULT_CERT_YEARS = 10

#: Where ``backup-key`` puts the password-protected private key. Never inside
#: ``certificate/``, because that folder is sent to employees.
KEY_BACKUP_DIR = PROJECT_DIR / "keys"

DIST_DIR = PROJECT_DIR / "dist"
APP_EXE = DIST_DIR / "TimeTracker" / "TimeTracker.exe"
INSTALLER_EXE = DIST_DIR / "TimeTracker_Setup.exe"
LOCAL_MANIFEST = DIST_DIR / "version.json"

#: Field ``sign_manifest()`` adds to a manifest and ``manifest_signing_payload``
#: leaves out of the signed bytes.
MANIFEST_SIGNATURE_KEY = "signature"
MANIFEST_SIGNATURE_ALGORITHM = "RSASSA-PKCS1-v1_5-SHA256"

#: DigiCert's RFC 3161 endpoint. Public, free, and the one every CA documents.
DEFAULT_TIMESTAMP_URL = "http://timestamp.digicert.com"

#: Un-versioned Windows SDK locations. Versioned folders (``10.0.26100.0``)
#: are scanned separately, newest first.
SIGNTOOL_CANDIDATES = (
    r"%ProgramFiles(x86)%\Windows Kits\10\bin\x64\signtool.exe",
    r"%ProgramFiles%\Windows Kits\10\bin\x64\signtool.exe",
)
SIGNTOOL_SDK_DIRS = (
    r"%ProgramFiles(x86)%\Windows Kits\10\bin",
    r"%ProgramFiles%\Windows Kits\10\bin",
)


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------


def load_signing_config() -> dict:
    """Read ``signing.json``, or an empty dict when it is absent/broken.

    A malformed file is not an error: the caller treats "no configuration" and
    "unreadable configuration" the same way -- build unsigned and say so.
    """
    try:
        raw = json.loads(SIGNING_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_signing_config(updates: dict) -> dict:
    """Merge ``updates`` into ``signing.json`` and return the result."""
    config = load_signing_config()
    config.update(updates)
    SIGNING_CONFIG_PATH.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config


def required_publisher() -> str:
    """The publisher string the shipped client demands, or ``""``.

    Read from ``DEFAULT_CONFIG`` because that is what gets frozen into the exe;
    reading the dataclass default instead would ignore an operator override.
    """
    try:
        from time_tracker.core.config import DEFAULT_CONFIG
    except Exception:
        return ""
    return str(DEFAULT_CONFIG.get("required_update_publisher") or "").strip()


def timestamp_url() -> str:
    """Timestamp authority to use, overridable for an air-gapped CA."""
    configured = str(load_signing_config().get("timestamp_url") or "").strip()
    return configured or DEFAULT_TIMESTAMP_URL


def app_version() -> str:
    """``APP_VERSION`` from config.py, falling back to the manifest on disk."""
    try:
        from time_tracker.core.config import APP_VERSION
        return str(APP_VERSION)
    except Exception:
        return str(_read_json(LOCAL_MANIFEST).get("version") or "")


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def sha256_file(path: Path) -> str:
    """Hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest().lower()


def common_name(subject: str) -> str:
    """``CN=...`` out of an X.509 subject, or the whole subject when absent."""
    match = re.search(r"(?:^|,\s*)CN=([^,]+)", subject or "")
    return match.group(1).strip() if match else (subject or "").strip()


# ----------------------------------------------------------------------
# Certificate discovery
# ----------------------------------------------------------------------


def _sdk_version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", path.parent.parent.name))


def find_signtool() -> str | None:
    """Locate ``signtool.exe`` on PATH or in the Windows SDK.

    The SDK installs into a versioned folder (``bin\\10.0.26100.0\\x64``) and
    only the newest ones also get an un-versioned copy, so both are checked.
    """
    found = shutil.which("signtool")
    if found:
        return found
    for candidate in SIGNTOOL_CANDIDATES:
        expanded = Path(os.path.expandvars(candidate))
        if expanded.is_file():
            return str(expanded)
    versioned = []
    for root in SIGNTOOL_SDK_DIRS:
        versioned.extend(Path(os.path.expandvars(root)).glob("*/x64/signtool.exe"))
    versioned = [path for path in versioned if path.is_file()]
    if not versioned:
        return None
    versioned.sort(key=_sdk_version_key, reverse=True)
    return str(versioned[0])


def _powershell_path() -> str:
    """Absolute path to Windows PowerShell, never resolved through PATH."""
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.is_file() else "powershell.exe"


def _powershell(
    script: str,
    payload: str | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float = 60,
) -> subprocess.CompletedProcess:
    """Run a short PowerShell snippet, handing data over through the environment.

    Arguments appended after ``-Command`` are concatenated into the command text
    and executed as extra statements, so ``$args`` is always empty. Passing the
    value as ``TT_SIGN_PATH`` instead keeps the script a constant, which also
    means a path containing spaces, quotes or ``$`` cannot corrupt it.
    """
    env = dict(os.environ)
    if payload is not None:
        env["TT_SIGN_PATH"] = payload
    if env_extra:
        env.update({key: str(value) for key, value in env_extra.items()})
    return subprocess.run(
        [_powershell_path(), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
    )


def _powershell_json(script: str, env_extra: dict[str, str] | None = None) -> dict | None:
    """Run ``script`` and return the JSON object it printed, or ``None``."""
    result = _powershell(script, env_extra=env_extra)
    if result.returncode != 0 or not (result.stdout or "").strip():
        return None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def list_code_signing_certs() -> list[dict]:
    """Every certificate in the user and machine stores with a Code Signing EKU.

    ``-CodeSigningCert`` filters on the enhanced key usage, so a random TLS
    certificate is never offered as a signing candidate.
    """
    script = (
        "$certs = @(Get-ChildItem Cert:\\CurrentUser\\My, Cert:\\LocalMachine\\My "
        "-CodeSigningCert -ErrorAction SilentlyContinue | "
        "Where-Object { $_.HasPrivateKey } | "
        "Select-Object Thumbprint, Subject, "
        "@{n='NotAfter';e={$_.NotAfter.ToString('yyyy-MM-dd')}}); "
        "if ($certs.Count -eq 0) { '[]' } else { "
        "ConvertTo-Json -InputObject $certs -Compress }"
    )
    result = _powershell(script)
    if result.returncode != 0 or not (result.stdout or "").strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return []
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        return []
    return [entry for entry in payload if isinstance(entry, dict) and entry.get("Thumbprint")]


def resolve_certificate() -> dict | None:
    """Pick the certificate for this build.

    Precedence, most specific first:

    1. ``SIGN_CERT_THUMBPRINT`` -- an operator overriding one build.
    2. ``signing.json`` ``thumbprint`` -- the machine's standing choice.
    3. Auto-detect -- exactly one Code Signing certificate in the stores.

    Step 3 refuses to guess between several candidates. Signing with the wrong
    identity is worse than not signing: the installer would carry a publisher
    the updater does not expect, and every client would reject the update.
    """
    certs = list_code_signing_certs()
    by_thumbprint = {
        str(cert.get("Thumbprint") or "").replace(" ", "").upper(): cert for cert in certs
    }

    wanted = str(os.environ.get("SIGN_CERT_THUMBPRINT") or "").strip()
    if not wanted:
        wanted = str(load_signing_config().get("thumbprint") or "").strip()
    if wanted:
        normalized = wanted.replace(" ", "").upper()
        cert = by_thumbprint.get(normalized)
        if cert is None:
            return None
        return {
            "thumbprint": normalized,
            "subject": str(cert.get("Subject") or ""),
            "not_after": str(cert.get("NotAfter") or ""),
            "source": "configured",
        }

    if len(certs) == 1:
        cert = certs[0]
        return {
            "thumbprint": str(cert.get("Thumbprint") or "").replace(" ", "").upper(),
            "subject": str(cert.get("Subject") or ""),
            "not_after": str(cert.get("NotAfter") or ""),
            "source": "auto",
        }
    return None


# ----------------------------------------------------------------------
# Creating the self-signed certificate
# ----------------------------------------------------------------------

#: Creates a Code Signing certificate (or reuses one with the same subject),
#: exports its public half to ``%TT_CER_OUT%`` and prints its details as JSON.
#: Everything that varies travels through the environment; the script stays a
#: constant so a subject containing quotes cannot break it.
_CREATE_CERT_SCRIPT = r"""
$cert = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert -ErrorAction SilentlyContinue |
    Where-Object { $_.Subject -eq $env:TT_SUBJECT } |
    Sort-Object NotAfter -Descending | Select-Object -First 1
if (-not $cert) {
    $cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject $env:TT_SUBJECT `
        -KeyUsage DigitalSignature -KeyAlgorithm RSA -KeyLength 2048 -HashAlgorithm SHA256 `
        -CertStoreLocation Cert:\CurrentUser\My -KeyExportPolicy Exportable `
        -NotAfter (Get-Date).AddYears([int]$env:TT_YEARS) -FriendlyName 'Bussma TimeTracker Code Signing'
}
Export-Certificate -Cert $cert -FilePath $env:TT_CER_OUT -Type CERT | Out-Null
[pscustomobject]@{
    thumbprint = $cert.Thumbprint
    subject    = $cert.Subject
    not_after  = $cert.NotAfter.ToString('yyyy-MM-dd')
} | ConvertTo-Json -Compress
"""


def create_self_signed_certificate(
    subject: str = DEFAULT_CERT_SUBJECT, years: int = DEFAULT_CERT_YEARS
) -> dict | None:
    """Create (or reuse) the self-signed certificate and write ``signing.json``.

    The private key is generated inside ``Cert:\\CurrentUser\\My`` and never
    leaves it here; only the public ``.cer`` goes into ``certificate/``.
    Returns the certificate details, or ``None`` when PowerShell refused.
    """
    CERTIFICATE_DIR.mkdir(parents=True, exist_ok=True)
    details = _powershell_json(
        _CREATE_CERT_SCRIPT,
        {
            "TT_SUBJECT": subject,
            "TT_YEARS": years,
            "TT_CER_OUT": str(PUBLIC_CERT_PATH),
        },
    )
    if not details or not details.get("thumbprint"):
        return None
    thumbprint = str(details["thumbprint"]).replace(" ", "").upper()
    save_signing_config(
        {
            "thumbprint": thumbprint,
            "subject": str(details.get("subject") or subject),
            "publisher": common_name(str(details.get("subject") or subject)),
            "self_signed": True,
            "created": datetime.now().strftime("%Y-%m-%d"),
            "timestamp_url": timestamp_url(),
        }
    )
    return {
        "thumbprint": thumbprint,
        "subject": str(details.get("subject") or subject),
        "not_after": str(details.get("not_after") or ""),
        "source": "self-signed",
    }


def trust_certificate_on_this_machine() -> tuple[bool, str]:
    """Run ``certificate/install_certificate.ps1`` elevated on this machine.

    ``Get-AuthenticodeSignature`` only answers ``Valid`` when the root is in a
    trusted store, so the build machine has to trust its own certificate before
    ``verify`` can mean anything. The elevation prompt is the operator's
    consent; declining it is reported, not worked around.
    """
    if not CERTIFICATE_INSTALLER.is_file() or not PUBLIC_CERT_PATH.is_file():
        return False, f"{CERTIFICATE_DIR} is incomplete; run: python scripts/signing.py bootstrap"
    script = (
        "$a = '-NoProfile -ExecutionPolicy Bypass -File \"' + $env:TT_INSTALLER + '\" -Elevated'; "
        "try { $p = Start-Process -FilePath $env:TT_PS -ArgumentList $a -Verb RunAs -Wait -PassThru; "
        "exit $p.ExitCode } catch { exit 5 }"
    )
    result = _powershell(
        script,
        env_extra={"TT_INSTALLER": str(CERTIFICATE_INSTALLER), "TT_PS": _powershell_path()},
        timeout=600,
    )
    if result.returncode == 0:
        return True, "trusted in LocalMachine\\Root and LocalMachine\\TrustedPublisher"
    if result.returncode == 5:
        return False, "administrator permission was declined; run certificate\\Install-Certificate.cmd instead"
    return False, f"installer exited with code {result.returncode}: {(result.stderr or '').strip()}"


# ----------------------------------------------------------------------
# Manifest (version.json) signature
# ----------------------------------------------------------------------


def manifest_signing_payload(manifest: dict) -> bytes:
    """The exact bytes a manifest signature covers.

    Every field except ``signature``, with sorted keys and no insignificant
    whitespace, so two serialisations of the same manifest sign the same way.
    """
    body = {key: value for key, value in manifest.items() if key != MANIFEST_SIGNATURE_KEY}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


#: Signs ``%TT_PAYLOAD%`` with the private key of ``%TT_THUMBPRINT%`` and prints
#: the signature and the public certificate as JSON.
_MANIFEST_SIGN_SCRIPT = r"""
$cert = Get-Item ('Cert:\CurrentUser\My\' + $env:TT_THUMBPRINT) -ErrorAction SilentlyContinue
if (-not $cert) { $cert = Get-Item ('Cert:\LocalMachine\My\' + $env:TT_THUMBPRINT) -ErrorAction SilentlyContinue }
if (-not $cert) { exit 2 }
$bytes = [Convert]::FromBase64String($env:TT_PAYLOAD)
$rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($cert)
if (-not $rsa) { exit 2 }
$digest = [System.Security.Cryptography.HashAlgorithmName]::SHA256
$padding = [System.Security.Cryptography.RSASignaturePadding]::Pkcs1
$signature = $rsa.SignData($bytes, $digest, $padding)
[pscustomobject]@{
    value       = [Convert]::ToBase64String($signature)
    certificate = [Convert]::ToBase64String($cert.RawData)
} | ConvertTo-Json -Compress
"""

#: Checks the signature carried by a manifest. ``trusted`` means the embedded
#: certificate chains to a root this machine trusts -- which, for a self-signed
#: certificate, is exactly "the employee installed certificate/Bussma-CodeSigning.cer".
#: Revocation is not checked (a self-signed certificate has no CRL) and the
#: validity window is ignored: a manifest is always fetched fresh, and the
#: Authenticode timestamps protect the installers after the certificate expires.
_MANIFEST_VERIFY_SCRIPT = r"""
$cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new(
    [Convert]::FromBase64String($env:TT_CERT))
$chain = [System.Security.Cryptography.X509Certificates.X509Chain]::new()
$chain.ChainPolicy.RevocationMode = [System.Security.Cryptography.X509Certificates.X509RevocationMode]::NoCheck
$chain.ChainPolicy.VerificationFlags = [System.Security.Cryptography.X509Certificates.X509VerificationFlags]::IgnoreNotTimeValid
$trusted = $chain.Build($cert)
$rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($cert)
$valid = $rsa.VerifyData(
    [Convert]::FromBase64String($env:TT_PAYLOAD),
    [Convert]::FromBase64String($env:TT_SIG),
    [System.Security.Cryptography.HashAlgorithmName]::SHA256,
    [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
[pscustomobject]@{ trusted = $trusted; valid = $valid; subject = $cert.Subject } | ConvertTo-Json -Compress
"""


def sign_manifest(manifest: dict) -> dict | None:
    """Return the ``"signature"`` field for ``manifest``, or ``None``.

    ``None`` means "no certificate on this machine" -- the caller then
    publishes an unsigned manifest, which is what every build did before.
    """
    cert = resolve_certificate()
    if cert is None:
        return None
    encoded = base64.b64encode(manifest_signing_payload(manifest)).decode("ascii")
    answer = _powershell_json(
        _MANIFEST_SIGN_SCRIPT,
        {"TT_THUMBPRINT": cert["thumbprint"], "TT_PAYLOAD": encoded},
    )
    if not answer or not answer.get("value") or not answer.get("certificate"):
        return None
    return {
        "algorithm": MANIFEST_SIGNATURE_ALGORITHM,
        "thumbprint": cert["thumbprint"],
        "certificate": str(answer["certificate"]),
        "value": str(answer["value"]),
    }


def verify_manifest_signature(manifest: dict, expected_publisher: str = "") -> tuple[bool, str]:
    """Whether ``manifest`` carries a trustworthy signature. Returns ``(ok, reason)``."""
    signature = manifest.get(MANIFEST_SIGNATURE_KEY)
    if not isinstance(signature, dict) or not signature.get("value") or not signature.get("certificate"):
        return False, "manifest carries no signature"
    encoded = base64.b64encode(manifest_signing_payload(manifest)).decode("ascii")
    answer = _powershell_json(
        _MANIFEST_VERIFY_SCRIPT,
        {"TT_CERT": signature["certificate"], "TT_SIG": signature["value"], "TT_PAYLOAD": encoded},
    )
    if answer is None:
        return False, "manifest signature could not be checked on this machine"
    if not answer.get("valid"):
        return False, "manifest signature does not match its contents"
    subject = str(answer.get("subject") or "")
    if not answer.get("trusted"):
        return False, (
            f"manifest signer {subject!r} is not trusted on this machine "
            "(install certificate/Bussma-CodeSigning.cer)"
        )
    if expected_publisher and expected_publisher.strip().lower() not in subject.lower():
        return False, f"manifest is signed by {subject!r}, which does not contain {expected_publisher!r}"
    return True, f"manifest signed by {subject}"


def write_local_manifest(notes: str | None = None) -> dict:
    """(Re)write ``dist/version.json`` so it describes the installer on disk.

    The hash is computed *after* signing, because ``signtool`` changes the
    file. Calling this at the end of ``sign_release`` is what keeps the
    manifest honest.
    """
    if not INSTALLER_EXE.is_file():
        raise FileNotFoundError(f"installer not found: {INSTALLER_EXE}")
    previous = _read_json(LOCAL_MANIFEST)
    info = signature_info(INSTALLER_EXE)
    manifest = {
        "version": app_version(),
        "installer": INSTALLER_EXE.name,
        "sha256": sha256_file(INSTALLER_EXE),
        "signed": info["status"] == "Valid",
        "publisher": info["subject"],
        "notes": previous.get("notes", "") if notes is None else notes,
    }
    signature = sign_manifest(manifest)
    if signature:
        manifest[MANIFEST_SIGNATURE_KEY] = signature
    LOCAL_MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


# ----------------------------------------------------------------------
# Signing and verification
# ----------------------------------------------------------------------


def sign_file(path: Path, thumbprint: str, url: str | None = None) -> bool:
    """Sign ``path`` in place, with an RFC 3161 timestamp. True on success.

    Prefers ``signtool``; when the Windows SDK is not installed it falls back
    to ``Set-AuthenticodeSignature``, which ships with Windows itself.
    """
    tsa = url or timestamp_url()
    signtool = find_signtool()
    if signtool is not None:
        result = subprocess.run(
            [
                signtool, "sign",
                "/fd", "SHA256",
                "/sha1", thumbprint,
                "/tr", tsa,
                "/td", "SHA256",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
        return result.returncode == 0
    return _sign_with_powershell(path, thumbprint, tsa)


#: Signs ``%TT_SIGN_PATH%`` without the Windows SDK. Prints the resulting
#: ``SignatureStatus``; ``NotSigned`` means nothing was written. Whether the
#: chain is trusted is ``signature_info``'s job (a self-signed root reports
#: ``UnknownError`` on a machine that has not installed it yet).
_SIGN_WITH_POWERSHELL = r"""
$cert = Get-Item ('Cert:\CurrentUser\My\' + $env:TT_THUMBPRINT) -ErrorAction SilentlyContinue
if (-not $cert) { $cert = Get-Item ('Cert:\LocalMachine\My\' + $env:TT_THUMBPRINT) -ErrorAction SilentlyContinue }
if (-not $cert) { exit 2 }
$params = @{ FilePath = $env:TT_SIGN_PATH; Certificate = $cert; HashAlgorithm = 'SHA256' }
if ($env:TT_TSA) { $params.TimestampServer = $env:TT_TSA }
$signature = Set-AuthenticodeSignature @params
$signature.Status.ToString()
"""

_PS_SIGN_FAILURES = {"", "NotSigned", "HashMismatch"}


def _sign_with_powershell(path: Path, thumbprint: str, tsa: str) -> bool:
    result = _powershell(
        _SIGN_WITH_POWERSHELL,
        payload=str(path),
        env_extra={"TT_THUMBPRINT": thumbprint, "TT_TSA": tsa},
        timeout=180,
    )
    status = (result.stdout or "").strip().splitlines()
    status = status[-1].strip() if status else ""
    return result.returncode == 0 and status not in _PS_SIGN_FAILURES


def signature_info(path: Path) -> dict:
    """Return ``{status, subject, thumbprint}`` for a signed (or unsigned) file.

    ``status`` is the ``SignatureStatus`` enum name. Only ``Valid`` means the
    file is intact *and* its certificate chains to a root this machine trusts
    *and* the timestamp is inside the certificate's lifetime.
    """
    script = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:TT_SIGN_PATH; "
        "ConvertTo-Json -Compress -InputObject ([pscustomobject]@{ "
        "Status = $s.Status.ToString(); "
        "Subject = if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }; "
        "Thumbprint = if ($s.SignerCertificate) { $s.SignerCertificate.Thumbprint } else { '' } })"
    )
    result = _powershell(script, str(path))
    if result.returncode != 0 or not (result.stdout or "").strip():
        return {"status": "Unavailable", "subject": "", "thumbprint": ""}
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return {"status": "Unavailable", "subject": "", "thumbprint": ""}
    if not isinstance(payload, dict):
        return {"status": "Unavailable", "subject": "", "thumbprint": ""}
    return {
        "status": str(payload.get("Status") or "Unknown"),
        "subject": str(payload.get("Subject") or ""),
        "thumbprint": str(payload.get("Thumbprint") or ""),
    }


def already_signed_by(path: Path, thumbprint: str) -> bool:
    """Whether ``path`` already carries a usable signature from ``thumbprint``.

    An untrusted root counts -- the bytes are signed, the machine just has not
    installed the certificate yet (Windows reports that as ``NotTrusted`` or,
    for a self-signed root, ``UnknownError``). Re-signing would only replace
    one good signature with another and change the installer's hash for
    nothing.
    """
    info = signature_info(path)
    signed = info["thumbprint"].replace(" ", "").upper() == thumbprint.replace(" ", "").upper()
    return signed and info["status"] in {"Valid", "NotTrusted", "UnknownError"}


def sign_release(include_manifest: bool = True, notes: str | None = None) -> dict:
    """Sign everything a release consists of, in one call.

    Order: ``TimeTracker.exe`` (the app the installer unpacks), then
    ``TimeTracker_Setup.exe`` (what employees run), then the manifest -- last,
    because its hash must describe the signed installer.

    Returns a report: ``certificate``, ``signed``, ``skipped``, ``failed`` and
    ``manifest`` ("signed" / "unsigned" / ""). Never raises for a missing or
    unusable certificate; the caller decides what that means for a build.
    """
    report: dict = {"certificate": None, "signed": [], "skipped": [], "failed": [], "manifest": ""}
    cert = resolve_certificate()
    if cert is None:
        report["failed"].append("no signing certificate on this machine (run: python scripts/signing.py doctor)")
        return report
    report["certificate"] = cert
    thumbprint = cert["thumbprint"]

    for path, required in ((APP_EXE, False), (INSTALLER_EXE, True)):
        if not path.is_file():
            if required:
                report["failed"].append(f"not found: {path}")
            else:
                report["skipped"].append(f"{path.name} not built")
            continue
        if already_signed_by(path, thumbprint):
            report["skipped"].append(f"{path.name} (already signed)")
        elif sign_file(path, thumbprint):
            report["signed"].append(path.name)
        else:
            report["failed"].append(f"signing failed: {path}")

    if include_manifest:
        try:
            manifest = write_local_manifest(notes)
        except OSError as exc:
            report["failed"].append(f"manifest: {exc}")
        else:
            report["manifest"] = "signed" if MANIFEST_SIGNATURE_KEY in manifest else "unsigned"
    return report


def publisher_matches(subject: str, expected: str) -> bool:
    """Whether a signer subject satisfies the configured publisher string.

    Substring, case-insensitive -- the same rule the shipped updater applies, so
    the build-time guard cannot disagree with the client at run time.
    """
    expected = (expected or "").strip().lower()
    if not expected:
        return True
    return expected in (subject or "").lower()


def release_guard(path: Path) -> tuple[bool, str]:
    """Decide whether this installer is safe to publish. Returns ``(ok, reason)``.

    The failure this exists to prevent: ``required_update_publisher`` is pinned,
    a build goes out unsigned (or signed by the wrong certificate), and every
    installed client refuses the update with "publisher mismatch". There is no
    remote way back from that -- the user is stuck on the old version.
    """
    expected = required_publisher()
    info = signature_info(path)
    if not expected:
        return True, "no publisher pinned; hash-only trust"
    if info["status"] != "Valid":
        return False, (
            f"required_update_publisher is {expected!r} but the installer signature is "
            f"{info['status']!r}. Every installed client would reject this update."
        )
    if not publisher_matches(info["subject"], expected):
        return False, (
            f"installer is signed by {info['subject']!r}, which does not contain "
            f"{expected!r}. Every installed client would reject this update."
        )
    return True, f"signed by {info['subject']}"


def backup_private_key(destination: Path | None = None, password: str | None = None) -> Path | None:
    """Export the signing certificate with its private key as a password-protected ``.pfx``.

    The key normally lives only in the build machine's certificate store. If
    that machine dies without this file, no future build can produce an update
    the installed clients accept. The password is prompted for when not given.
    """
    cert = resolve_certificate()
    if cert is None:
        return None
    destination = destination or KEY_BACKUP_DIR / f"Bussma-CodeSigning-{cert['thumbprint'][:8]}.pfx"
    if not destination.is_absolute():
        destination = PROJECT_DIR / destination
    if CERTIFICATE_DIR in destination.parents:
        raise ValueError("the private key backup must not be written into certificate/ (that folder is sent to employees)")
    if password is None:
        password = getpass.getpass("Password for the .pfx backup: ")
        if password != getpass.getpass("Repeat password: ") or not password:
            raise ValueError("passwords do not match or are empty")
    destination.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "$cert = Get-Item ('Cert:\\CurrentUser\\My\\' + $env:TT_THUMBPRINT) -ErrorAction SilentlyContinue; "
        "if (-not $cert) { $cert = Get-Item ('Cert:\\LocalMachine\\My\\' + $env:TT_THUMBPRINT) -ErrorAction SilentlyContinue }; "
        "if (-not $cert) { exit 2 }; "
        "if (Test-Path -LiteralPath $env:TT_PFX_OUT) { exit 3 }; "
        "$secret = ConvertTo-SecureString $env:TT_PFX_PW -AsPlainText -Force; "
        "Export-PfxCertificate -Cert $cert -FilePath $env:TT_PFX_OUT -Password $secret | Out-Null"
    )
    result = _powershell(
        script,
        env_extra={"TT_THUMBPRINT": cert["thumbprint"], "TT_PFX_OUT": str(destination), "TT_PFX_PW": password},
    )
    return destination if result.returncode == 0 else None


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


def _cmd_doctor() -> int:
    """Print the whole signing situation and what to do about it."""
    print("TimeTracker code signing\n" + "=" * 52)

    signtool = find_signtool()
    print(f"signtool.exe      : {signtool or 'not found (will fall back to Set-AuthenticodeSignature)'}")

    config = load_signing_config()
    if config:
        kind = "self-signed" if config.get("self_signed") else "CA-issued"
        print(f"signing.json      : {SIGNING_CONFIG_PATH} ({kind})")
    else:
        print(f"signing.json      : absent -- run: python scripts/signing.py bootstrap")

    cert = resolve_certificate()
    if cert:
        print(f"certificate       : {cert['thumbprint']}")
        print(f"  subject         : {cert['subject']}")
        print(f"  valid until     : {cert['not_after']}")
        print(f"  chosen by       : {cert['source']}")
    else:
        certs = list_code_signing_certs()
        print(f"certificate       : NOT RESOLVED ({len(certs)} candidate(s) in the stores)")
        for entry in certs:
            print(f"  - {entry.get('Thumbprint')}  {entry.get('Subject')}")

    if PUBLIC_CERT_PATH.is_file():
        print(f"employee kit      : {CERTIFICATE_DIR} (send this folder to employees)")
    else:
        print("employee kit      : not exported")

    expected = required_publisher()
    print(f"required_publisher: {expected or '(empty -- hash-only trust)'}")
    if expected and not cert:
        print("  WARNING: the client demands a signature but this machine cannot sign.")
        print("           A build from here would strand every installed client.")

    installer = INSTALLER_EXE
    if installer.is_file():
        info = signature_info(installer)
        print(f"dist installer    : {info['status']}  {info['subject']}")
    else:
        print("dist installer    : not built yet")
    if LOCAL_MANIFEST.is_file():
        ok, reason = verify_manifest_signature(_read_json(LOCAL_MANIFEST))
        print(f"dist manifest     : {'signed' if ok else 'not trusted'} -- {reason}")
    print("-" * 52)
    print("Smart App Control only trusts certificates issued by a CA in the")
    print("Microsoft Trusted Root Program. A self-signed certificate will NOT")
    print("clear that block. See docs/SIGNING.md.")
    return 0


def _cmd_resolve() -> int:
    cert = resolve_certificate()
    if cert is None:
        return 1
    print(f"THUMBPRINT={cert['thumbprint']}")
    print(f"SUBJECT={cert['subject']}")
    print(f"TIMESTAMP={timestamp_url()}")
    return 0


def _cmd_verify(target: str) -> int:
    path = Path(target)
    if not path.is_absolute():
        path = PROJECT_DIR / target
    if not path.is_file():
        print(f"[ERROR] Not found: {path}")
        return 2
    if path.name == "version.json":
        ok, reason = verify_manifest_signature(_read_json(path))
        print(f"MANIFEST={'signed' if ok else 'unsigned or untrusted'}")
        print(f"REASON={reason}")
        return 0 if ok else 1
    info = signature_info(path)
    print(f"STATUS={info['status']}")
    print(f"SUBJECT={info['subject']}")
    ok, reason = release_guard(path)
    print(f"PUBLISHABLE={'yes' if ok else 'no'}")
    print(f"REASON={reason}")
    return 0 if info["status"] == "Valid" else 1


def _cmd_bootstrap(args: list[str]) -> int:
    subject = args[0] if args else DEFAULT_CERT_SUBJECT
    cert = create_self_signed_certificate(subject)
    if cert is None:
        print("[ERROR] PowerShell could not create the certificate.")
        print("        Run: python scripts/signing.py doctor")
        return 1
    print(f"[OK] Certificate {cert['thumbprint']}  ({cert['subject']})")
    print(f"     valid until {cert['not_after']}; private key stays in this user's certificate store")
    print(f"[OK] Public half exported to {PUBLIC_CERT_PATH}")
    print(f"[OK] {SIGNING_CONFIG_PATH.name} written; every build now signs automatically")
    print()
    print("Next:")
    print("  1. python scripts/signing.py trust       (trust it on this machine, to verify builds)")
    print(f"  2. python scripts/signing.py sign        (TimeTracker.exe + Setup.exe + version.json)")
    print(f"  3. Send the folder {CERTIFICATE_DIR} to employees: Install-Certificate.cmd")
    print(f"  4. python scripts/signing.py backup-key  (keep the .pfx somewhere safe)")
    print(f"  5. When 1-4 work: set required_update_publisher = \"{common_name(cert['subject'])}\" in config.py")
    return 0


def _cmd_sign(args: list[str]) -> int:
    include_manifest = "--no-manifest" not in args
    report = sign_release(include_manifest=include_manifest)
    if report["certificate"] is None:
        for problem in report["failed"]:
            print(f"[SKIP] {problem}")
        return 3
    print(f"Certificate : {report['certificate']['thumbprint']}  {report['certificate']['subject']}")
    for name in report["signed"]:
        print(f"[SIGNED]  {name}")
    for name in report["skipped"]:
        print(f"[SKIPPED] {name}")
    if include_manifest and report["manifest"]:
        print(f"[SIGNED]  version.json ({report['manifest']})")
    for problem in report["failed"]:
        print(f"[ERROR] {problem}")
    return 1 if report["failed"] else 0


def _cmd_manifest(args: list[str]) -> int:
    notes = args[args.index("--notes") + 1] if "--notes" in args and len(args) > args.index("--notes") + 1 else None
    try:
        manifest = write_local_manifest(notes)
    except OSError as exc:
        print(f"[ERROR] {exc}")
        return 2
    state = "signed" if MANIFEST_SIGNATURE_KEY in manifest else "unsigned (no certificate)"
    print(f"{LOCAL_MANIFEST} -> {manifest['version']} {state}")
    return 0


def _cmd_backup_key(args: list[str]) -> int:
    destination = Path(args[args.index("--out") + 1]) if "--out" in args and len(args) > args.index("--out") + 1 else None
    try:
        written = backup_private_key(destination)
    except (ValueError, EOFError) as exc:
        print(f"[ERROR] {exc}")
        return 2
    if written is None:
        print("[ERROR] No certificate to back up. Run: python scripts/signing.py bootstrap")
        return 1
    print(f"[OK] Private key backup written to {written}")
    print("     Keep it offline. Anyone holding this file and its password can sign updates.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        argv = ["doctor"]
    command, args = argv[0], argv[1:]
    if command == "doctor":
        return _cmd_doctor()
    if command == "resolve":
        return _cmd_resolve()
    if command == "bootstrap":
        return _cmd_bootstrap(args)
    if command == "trust":
        ok, reason = trust_certificate_on_this_machine()
        print(("[OK] " if ok else "[ERROR] ") + reason)
        return 0 if ok else 1
    if command == "sign":
        return _cmd_sign(args)
    if command == "manifest":
        return _cmd_manifest(args)
    if command == "backup-key":
        return _cmd_backup_key(args)
    if command == "verify":
        if not args:
            print("usage: python scripts/signing.py verify <file>")
            return 2
        return _cmd_verify(args[0])
    print(f"unknown command {command!r}; expected bootstrap | trust | sign | manifest | backup-key | doctor | resolve | verify")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
