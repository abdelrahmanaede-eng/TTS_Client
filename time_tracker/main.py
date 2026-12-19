"""Main entry point for TimeTracker.

Enforces single-instance execution via Windows named mutex, initializes logging,
database, configuration, autostart registry, background activity tracking,
and runs the system tray UI on the main thread.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading

from time_tracker.system.autostart import is_autostart_enabled, is_autostart_launch, set_autostart
from time_tracker.core.config import Config, get_app_dir, load_config
from time_tracker.core.database import Database, get_backups_dir
from time_tracker.system.logging_setup import (
    create_diagnostics_bundle,
    handle_fatal,
    install_crash_handlers,
    is_frozen,
    log_startup_banner,
    notify_user,
    open_folder,
    set_level,
    setup_logging,
)
from time_tracker.core.tracker import ActivityTracker
from time_tracker.system.tts_auth import (
    TrackerAuthClient,
    TrackerAuthError,
    TrackerAuthProfile,
    TrackerAuthSession,
    TrackerCredentialStoreError,
    load_profile,
    save_profile,
)
from time_tracker.system.tts_api import TrackerApiClient
from time_tracker.ui.tray import TrayApp
from time_tracker.localization.i18n import t

# Mutex constants
ERROR_ALREADY_EXISTS = 183
# P0-3: the guard is per logon session, so every Windows user (including each
# RDP / terminal-services session) runs their own instance.
MUTEX_LOCAL_NAME = r"Local\TimeTrackerSingleton"

# Global handle to prevent garbage collection
_MUTEX_HANDLE = None


def enforce_single_instance() -> None:
    """Ensure one instance per Windows logon session (P0-3).

    A session-scoped mutex means a second Windows user (RDP, fast user
    switching, terminal server) still gets their own tracked instance.
    """
    global _MUTEX_HANDLE

    handle = ctypes.windll.kernel32.CreateMutexW(None, True, MUTEX_LOCAL_NAME)
    last_error = ctypes.windll.kernel32.GetLastError()

    if handle and last_error == ERROR_ALREADY_EXISTS:
        logging.getLogger(__name__).info(
            "Another TimeTracker instance already owns the session mutex; exiting."
        )
        ctypes.windll.user32.MessageBoxW(
            0,
            "TimeTracker is already running in the system tray for this Windows user.",
            "TimeTracker",
            0x40,  # MB_ICONINFORMATION
        )
        sys.exit(0)
    elif handle:
        _MUTEX_HANDLE = handle
        return

    # If mutex creation failed completely, log and continue
    logging.warning("Could not acquire named singleton mutex.")



def _restore_local_data_access() -> bool:
    """Re-grant this Windows user access to the data folder (ACL repair).

    A build whose ACL hardening left files with an empty DACL (see
    ``crypto.restrict_to_current_user``) cannot even read ``config.json`` on
    the next start, so the repair must happen before logging, config or the
    database touch the folder.  Runs before ``setup_logging()`` and never
    raises: it is best-effort, the normal path is a no-op (the files already
    belong to this user with Full Control).
    """
    try:
        from time_tracker.core import crypto

        app_dir = get_app_dir()
        ok = crypto.restrict_to_current_user(app_dir, recursive=True)
        backups_dir = get_backups_dir()
        if backups_dir.exists() and backups_dir != app_dir:
            ok = crypto.restrict_to_current_user(backups_dir, recursive=True) and ok
        return ok
    except Exception as exc:  # pragma: no cover - best effort
        return False


def _harden_local_data() -> None:
    """Best-effort EFS hardening for the per-user data folders.

    The database/backups are DPAPI-encrypted at rest by ``Database``; EFS adds
    transparent NTFS encryption while the app is running.  The ACL side is
    handled once at startup by ``_restore_local_data_access``.  Every step is
    best-effort: a Windows edition without EFS or a policy-restricted profile
    must not stop the app.
    """
    try:
        from time_tracker.core import crypto

        app_dir = get_app_dir()
        crypto.protect_tree_with_efs(app_dir)
        backups_dir = get_backups_dir()
        if backups_dir.exists() and backups_dir != app_dir:
            crypto.protect_tree_with_efs(backups_dir)
    except Exception as exc:  # pragma: no cover - best effort
        logging.getLogger(__name__).debug("Local data hardening skipped: %s", exc)


def _tracker_auth_error_text(error: TrackerAuthError, lang: str) -> str:
    messages = {
        "auth.invalid_credentials": "tracker_login_invalid_credentials",
        "auth.inactive_employee": "tracker_login_inactive_employee",
        "auth.locked_out": "tracker_login_locked_out",
        "tracker.device_invalid": "tracker_login_device_invalid",
        "tracker.relogin_required": "tracker_login_required_again",
        "tracker.server_url_invalid": "tracker_login_server_url_invalid",
        "tenant.required": "tracker_login_tenant_required",
        "tenant.not_found": "tracker_login_tenant_not_found",
    }
    if error.is_temporary:
        return t("tracker_login_server_unavailable", lang)
    if error.code in messages:
        return t(messages[error.code], lang)
    return error.message


def _authenticate_tracker_at_startup(
    config: Config, *, interactive: bool = True
) -> TrackerAuthSession | None:
    """Refresh the saved device login, prompting only for a deliberate launch.

    A Windows autostart launch must not open a window or a popup (contract 3.2),
    so it either uses a valid saved login or exits quietly for the next logon.
    """
    from time_tracker.ui.dialogs import show_tracker_login_dialog_async

    profile = load_profile()
    if profile is None:
        profile = TrackerAuthProfile.new()
        try:
            save_profile(profile)
        except TrackerCredentialStoreError as exc:
            logging.error("Could not initialize secure TTS credential storage: %s", exc)
            if interactive:
                notify_user(
                    t("tracker_login_title", config.language),
                    t("tracker_login_secure_storage_error", config.language),
                )
            return None

    prompt_error: str | None = None
    if profile.device_token:
        try:
            client = TrackerAuthClient(profile.server_url)
            session = client.refresh(profile)
            save_profile(session.profile)
            if session.password_change_required:
                # INT-018: the device token still works, but every tracker route
                # answers 403 until the temporary password is changed in the
                # phone app. Starting here would record nothing all day.
                logging.warning(
                    "TTS sign-in for %s requires a password change in the phone app.",
                    session.username or profile.email,
                )
                prompt_error = t("tracker_login_password_change_required", config.language)
            else:
                logging.info("TTS server login refreshed for %s.", session.username or profile.email)
                return session
        except TrackerAuthError as exc:
            if exc.is_temporary:
                # A Windows logon before Wi-Fi or the VPN is up answers 429, a
                # 5xx, or no network at all. None of that says anything about
                # the token, so the tracker starts on the stored profile and
                # refreshes on its own later — exiting here meant no tracking
                # for the whole day, with no message (INT-007). Only
                # ``tracker.relogin_required`` means the token is dead.
                logging.warning(
                    "Could not reach the TTS server at startup (%s, HTTP %s); "
                    "starting with the stored device profile and retrying later.",
                    exc.code,
                    exc.status_code,
                )
                return TrackerAuthSession(
                    profile=profile,
                    access_token="",
                    expiry_date=None,
                    user_id=None,
                    username=profile.email or None,
                    email=profile.email or None,
                )
            prompt_error = _tracker_auth_error_text(exc, config.language)
            logging.info("The saved TTS device login needs attention (HTTP %s, %s).", exc.status_code, exc.code)
        except TrackerCredentialStoreError as exc:
            logging.error("Could not update secure TTS credentials: %s", exc)
            if interactive:
                notify_user(
                    t("tracker_login_title", config.language),
                    t("tracker_login_secure_storage_error", config.language),
                )
            return None

    if not interactive:
        logging.info("Autostart launch has no usable saved ERP login; exiting quietly.")
        return None

    while True:
        result: dict[str, str] = {}
        completed = threading.Event()

        def on_submit(tenant: str, email: str, password: str, server_url: str) -> None:
            result.update(tenant=tenant, email=email, password=password, server_url=server_url)
            completed.set()

        def on_cancel() -> None:
            result["cancelled"] = "1"
            completed.set()

        show_tracker_login_dialog_async(
            on_submit,
            on_cancel,
            tenant=profile.tenant,
            email=profile.email,
            server_url=profile.server_url,
            error_message=prompt_error,
            lang=config.language,
        )
        prompt_error = None
        completed.wait()
        if "cancelled" in result:
            logging.info("TTS server sign-in was cancelled; the application will not start.")
            return None

        profile = TrackerAuthProfile(
            tenant=result["tenant"],
            email=result["email"],
            device_id=profile.device_id,
            server_url=result["server_url"],
        )
        # The profile is saved only *after* a successful login. Saving it here
        # wrote an empty ``device_token`` over the stored one before the Server
        # had answered, so a failed or cancelled attempt permanently lost the
        # device token (INT-007).
        password = result.pop("password")
        try:
            client = TrackerAuthClient(profile.server_url)
            session = client.login(profile, password)
        except TrackerAuthError as exc:
            prompt_error = _tracker_auth_error_text(exc, config.language)
            logging.warning("TTS server login failed (HTTP %s, %s).", exc.status_code, exc.code)
            continue
        finally:
            password = ""

        try:
            save_profile(session.profile)
        except TrackerCredentialStoreError as exc:
            logging.error("TTS sign-in succeeded but its device token could not be saved: %s", exc)
            prompt_error = t("tracker_login_secure_storage_error", config.language)
            continue

        if session.password_change_required:
            # INT-018: the login is accepted but every tracker route answers
            # 403 until the temporary password is changed in the phone app.
            # Say so instead of starting a tracker that can do nothing.
            logging.warning(
                "TTS sign-in for %s requires a password change in the phone app.",
                session.username or profile.email,
            )
            prompt_error = t("tracker_login_password_change_required", config.language)
            continue

        logging.info("TTS server login succeeded for %s.", session.username or profile.email)
        return session


def main() -> None:
    # Repair the data folder's ACLs before logging, config or the database
    # touch it: a build that emptied the file DACLs must heal itself on the
    # next launch instead of dying on config.json.
    _restore_local_data_access()
    # Logging first: everything below can then be diagnosed from the file, and
    # the banner captures the environment before any subsystem can fail.
    verbose = "--verbose" in sys.argv or "-v" in sys.argv
    autostart_launch = is_autostart_launch()
    setup_logging(level="DEBUG" if verbose else "INFO")
    install_crash_handlers()
    log_startup_banner()

    if "--diagnostics" in sys.argv:
        # The bundle contains activity logs (redacted, but still sensitive):
        # ask before creating it unless the caller passed --yes.
        if is_frozen() and "--yes" not in sys.argv:
            answer = ctypes.windll.user32.MessageBoxW(
                0,
                "Create a diagnostics bundle?\n\n"
                "It contains application logs and settings. Email addresses and "
                "tokens are masked, but project names and application usage stay "
                "visible. Share it only with Bussma support.",
                "TimeTracker — Diagnostics",
                0x40 | 0x04,  # MB_ICONINFORMATION | MB_YESNO
            )
            if answer != 6:  # IDYES
                sys.exit(0)
        bundle = create_diagnostics_bundle()
        logging.getLogger(__name__).info("Diagnostics bundle written to %s", bundle)
        print(f"Diagnostics bundle written to: {bundle}")
        if is_frozen():
            # No console in the installed build: tell the user where the zip is.
            notify_user(
                "TimeTracker — Diagnostics",
                f"Diagnostics bundle created:\n\n{bundle}\n\nThe folder will open now.",
            )
            open_folder(bundle.parent)
        sys.exit(0)

    if "--dashboard" in sys.argv or "-d" in sys.argv:
        from time_tracker.reporting.visualizer import open_dashboard
        cfg = load_config()
        _harden_local_data()
        database = Database()
        p = open_dashboard(database, cfg)
        print(f"Visual Dashboard opened: {p}")
        sys.exit(0)

    enforce_single_instance()

    # Item 7: per-monitor DPI awareness must be set before Tk creates a window.
    from time_tracker.ui.dialogs import setup_dpi_awareness

    setup_dpi_awareness()

    try:
        config = load_config()
        # ``--verbose`` always wins so a support session can force DEBUG without
        # editing config.json.
        set_level("DEBUG" if verbose else config.log_level)
        logging.info("Configuration loaded: %s", config)
        _harden_local_data()

        try:
            db = Database()
        except Exception as exc:
            # Item 3: a migration without a good backup is never attempted, and a
            # failure is reported instead of leaving a half-upgraded database.
            logging.critical("Database migration failed: %s", exc, exc_info=True)
            ctypes.windll.user32.MessageBoxW(
                0,
                "TimeTracker could not upgrade its database and will close.\n\n"
                f"{exc}\n\nSee timetracker.log for details.",
                "TimeTracker",
                0x10,  # MB_ICONERROR
            )
            sys.exit(1)
        logging.info("Database initialized at %s", db.db_path)

        # Check First-Run Privacy Consent. An autostart launch never shows a
        # dialog: without recorded consent the hidden watcher simply does not run.
        from time_tracker.core.consent import PRIVACY_CONSENT_VERSION, consent_is_current

        if not consent_is_current(db.get_setting("privacy_consent_accepted")):
            if autostart_launch:
                logging.info("Autostart launch without recorded privacy consent; exiting quietly.")
                sys.exit(0)
            logging.info("Privacy notice not accepted in its current version: prompting user.")
            from time_tracker.ui.dialogs import show_consent_dialog_async, stop_ui
            consent_granted = [False]
            consent_event = threading.Event()

            def on_consent_accept() -> None:
                consent_granted[0] = True
                consent_event.set()

            def on_consent_decline() -> None:
                consent_granted[0] = False
                consent_event.set()

            show_consent_dialog_async(on_consent_accept, on_consent_decline, lang=config.language)
            # P1-6: never hang invisibly if the UI thread cannot start.
            if not consent_event.wait(timeout=30):
                logging.error("Consent dialog did not respond; the UI thread is unavailable.")
                ctypes.windll.user32.MessageBoxW(
                    0,
                    "TimeTracker could not show the first-run privacy notice and will close.\n"
                    "Please start the application again.",
                    "TimeTracker",
                    0x10,  # MB_ICONERROR
                )
                stop_ui()
                sys.exit(1)

            if not consent_granted[0]:
                logging.info("User declined privacy consent. Exiting.")
                stop_ui()
                sys.exit(0)

            db.set_setting("privacy_consent_accepted", PRIVACY_CONSENT_VERSION)
            logging.info("Privacy consent accepted and recorded.")

        auth_session = _authenticate_tracker_at_startup(
            config, interactive=not autostart_launch
        )
        if auth_session is None:
            logging.info("No authenticated ERP session; exiting before tracker startup.")
            sys.exit(0)
        # Autostart is policy, not a preference: the tracker must always be
        # available after Windows logs in, so the per-user Run key is
        # re-registered whenever it is missing (e.g. cleaned by another tool)
        # and the stored config is pinned to True.
        if not is_autostart_enabled():
            if set_autostart(True):
                logging.info("Autostart registered (always-on policy).")
            else:
                logging.warning("Could not register autostart; will retry on next launch.")
        if not config.autostart_enabled:
            config.autostart_enabled = True
            config.save()
        # The remaining feature switches were retired from Settings and are
        # always-on policy: app tracking, the browser site name, meeting
        # detection, the presence check, the stretch reminder and the weekly
        # backup. Pin them here so a settings file saved by an older build is
        # migrated even before the dialog is ever opened again.
        _policy_flags = (
            "enable_app_tracking",
            "enable_window_context",
            "meeting_auto_detect",
            "active_check_enabled",
            "enable_stretch_reminder",
            "enable_auto_weekly_backup",
        )
        if any(not getattr(config, flag, True) for flag in _policy_flags):
            for flag in _policy_flags:
                setattr(config, flag, True)
            config.save()
            logging.info("Always-on policy flags were pinned to True in the stored config.")

        tracker = ActivityTracker(db, config)
        # Callbacks must be attached before the tracker loop starts so the very
        # first tick can already notify about a local update / reminder.
        api_client = TrackerApiClient(auth_session)
        tray_app = TrayApp(
            db,
            config,
            tracker,
            auth_session=auth_session,
            api_client=api_client,
            launch_mode="autostart" if autostart_launch else "manual",
        )
        tracker.start()

        # Item 1a: backfill/refresh daily_summary in the background so the tray
        # is never blocked by a large first run.
        def _aggregate_on_startup() -> None:
            try:
                from time_tracker.core.retention import aggregate_missing_days

                result = aggregate_missing_days(db, config)
                if result["aggregated"]:
                    logging.info("Startup aggregation completed: %s day(s).", result["aggregated"])
            except Exception as exc:
                logging.error("Startup aggregation failed: %s", exc)

        threading.Thread(
            target=_aggregate_on_startup, name="StartupAggregation", daemon=True
        ).start()
        try:
            tray_app.run()
        finally:
            tracker.stop()
            from time_tracker.ui.dialogs import stop_ui
            stop_ui()
            logging.info("TimeTracker exited cleanly.")

    except Exception as exc:
        # ``handle_fatal`` writes the full traceback and offers to open the log
        # folder, so a silent windowed crash can never happen again.
        handle_fatal(exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
