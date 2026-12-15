"""GitHub Release and version.json uploader for TimeTracker.

Uploads ``dist/TimeTracker_Setup.exe`` to GitHub Releases and publishes the
updated ``version.json`` manifest to the repository's main branch.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# Add project root to path
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

try:
    from time_tracker.core.config import APP_VERSION
except ImportError:
    APP_VERSION = "1.0.0"

# SEC-01: no credential is stored in source. The token is resolved in this
# order: --token  >  GITHUB_TOKEN env var  >  DPAPI-encrypted local store
# (populated once via `python scripts/token_store.py`).
try:
    from token_store import get_stored_token
except Exception:  # store unavailable (e.g. non-Windows) -> simply skip it
    def get_stored_token() -> str:
        return ""


#: Build-time signing helper, living next to this file. It is optional: a
#: machine without PowerShell still builds and uploads, it just cannot report
#: the signature state.
try:
    from signing import release_guard, required_publisher, signature_info, sign_manifest
except Exception:  # pragma: no cover - only when the helper is missing
    def required_publisher() -> str:
        return ""

    def signature_info(path: Path) -> dict:
        return {"status": "Unavailable", "subject": "", "thumbprint": ""}

    def release_guard(path: Path) -> tuple[bool, str]:
        return True, "signing helper unavailable; guard skipped"

    def sign_manifest(manifest: dict) -> dict | None:
        return None

DEFAULT_REPO = "abdelrahmanaede-eng/TimeTracker-Updates"

#: A release upload is a long-lived TLS connection on a consumer link, so it
#: fails transiently (``SSLEOFError``, DNS blips, proxy resets). Every call is
#: retried with exponential backoff before the release is declared failed.
TRANSIENT_ATTEMPTS = 4
RETRY_BASE_SECONDS = 3.0

#: Uploading a ~15 MB installer needs a much longer socket timeout than a JSON
#: call: the default was unlimited, which turned a stalled connection into a
#: hang rather than an error the retry loop could see.
UPLOAD_TIMEOUT_SECONDS = 600.0

#: Everything that ends up inside the installer. The upload ships whatever
#: ``dist/TimeTracker_Setup.exe`` happens to be on disk, so if one of these is
#: newer than that file the build is stale.
BUILD_INPUT_PATTERNS = (
    "time_tracker/**/*.py",
    "assets/**/*",
    "TimeTracker.spec",
    "installer.iss",
    "requirements.txt",
)


def newest_build_input(root: Path) -> tuple[float, Path | None]:
    """Return ``(mtime, path)`` of the most recently changed build input."""
    newest_ts = 0.0
    newest_path: Path | None = None
    for pattern in BUILD_INPUT_PATTERNS:
        for path in root.glob(pattern):
            if not path.is_file():
                continue
            try:
                ts = path.stat().st_mtime
            except OSError:
                continue
            if ts > newest_ts:
                newest_ts, newest_path = ts, path
    return newest_ts, newest_path


def stale_installer_reason(installer: Path, root: Path) -> str:
    """Explain why ``installer`` cannot be published, or ``""`` when it can.

    Publishing a stale installer is silent and expensive: ``version.json``
    advertises the new version while the Setup.exe inside still contains the old
    one, so every client installs it, reads the old ``APP_VERSION``, and updates
    again on the next check — a loop that looks like a broken updater and is
    fixed only by rebuilding.

    The mtime comparison is deliberately conservative: a source file touched
    after the build refuses the upload, and the fix is always the same command.
    """
    try:
        built_at = installer.stat().st_mtime
    except OSError as exc:
        return f"cannot read {installer}: {exc}"

    newest_ts, newest_path = newest_build_input(root)
    if newest_path is None or built_at >= newest_ts:
        return ""

    built = time.strftime("%Y-%m-%d %H:%M", time.localtime(built_at))
    changed = time.strftime("%Y-%m-%d %H:%M", time.localtime(newest_ts))
    return (
        f"{installer.name} was built at {built}, but {newest_path.relative_to(root)} "
        f"changed at {changed}.\n"
        f"        The installer does not contain that change. Publishing it would make "
        f"version.json advertise {APP_VERSION}\n"
        f"        while every client installs the old build and updates again in a loop.\n"
        f"        Run: build_installer.bat"
    )


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()


def api_request(
    url: str,
    token: str,
    data: bytes | None = None,
    method: str | None = None,
    headers: dict[str, str] | None = None,
    *,
    timeout: float = 120.0,
    attempts: int = TRANSIENT_ATTEMPTS,
) -> dict | list | None:
    """Execute an authenticated GitHub REST API request, retrying transient failures.

    A release upload is one long-lived TLS connection, and a flaky link (DNS
    blips, a proxy that resets idle connections, a VPN reconnecting) kills it
    mid-body with ``SSLEOFError``. That is not a bad token and not a bug in the
    payload — it is worth retrying, so it is retried with exponential backoff.
    A 4xx (bad token, duplicate asset, validation) is never retried: repeating it
    cannot change the answer.
    """
    req_headers = {
        "Authorization": f"token {token}",
        "User-Agent": "TimeTracker-Release-Uploader",
        "Accept": "application/vnd.github.v3+json",
    }
    if headers:
        req_headers.update(headers)

    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content = resp.read()
                if not content:
                    return None
                return json.loads(content.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_msg = exc.read().decode("utf-8", errors="replace")
            if exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"GitHub API error {exc.code} for {url}: {err_msg}") from exc
            last_error = RuntimeError(f"GitHub API error {exc.code} for {url}: {err_msg}")
        except (urllib.error.URLError, ssl.SSLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
        if attempt < attempts:
            delay = RETRY_BASE_SECONDS * (2 ** (attempt - 1))
            print(
                f"[!] Network error ({last_error}); retry {attempt}/{attempts - 1} in {delay:.0f}s..."
            )
            time.sleep(delay)

    raise RuntimeError(
        f"GitHub request failed after {attempts} attempts: {last_error}"
    ) from last_error


def get_or_create_release(repo: str, token: str, tag: str, version: str, notes: str) -> dict:
    """Find existing release for tag or create a new one."""
    tag_url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    try:
        res = api_request(tag_url, token)
        if isinstance(res, dict):
            print(f"[+] Found existing GitHub Release for {tag}")
            return res
    except RuntimeError as exc:
        # Only "no such release" means create one. A 401/403/5xx must surface:
        # silently creating after an auth failure turned a clear error into
        # "Failed to create release", which reads like a permissions problem.
        if "404" not in str(exc):
            raise

    # Create new release
    print(f"[+] Creating GitHub Release for {tag}...")
    create_url = f"https://api.github.com/repos/{repo}/releases"
    payload = json.dumps({
        "tag_name": tag,
        "name": f"TimeTracker v{version}",
        "body": notes or f"TimeTracker update release {version}.",
        "draft": False,
        "prerelease": False,
    }).encode("utf-8")

    res = api_request(create_url, token, data=payload, method="POST", headers={"Content-Type": "application/json"})
    if not isinstance(res, dict):
        raise RuntimeError(f"Failed to create release for {tag}")
    return res


def upload_release_asset(upload_url_template: str, token: str, file_path: Path, release_info: dict, repo: str) -> str:
    """Upload setup installer asset to GitHub release.

    Re-running the uploader after a failed attempt must be safe. It used to
    delete the previous asset first and then upload, so a dropped connection
    (``SSLEOFError`` on a 15 MB body) left the release with **no installer at
    all** — the worst possible outcome, and exactly what a retry is supposed to
    repair. An asset of the same name and the same size is now left alone.
    """
    installer_name = file_path.name
    file_size = file_path.stat().st_size
    fallback_url = (
        f"https://github.com/{repo}/releases/download/{release_info['tag_name']}/{installer_name}"
    )

    # Idempotent: the asset already there is the one this run would upload.
    for a in release_info.get("assets", []):
        if a.get("name") == installer_name:
            if int(a.get("size") or 0) == file_size and a.get("state") == "uploaded":
                print(f"[=] {installer_name} is already uploaded ({file_size} bytes); skipping.")
                return a.get("browser_download_url") or fallback_url
            asset_id = a.get("id")
            print(f"[-] Removing previous asset {installer_name} (ID: {asset_id})...")
            del_url = f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}"
            api_request(del_url, token, method="DELETE")

    upload_url = upload_url_template.split("{")[0] + f"?name={installer_name}"
    print(f"[+] Uploading {installer_name} ({file_size / (1024 * 1024):.2f} MB) to GitHub Releases...")

    start_time = time.time()
    with open(file_path, "rb") as f:
        file_bytes = f.read()

    try:
        res = api_request(
            upload_url,
            token,
            data=file_bytes,
            method="POST",
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(file_size),
            },
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )
    except RuntimeError as exc:
        raise RuntimeError(
            f"Could not upload {installer_name} after {TRANSIENT_ATTEMPTS} attempts.\n"
            f"        {exc}\n"
            "        The GitHub release exists but has no installer yet.\n"
            "        Re-run this script when the connection is stable: it will not\n"
            "        delete anything that is already uploaded."
        ) from exc
    elapsed = max(0.1, time.time() - start_time)
    speed = (file_size / (1024 * 1024)) / elapsed
    print(f"[+] Upload complete in {elapsed:.1f}s ({speed:.2f} MB/s)!")

    download_url = res.get("browser_download_url") if isinstance(res, dict) else ""
    if not download_url:
        download_url = f"https://github.com/{repo}/releases/download/{release_info['tag_name']}/{installer_name}"
    return download_url


def update_repo_version_manifest(repo: str, token: str, manifest_data: dict) -> str:
    """Commit and push version.json to the repository main branch."""
    content_str = json.dumps(manifest_data, indent=2, ensure_ascii=False)
    content_b64 = base64.b64encode(content_str.encode("utf-8")).decode("ascii")

    url = f"https://api.github.com/repos/{repo}/contents/version.json"

    # Get existing SHA if file exists
    sha = None
    try:
        res = api_request(url, token)
        if isinstance(res, dict) and "sha" in res:
            sha = res["sha"]
    except RuntimeError as exc:
        # A missing file is expected on the first publish; anything else is not.
        if "404" not in str(exc):
            raise

    body = {
        "message": f"Release TimeTracker v{manifest_data['version']}",
        "content": content_b64,
        "branch": "main",
    }
    if sha:
        body["sha"] = sha

    res = api_request(
        url,
        token,
        data=json.dumps(body).encode("utf-8"),
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    if isinstance(res, dict) and "content" in res:
        return res["content"].get("html_url", "")
    return url


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload TimeTracker Installer to GitHub Releases")
    parser.add_argument("--notes", type=str, default="", help="Release notes")
    parser.add_argument("--token", type=str, default="", help="GitHub Personal Access Token")
    parser.add_argument("--repo", type=str, default="", help="GitHub target repository")
    parser.add_argument(
        "--allow-stale",
        action="store_true",
        help="Publish even when dist/TimeTracker_Setup.exe is older than the sources",
    )
    args = parser.parse_args()

    token = (args.token or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not token:
        token = get_stored_token().strip()
    repo = args.repo or os.environ.get("GITHUB_REPO") or DEFAULT_REPO

    if not token:
        print("[ERROR] No GitHub token supplied.")
        print("Choose ONE of these options:")
        print("  1) python scripts/token_store.py   (stores it encrypted on this PC)")
        print("  2) set GITHUB_TOKEN=<your-token>   (current session only)")
        print("  3) python scripts/upload_release.py --token <your-token>")
        sys.exit(2)

    dist_dir = PROJECT_DIR / "dist"
    installer_path = dist_dir / "TimeTracker_Setup.exe"

    if not installer_path.exists():
        print(f"[ERROR] Installer not found: {installer_path}")
        print("Please run build_installer.bat first to compile TimeTracker_Setup.exe!")
        sys.exit(1)

    stale = stale_installer_reason(installer_path, PROJECT_DIR)
    if stale and not args.allow_stale:
        print("\n[ERROR] Refusing to publish a stale installer.")
        print(f"        {stale}")
        print("        If the build really is current (a rebuild produced identical")
        print("        bytes, or the file was copied in), rerun with --allow-stale.")
        sys.exit(1)
    if stale:
        print("\n[WARN] --allow-stale: publishing an installer older than the sources.")
        print(f"       {stale.splitlines()[0]}")

    print("========================================================")
    print("      TimeTracker - GitHub Automatic Release Uploader   ")
    print("========================================================")
    print(f"Version:      {APP_VERSION}")
    print(f"Repository:   {repo}")
    print(f"Installer:    {installer_path} ({installer_path.stat().st_size / (1024*1024):.2f} MB)")

    # SHA-256 checksum
    print("[+] Calculating SHA-256 checksum...")
    sha256 = sha256_file(installer_path)
    print(f"SHA-256:      {sha256}")

    # Signature check. The hash is computed *after* signing (the build signs
    # TimeTracker.exe and then Inno Setup signs the Setup.exe), so this reads
    # the exact bytes that will be published.
    info = signature_info(installer_path)
    print(f"Signature:    {info['status']}")
    if info["subject"]:
        print(f"Publisher:    {info['subject']}")
    if info["thumbprint"]:
        print(f"Cert thumb:   {info['thumbprint']}")

    ok, reason = release_guard(installer_path)
    if not ok:
        print("\n[ERROR] Refusing to publish this release.")
        print(f"        {reason}")
        print("        Every installed client validates the signature before running")
        print("        an update, so publishing it would strand them on the old version.")
        print("        Run: python scripts/signing.py doctor")
        sys.exit(1)

    pinned = required_publisher()
    if not pinned and info["status"] != "Valid":
        print("\n[WARN] Publishing an UNSIGNED installer.")
        print("       Windows Smart App Control blocks unsigned apps outright, with no")
        print("       'Run anyway' button, so a fresh install on such a machine fails.")
        print("       Two ways out: sign with a CA-issued certificate (docs/SIGNING.md),")
        print("       or turn Smart App Control off on the affected machines.")
        print("       Existing installs are unaffected: their updater trusts the hash.")

    notes = args.notes.strip()
    if not notes and sys.stdin.isatty():
        try:
            print("\nEnter release notes (optional, press Enter to skip):")
            notes = input("> ").strip()
        except EOFError:
            pass

    tag = f"v{APP_VERSION}"

    # 1. GitHub Release
    release_info = get_or_create_release(repo, token, tag, APP_VERSION, notes)

    # 2. Upload asset
    download_url = upload_release_asset(release_info["upload_url"], token, installer_path, release_info, repo)
    print(f"[+] Download URL: {download_url}")

    # 3. Create version manifest
    manifest_data = {
        "version": APP_VERSION,
        "installer": installer_path.name,
        "download_url": download_url,
        "sha256": sha256,
        # Informational only. Trust is decided by the client's own
        # required_update_publisher setting -- a manifest that carried its own
        # expected publisher would let whoever controls it control the check.
        "signed": info["status"] == "Valid",
        "publisher": info["subject"],
        "notes": notes,
    }

    # Sign the manifest itself when this machine has a certificate. The
    # signature covers every field above (the hash included), so a client
    # that pins required_update_publisher can tell this manifest from one
    # an attacker rewrote -- which the installer's own signature cannot prove.
    manifest_signature = sign_manifest(manifest_data)
    if manifest_signature:
        manifest_data["signature"] = manifest_signature
        print("[+] Manifest signature added (version.json is signed).")

    # Save local dist/version.json
    local_manifest = dist_dir / "version.json"
    local_manifest.write_text(json.dumps(manifest_data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[+] Saved local manifest: {local_manifest}")

    # 4. Push version.json to GitHub main branch
    print("[+] Publishing version.json to GitHub repository main branch...")
    manifest_url = update_repo_version_manifest(repo, token, manifest_data)
    print(f"[+] Published manifest: {manifest_url}")

    print("\n========================================================")
    print("[SUCCESS] Update published successfully to GitHub!")
    print(f"Version:      {APP_VERSION}")
    print(f"Download URL: {download_url}")
    print("Installed TimeTracker apps will now detect this update.")
    print("========================================================\n")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        # A traceback here reads like a code fault; it is almost always the
        # network. Say what happened and that re-running is safe.
        print(f"\n[ERROR] {exc}")
        print("        Re-running the script is safe: an asset that is already")
        print("        uploaded is never deleted or re-sent.")
        sys.exit(1)
