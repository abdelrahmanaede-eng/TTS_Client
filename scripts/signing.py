"""Build-time code-signing helper for TimeTracker.

This module is the single place that answers three questions the release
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

Why the timestamp matters: ``signtool sign`` without ``/tr`` produces a
signature that stops being valid the moment the certificate expires, so every
installer ever published would start failing ``Get-AuthenticodeSignature``
(``NotTimeValid``) on that day. Every signing call here passes an RFC 3161
timestamp server for that reason.

Usage (called by ``build_installer.bat`` and ``upload_release.py``)::

    python scripts/signing.py doctor            # full state report
    python scripts/signing.py resolve           # THUMBPRINT=... / SUBJECT=...
    python scripts/signing.py verify <file>     # exit 0 only when Valid
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

#: Where the operator's certificate configuration lives. Deliberately outside
#: git: it holds a thumbprint that only means something on the build machine.
SIGNING_CONFIG_PATH = PROJECT_DIR / "signing.json"

#: DigiCert's RFC 3161 endpoint. Public, free, and the one every CA documents.
DEFAULT_TIMESTAMP_URL = "http://timestamp.digicert.com"

#: Serialized by ``signtool`` so a reviewer can tell which build produced a file.
SIGNTOOL_CANDIDATES = (
    r"%ProgramFiles(x86)%\Windows Kits\10\bin\10.0.22621.0\x64\signtool.exe",
    r"%ProgramFiles(x86)%\Windows Kits\10\bin\x64\signtool.exe",
    r"%ProgramFiles%\Windows Kits\10\bin\x64\signtool.exe",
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


# ----------------------------------------------------------------------
# Certificate discovery
# ----------------------------------------------------------------------


def find_signtool() -> str | None:
    """Locate ``signtool.exe`` on PATH or in the usual Windows SDK spots."""
    found = shutil.which("signtool")
    if found:
        return found
    for candidate in SIGNTOOL_CANDIDATES:
        expanded = Path(os.path.expandvars(candidate))
        if expanded.is_file():
            return str(expanded)
    return None


def _powershell(script: str, payload: str | None = None) -> subprocess.CompletedProcess:
    """Run a short PowerShell snippet, handing data over through the environment.

    Arguments appended after ``-Command`` are concatenated into the command text
    and executed as extra statements, so ``$args`` is always empty. Passing the
    value as ``TT_SIGN_PATH`` instead keeps the script a constant, which also
    means a path containing spaces, quotes or ``$`` cannot corrupt it.
    """
    env = dict(os.environ)
    if payload is not None:
        env["TT_SIGN_PATH"] = payload
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


def list_code_signing_certs() -> list[dict]:
    """Every certificate in the user and machine stores with a Code Signing EKU.

    ``-CodeSigningCert`` filters on the enhanced key usage, so a random TLS
    certificate is never offered as a signing candidate.
    """
    script = (
        "$certs = @(Get-ChildItem Cert:\\CurrentUser\\My, Cert:\\LocalMachine\\My "
        "-CodeSigningCert -ErrorAction SilentlyContinue | "
        "Where-Object { $_.HasPrivateKey } | "
        "Select-Object Thumbprint, Subject, NotAfter); "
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
# Signing and verification
# ----------------------------------------------------------------------


def sign_file(path: Path, thumbprint: str, url: str | None = None) -> bool:
    """Sign ``path`` in place, with an RFC 3161 timestamp. True on success."""
    signtool = find_signtool()
    if signtool is None:
        return False
    result = subprocess.run(
        [
            signtool, "sign",
            "/fd", "SHA256",
            "/sha1", thumbprint,
            "/tr", url or timestamp_url(),
            "/td", "SHA256",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    return result.returncode == 0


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


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


def _cmd_doctor() -> int:
    """Print the whole signing situation and what to do about it."""
    print("TimeTracker code signing\n" + "=" * 52)

    signtool = find_signtool()
    print(f"signtool.exe      : {signtool or 'NOT FOUND (install the Windows SDK)'}")

    if SIGNING_CONFIG_PATH.is_file():
        print(f"signing.json      : {SIGNING_CONFIG_PATH} (found)")
    else:
        print("signing.json      : absent -- see docs/SIGNING.md")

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

    expected = required_publisher()
    print(f"required_publisher: {expected or '(empty -- hash-only trust)'}")
    if expected and not cert:
        print("  WARNING: the client demands a signature but this machine cannot sign.")
        print("           A build from here would strand every installed client.")

    installer = PROJECT_DIR / "dist" / "TimeTracker_Setup.exe"
    if installer.is_file():
        info = signature_info(installer)
        print(f"dist installer    : {info['status']}  {info['subject']}")
    else:
        print("dist installer    : not built yet")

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
    info = signature_info(path)
    print(f"STATUS={info['status']}")
    print(f"SUBJECT={info['subject']}")
    ok, reason = release_guard(path)
    print(f"PUBLISHABLE={'yes' if ok else 'no'}")
    print(f"REASON={reason}")
    return 0 if info["status"] == "Valid" else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        argv = ["doctor"]
    command = argv[0]
    if command == "doctor":
        return _cmd_doctor()
    if command == "resolve":
        return _cmd_resolve()
    if command == "verify":
        if len(argv) < 2:
            print("usage: python scripts/signing.py verify <file>")
            return 2
        return _cmd_verify(argv[1])
    print(f"unknown command {command!r}; expected doctor | resolve | verify")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
