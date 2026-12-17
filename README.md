# TimeTracker — Simple Windows Tray App for Employee Work Hours

TimeTracker is a lightweight, local-first Windows system tray application designed to answer one question at the end of the day:
**"How many of my working hours did I work today?"**

The local Dashboard settings are not Server attendance rules; the TTS Server is authoritative for capture eligibility and official figures. Current version: **1.5.4** (source of truth: `time_tracker/core/config.py` → `APP_VERSION`).

---

## Project layout — read this first if you are an AI assistant

This is a Windows desktop project. Everything needed to understand, run, test and build it is in this README; the other Markdown files are historical or specialised notes (see *Documentation map* below).

```
Bussma_EA/                      <- workspace root
├── README.md                  <- workspace overview (Arabic + English quick reference)
├── scripts/
│   ├── build_installer.bat    <- wrapper: cd ..\timetracker then build
│   └── upload_installer.bat   <- wrapper: cd ..\timetracker then upload
└── timetracker/               <- the actual application (this folder)
    ├── README.md              <- this file: complete technical reference
    ├── main.py                <- thin entry point for PyInstaller and development
    ├── time_tracker/          <- application package, grouped by responsibility
    │   ├── core/              <- tracking, calculations, configuration, database
    │   ├── ui/                <- tray interface and Tkinter dialogs
    │   ├── reporting/         <- Visual dashboard (HTML template + loopback server)
    │   ├── system/            <- autostart, logging, and updater
    │   └── localization/      <- translations and Egyptian holidays
    ├── assets/                <- icons, official logo, egypt_holidays.json
    ├── docs/                  <- DECISIONS.md, USER_GUIDE.md, test_checklist.md
    ├── scripts/               <- aggregate_reports.py and development/release tools
    ├── tests/                 <- test files / 1098 tests (pytest, fully offline)
    ├── dist/                  <- built artifacts: TimeTracker\ app folder,
    │                             TimeTracker_Setup.exe, version.json
    ├── build_installer.bat    <- real build script (PyInstaller + Inno Setup 6)
    ├── upload_installer.bat   <- release upload script
    ├── run_dev.bat            <- dev launcher (pip install + python main.py)
    ├── TimeTracker.spec       <- PyInstaller config (main.py, assets/, assets/app.ico)
    ├── installer.iss          <- Inno Setup config (dist/, assets/, output dist/)
    └── requirements.txt       <- pystray, Pillow, openpyxl, pyinstaller (pinned)
```

The source modules live under `time_tracker/` in focused packages. The root `main.py` remains a small bootstrap because PyInstaller and the Windows autostart entry use that stable path. `time_tracker/paths.py` resolves bundled assets and scripts from the application root.

### What each source module does
| File | Responsibility |
|---|---|
| `time_tracker/main.py` | Application loop and CLI flags |
| `time_tracker/core/config.py` | `APP_VERSION` and settings persistence |
| `time_tracker/core/database.py` | SQLite database, migrations, atomic backups |
| `time_tracker/core/calculator.py` | Work-time calculations and classification |
| `time_tracker/core/command_bus.py` | Single-writer command bus |
| `time_tracker/core/tracker.py` | Monitoring engine and sessions |
| `time_tracker/core/meeting_detect.py` | Browser-tab label and meeting detection (local only) |
| `time_tracker/ui/dialogs.py` | Tkinter dialogs |
| `time_tracker/ui/tray.py` | Tray icon and menus |
| `time_tracker/reporting/visualizer.py` | Dashboard data service and loopback HTTP server |
| `time_tracker/reporting/dashboard_template.py` | Dashboard HTML/CSS/JS template |
| `time_tracker/core/retention.py` | Daily aggregation and retention |
| `time_tracker/localization/egypt_holidays.py` | Offline Egyptian holiday loader |
| `time_tracker/localization/i18n.py` | Translations and RTL helpers |
| `time_tracker/system/logging_setup.py` | Logging and diagnostics |
| `time_tracker/system/updater.py` | Local/HTTPS updates |
| `time_tracker/system/autostart.py` | Windows Startup registration |
| `scripts/aggregate_reports.py` | Manager report aggregation utility |

### Documentation map
- **This README** — complete product/feature/architecture/build/test reference. Start here.
- `docs/REMAINING_WORK.md` — authoritative list of open code work and the external GitHub-token revocation.
- `docs/DECISIONS.md` — chronological decisions log (§9.2.1 lists every persisted config key; §30 logging; §31–33 security/performance review; §34b dashboard timeline).
- `docs/USER_GUIDE.md` — Arabic end-user guide (installation, tray menu, settings, reports).
- `docs/test_checklist.md` — manual/benchmark checklist and historical measurements.

### Current status
- Version **1.5.4**.
- The Desktop scope now follows the reduced TTS Server-controlled client described above.
- Verified after the scope reduction: `python -m compileall -q time_tracker tests scripts`, `python -m pytest tests -q` (**920 passed**), `python scripts/smoke_test.py` (**18/18 checks passed**) and `python scripts/benchmark.py` (see *Measurements* below).
- The installer has not been rebuilt, and the tests do not validate against a live/deployed TTS Server.
- Previously published test counts and installer artifacts describe earlier revisions only; they do not verify the current source.

---

## Current TTS Desktop behavior

- **Server-controlled, attendance-bound tracking:** Capture requires a fresh Server active attendance (clock-in) **and** the Server tracking policy. A shift window never authorizes recording on its own. This gate applies to manual launch, Windows autostart, and recovery; a tracker cannot resume capture without attendance. Clock-out stops recording and invalidates the session state immediately.
- **Remote Work permission:** the open Server session is the permission. `Project.TrackerAllowed` is still read and shown, but since decision 1a (2026-12-12) it no longer decides anything: every remote session the Server opens is recorded and uploaded, on every project. The Server supplies session and project identity; Desktop does not select or submit a local project.
- **No Overtime workflow on the Desktop (2026-12-17):** Overtime is handled entirely by the Mobile app and the Server. The Desktop has no overtime requests, prompts, sessions, state machine, notifications or clock-in flow. The only place overtime appears is the Dashboard's **Official TTS Server** tab, which shows the Server's approved Overtime figure if the Server sends it.
- **No local attendance workflow:** Manual meeting and ordinary break controls, past-meeting entry, half-day mode, and client-side daily/weekly/monthly targets have been retired. Work targets are calculated only by the TTS Server. Pause remains as a local privacy control, available only while clocked in and actively recording; Resume requires the same attendance to still be active, and clock-out clears any pause. Meeting sessions are no longer created by hand; see **Browser tab context & meeting detection** below for the automatic, local-only replacement.
- **No report exports:** PDF, CSV, and Excel export actions and automatic weekly exports are removed from the Desktop UI. Existing historical data is preserved. The tray also has no "Open Data Folder" entry; only the log folder and diagnostics bundle are exposed for support, and the local database/directory remains on disk.
- **Server-driven Visual Dashboard:** All official dashboard metrics, 14-day history, period comparisons (week/month/year), project breakdowns, targets/progress/remaining time, hourly breakdowns, timelines, and session logs are retrieved from the TTS Server (`GET /api/Attendance/tracker/dashboard/client`) as the Single Source of Truth. The Dashboard never falls back to local SQLite calculations for official metrics. Local activity recording and SQLite persistence remain strictly for attendance-bound capture, upload, and diagnostics.
- **Privacy:** Input activity is monitored with Win32 `GetLastInputInfo`. The client does not record keystrokes, URLs, clipboard contents, or screenshots, and it never stores the title of a native (non-browser) window. With **browser tab context** enabled it keeps a short label for the foreground browser tab (`chrome.exe · YouTube`) and the meeting provider when a meeting is recognised; that label is capped at 80 characters and is only sent to the Server when the Server supports it (`activityContextEnabled`). Foreground executable-name tracking, tab context, and meeting detection are each switchable in Settings.
- **Sign-in and troubleshooting:** Tenant-aware ERP login, protected device credentials, SignalR synchronization, retention, backup, diagnostics, and essential settings remain available.
- **Pause and active-presence check:** Pause is an explicit local privacy control and is offered only while the employee is clocked in, the Server permits recording, and the tracker is actually recording. Resume is offered only while that attendance is still active. Clock-out closes a pause and clears Resume. An active-presence prompt is shown only inside an active attendance session; a shift window alone never triggers it. The tray's today total is 0 before clock-in and otherwise reflects the attendance-bound local capture, floored by the Server's worked total for the same day so a machine that lost its local database (reinstall, repaired profile) still shows the day the Server already recorded.

## Browser tab context & meeting detection

Both features derive from the foreground window that the tracker already reads. Locally they power the tray and the app-usage breakdown; the **same short label** can also reach the Server as an optional field on each activity Segment — but only after the Server announces that it understands it (see *Sending the label to the Server* below).

**Tab context** answers "which tab was that `chrome.exe`?".

- Only browser executables are read (`chrome.exe`, `msedge.exe`, `firefox.exe`, `brave.exe`, `opera.exe`, `vivaldi.exe`, …). The browser's own suffix (` - Google Chrome`, ` — Mozilla Firefox`) and the `and N more pages` group marker are stripped, leading unread counters (`(3)`) are dropped, and the result is capped at 80 characters.
- The label is stored per event in `input_events.context` (schema v13) and is shown beside the executable: the tray summary reads `Top App: chrome.exe · YouTube (2h 10m)` and the live `Now:` line shows the current tab. Application usage groups by `(application, context)`, so one browser is split per tab instead of being a single opaque block.
- Nothing is stored for a native window title (`excel.exe` stays `excel.exe`), and no URL is ever read — the title is all the client has.

**Meeting detection** records a real meeting instead of counting it as plain browsing.

- A meeting is recognised from a native client (`zoom.exe`, `ms-teams.exe`/`teams.exe`, `webexmta.exe`, `wemeetapp.exe`, …) **or** a browser tab (Google Meet, Zoom web, Teams web, Webex, Jitsi, GoTo), and the title must contain a marker a live meeting actually produces (`Meet - abc-defg-hij`, `Zoom Meeting`, `Meeting | Microsoft Teams`, …). A page *about* meetings, a Teams chat, a meeting *chat*, and the Zoom home screen never match.
- The signal must stay on screen for `meeting_min_seconds` (default 10 s) before a `meeting` session is written, and the session is backdated to the first sighting so no time is lost. A glance is not a meeting.
- A signal the microphone confirms is recorded on the next tick (`MIC_CONFIRMED_MIN_SECONDS = 0`): a meeting title *plus* a live microphone in the same executable is proof the employee is in the call right now. The microphone is read live from the default capture endpoint (WASAPI audio sessions in the `Active` state, no audio captured); the consent store under `HKCU` is only the fallback, because Windows 11 build 26300 does not write it live. The Google Meet landing page (`Google Meet`, no call code) counts only while the microphone confirms it, so a tab left open all day is never a permanent meeting.
- The call ends when neither a meeting window nor the microphone has been seen for `meeting_end_grace_seconds` (default 10 s), so leaving the call shows the prompt while the tab is still on screen. Muting the microphone inside the call does not end it — Meet keeps capturing while muted — and neither does alt-tabbing, because every visible window is inspected. The two keys were defaults rather than choices across 1.7.4–1.7.7 (60/120, then 20/20), so `load_config` normalises them; a value set deliberately is kept.
- The session closes after `meeting_end_grace_seconds` (default 120 s) without the signal, at the last moment the meeting was actually visible, so alt-tabbing to answer a message does not split one meeting in two. A second provider while a meeting is open never starts a second session.
- The note carries the label the request asked for: `Meeting · Google Meet on chrome.exe`, `Meeting · Zoom on zoom.exe`, `Meeting · Zoom on chrome.exe`. While it is open the tray status reads **In Meeting**, and the presence prompt is suppressed as it was for a manual meeting.
- Detection is only active while capture is authorised (Server session, not paused, workstation unlocked, no open break). With app tracking off — or the Server withholding it — no title is read at all.
- Sessions are `source='auto'` and are never uploaded: the `client-sessions` endpoint receives closed **meeting** sessions only (break/pause and any legacy row are local-only). A meeting reaches the Server as Segment time with `isMeeting: true`, never as a session.

### Sending the label to the Server

The Server's Segment payload gains three optional fields — `context`, `isMeeting`, `meetingProvider` — described field by field in [`docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md`](docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md).

- They are sent **only** while the Server advertises `activityContextEnabled: true` in its tracker settings. Until then a Segment is exactly the five fields it always was and is not split by tab, because a field a Server silently drops is information lost for good (Segment payloads are immutable).
- When the flag is on, a tab change closes a Segment only after the previous surface held the foreground for 15 s (`MIN_CONTEXT_SECONDS`), so ordinary browsing does not fragment the day into thousands of rows.
- Rollback is the same switch: setting the flag back to `false` returns the Desktop to the old payload immediately. Segments already uploaded keep their context.
- The raw-events endpoint is unchanged — context is a Segment concept only.

Settings exposes each part separately: *Track active foreground application names*, *Show which browser tab was open*, and *Detect meetings automatically*. Config keys: `enable_window_context`, `meeting_auto_detect`, `meeting_min_seconds`, `meeting_end_grace_seconds`.

---

## Quick Start (Development Mode)

Run `python main.py --dashboard` (or `-d`) to build and open the visual dashboard immediately, without starting the tray loop.

1. Open a terminal in the `timetracker` folder.
2. Run the development batch script:
   ```cmd
   run_dev.bat
   ```
   Or run directly with Python:
   ```cmd
   pip install -r requirements.txt
   python main.py
   ```

---

## Standalone Executable & Employee Setup Installer

### 1-Click Complete Build (Recommended):
Double-click `build_installer.bat` (or run `build_installer.bat` from terminal).
The version prompt accepts only three dot-separated numbers (`x.y.z`) strictly higher than the current `APP_VERSION` (e.g. `1.9.9` after `1.9.8`); a lower, equal or malformed value is refused and the prompt asks again.

It automatically:
1. **Compiles the app package to native modules (code protection):** `scripts\compile_protected.py` runs Cython + MSVC over every module of `time_tracker/` and writes native `.pyd` files into `build_protected\` — the shipped build contains machine code, not readable `.pyc` bytecode.
   - Needs **Cython** (`pip install -r requirements.txt`), the **Visual Studio Build Tools** C++ workload (MSVC `cl.exe`) and a **Windows SDK** on the build machine. The step fails the build with a clear message when one is missing; it never falls back to an unprotected build.
   - Takes about 1.5 minutes (8 parallel compiles).
2. Compiles the protected tree into the `dist\TimeTracker\` application folder (PyInstaller onedir, run with `TT_PROTECTED=1`; runtime DLLs stay beside the app instead of being extracted to `%TEMP%\_MEI...`).
   - The PyInstaller build excludes Java JDK `bin` folders from dependency resolution so unrelated Windows API-set DLL shims are not bundled.
3. Optionally signs the executable (see [Code Signing](#code-signing-optional)).
4. Packages it into a single-file wizard installer `TimeTracker_Setup.exe`.
5. Writes `dist\version.json` (version + SHA-256) for the local update share.

### Source-code protection (release builds)

`build_installer.bat` runs `scripts\compile_protected.py` before PyInstaller. The script copies `time_tracker/` into `build\protected_compile\`, compiles every module (35 modules) to a native `.pyd` with Cython, and assembles `build_protected\`:

- `time_tracker\**\*.pyd` — native machine code (no `.py` logic, no `.pyc`).
- `time_tracker\**\__init__.py` — tiny package markers.
- `main.py` — the 7-line entry point.
- `hidden_imports.json` — every import PyInstaller must bundle; a `.pyd` carries no bytecode for PyInstaller to scan, so the list is generated from the original sources.

`TimeTracker.spec` uses that folder when `TT_PROTECTED=1` (set by `build_installer.bat`); running `pyinstaller TimeTracker.spec` directly without the variable still builds from source for local development. Tools like `pyinstxtractor` + `pycdc` no longer recover readable logic from a release build — reversing it means reversing compiled x86-64 code.

### Generated Files in `dist\`:
- `dist\TimeTracker_Setup.exe` (~27 MB): **The file to send to employees.**
  - Standard "Next -> Next -> Finish" Windows wizard.
  - No Administrator permissions needed (installs in user space).
  - Automatically registers in Windows Startup (runs silently on boot, tray only, no cmd window).
  - Seamless update support: closes any running instance, updates files, and preserves user database & settings.
- `dist\TimeTracker\`: Application folder; `TimeTracker.exe` must stay with its `_internal` support files and is not a standalone file.
- `dist\version.json`: `{ "version", "installer", "sha256", "notes" }` used by the local auto-update source.

### Windows Security notice for unsigned builds

Without an Authenticode certificate, Windows may show an unknown-publisher warning or Smart App Control may block the installer or a temporary file it loads. The temporary filename is not, by itself, proof of malware or proof that the file is safe. Disabling Smart App Control, adding broad antivirus exclusions, or renaming the temporary file is not a safe fix.

The build disables UPX to reduce one common source of heuristic alerts, but this cannot establish publisher identity or guarantee that Windows will allow an unsigned build. Verify the installer SHA-256 against the value published by the release owner and distribute it only through a trusted channel. If Microsoft Defender identifies the app as malware, submit the exact file to Microsoft's security intelligence submission portal for review. For consistent publisher verification across devices, use a trusted code-signing certificate; self-signed certificates are not trusted by other PCs by default.

---

## Code Signing (Optional)

**Free path for a pilot or a small company rollout (self-signed certificate):**

```cmd
python scripts\signing.py bootstrap
python scripts\signing.py trust
```

`bootstrap` creates a self-signed Code Signing certificate at no cost, writes `signing.json` (git-ignored) so every later `build_installer.bat` signs `TimeTracker.exe`, `TimeTracker_Setup.exe` and `dist\version.json` automatically, and exports the public half into `certificate\`. Send `certificate\Bussma-Certificate-Install.zip` to employees: they double-click `Install-Certificate.cmd` once (the certificate goes into Trusted Root and Trusted Publishers), then run the installer normally and Windows shows *Bussma EA* instead of "Unknown publisher". `python scripts\signing.py backup-key` saves a password-protected copy of the private key — do it before pinning `required_update_publisher`. A self-signed certificate does **not** clear Smart App Control; see `docs\SIGNING.md`.

The build is unsigned when no certificate is configured, so Windows cannot verify the publisher and may block it under Smart App Control. To Authenticode-sign the executable, the setup and the uninstaller with a purchased certificate, set two environment variables before running `build_installer.bat`:

```cmd
set SIGN_CERT_PATH=C:\path\to\certificate.pfx
set SIGN_CERT_PASSWORD=your-certificate-password
build_installer.bat
```

- `signtool.exe` is located automatically (PATH or the Windows SDK, versioned folders included). If it is missing, `scripts\signing.py` falls back to `Set-AuthenticodeSignature`; if there is no certificate either, signing is skipped with a warning.
- If both variables are set but signing fails, the build stops with an error instead of shipping a partially signed release.
- Never commit the certificate or its password; the variables are read at build time only.
- Preferred since 1.3.5: import the certificate into the CurrentUser store and set `SIGN_CERT_THUMBPRINT` instead — no password appears in argv or build logs. `SIGN_CERT_PATH` + `SIGN_CERT_PASSWORD` still work but are deprecated.

---

## Local Auto-Update (Optional, No Internet)

1. Build a new release (this produces `TimeTracker_Setup.exe` and `version.json`).
2. Copy both files into a shared folder or UNC path, e.g. `\\fileserver\apps\TimeTracker`.
3. Set that path in Settings -> *Update source folder* (config key `update_source_path`). Empty disables updates.

The app checks at startup and once a day. If `version.json` advertises a newer version, the tray notifies the user; on confirmation the installer's SHA-256 is verified again and the setup runs silently. After setup exits, a prompt offers **Open now** or **Later**, so the app is never launched while the installer is still running. The database and settings are preserved. Nothing is downloaded from the internet.

---

## Official TTS Server Dashboard

- **Single Source of Truth:** `DashboardDataService` in `time_tracker/reporting/visualizer.py` retrieves the unified Dashboard payload from `GET /api/Attendance/tracker/dashboard/client?date=YYYY-MM-DD` via `TrackerApiClient.get_client_dashboard()`. The client does **not** send `timeZoneId` by default: the Server then uses the employee's plan/shift zone and its stored summaries, and the response's `timeZoneId` is what defines "today" for the page.
- **Separate Official Detail Tab:** The "Official TTS Server" tab (`/api/official`) also calls `GET /api/Attendance/tracker/dashboard/employee/me?from=...&to=...` and `GET /api/Attendance/tracker/timeline?date=...` for employee KPIs and finality metadata (`isFinal`, `finalAtUtc`, `resultVersion`).
- **No local calculation fallback:** Official metrics, targets, remaining time, project totals, and historical summaries are never calculated or reconstructed from the local SQLite database.
- **Refresh and Cache Behavior:**
  - Initial load and manual refresh (`🔄 Refresh`, `/api/data?refresh=1`) fetch fresh data from the TTS Server and **replace** the previous snapshot completely (never accumulating totals).
  - Auto-polling uses a short-lived in-memory cache (`15s` TTL) and refreshes every 60 seconds while the dashboard tab is visible.
  - When the TTS Server is temporarily unavailable after a prior successful fetch, the cached snapshot is displayed with an explicit **stale-data** banner and badge (`status: "stale"`, `source: "tts-server-cache"`).
  - When no valid cached Server snapshot exists (or re-authentication is required), the Dashboard displays an explicit **unavailable / unauthenticated** error state (`status: "unavailable"` / `"unauthenticated"`).
- **Client Responsibilities:** The client continues to record attendance-bound local activity (Clock-in/Clock-out gated, Pause/Resume) and upload segments/events to the TTS Server, displaying only its own operational tracking state (`Recording`, `Paused`, `Stopped`).

## Local Data, Privacy & Retention

- Database: `%LOCALAPPDATA%\TimeTracker\data.db`; settings: `%LOCALAPPDATA%\TimeTracker\config.json`.
- Optional ERP device credentials: `%LOCALAPPDATA%\TimeTracker\tracker_device_auth.bin` (encrypted with Windows DPAPI).
- Backups: `%USERPROFILE%\Documents\TimeTracker\Backups`; reports: `%USERPROFILE%\Documents\TimeTracker\Reports`.
- Raw input events older than `retention_days` (default 90, `0` = forever) are aggregated into `daily_summary` and then deleted. Aggregated days remain visible in every report.
- No telemetry. Activity upload happens only in the Remote Work flow described below. The dashboard is an optional loopback-only HTTP server (`127.0.0.1`, 128-bit token, disable with `enable_dashboard_server=false`), and the optional auto-update can use either a user-configured local/UNC share or an HTTPS update URL; both are strictly opt-in.

## ERP Sign-in, read-only server state, and live updates (Phase 2)

- API base URL defaults to `https://apiv2.bussma.com`; expand **Server URL** on the login form to change it. The form asks for the company tenant code (`X-Tenant`), ERP email, and password.
- First sign-in calls `POST /api/tracker/auth/login`. The password is sent over HTTPS for authentication only and is never written to disk.
- The device token, server URL, tenant, email, and stable device id are protected with Windows DPAPI in `tracker_device_auth.bin`. The short-lived access token stays in memory; on later launches, the app calls `POST /api/tracker/auth/token` to obtain a fresh one.
- If the server rejects the saved device token, the app asks the employee to sign in again. If login cannot be completed or the login window is closed, the application exits before tracking starts.
- After sign-in, the client calls `POST /api/Attendance/tracker/hello` and displays the employee, active server session, and its project as read-only ERP state. **Retry server session** calls the documented `GET /api/Attendance/tracker/current`. The Server shift participates in capture eligibility; Server holidays remain Server-owned and are not merged into local history calculations.
- A 401 on a server request triggers one device-token refresh and request retry. Network failures are surfaced and retried from the tray; cached server state never creates fresh capture eligibility. Local project tags remain separate from the server's official current project.
- The client connects to `/hubs/tracker` with the current access token in the documented `Authorization: Bearer` header. It invokes `Hello({clientVersion,timeZoneId})` after each connection and reconnect to refresh server state; `SessionChanged`, `SettingsChanged`, and matching `ReloginRequired` events are handled without uploading client activity.
- Reconnects use a fresh connection and a refreshed access token, with bounded retries and a manual tray retry after repeated outages. While SignalR is unavailable, the client refreshes the current session every 15 seconds through the documented `GET /api/Attendance/tracker/current`. `SettingsChanged` updates only the in-memory settings snapshot; official schedule data remains server-owned.
- **Log out** from the tray's right-click menu revokes this device on the server, removes the saved profile, and closes the app.
- The project and session remain server-owned and read-only. Local tracking and SQLite history remain separate; local reports do not infer official attendance from a local schedule.

## Remote Work activity synchronization (Phase 1)

- The Mobile app starts/ends Remote Work and selects the Server project; the Desktop never does. The Server's `Hello`, `GET /current`, and `SessionChanged` are the only sources of the active session.
- While an open Mobile Remote Work session permits tracking, the Desktop uploads raw input timestamps (Unix seconds, `POST /api/Attendance/tracker/events`) and continuous foreground-application Segments (`POST /api/Attendance/tracker/activity-segments`). Nothing else is sent: no keystrokes, typed text, native window titles, URLs, clipboard, or screenshots. A Segment also carries the short browser-tab / meeting label (`context`, `isMeeting`, `meetingProvider`) **only when the Server advertises `activityContextEnabled`**; the detected meeting sessions themselves are never uploaded.
- Segments use a stable client ID and remember their original UTC instants. Every item is acknowledged individually. Accepted (`saved`/`unchanged`) and finally refused (`refused`) items are removed locally; a Segment that is not wholly inside the session (`outside`) is re-split against a refreshed session with a new ID; a same-ID/different-payload answer (`conflict`) is retained for support; timeouts, `429`, `5xx`, and sign-in failures are retried with the identical bytes and bounded backoff.
- `trackerAllowed` is no longer a collection condition (decision 1a, 2026-12-12): a session the Server opens is recorded and uploaded whatever the project's flag says, so a project admin switching the desktop tracker off cannot leave an employee with a clock running and nothing recorded. The flag is still displayed where it matters (the project list), never as a silent block.
- Evidence is durable before upload (SQLite Outbox) and survives a crash or restart; interrupted uploads return to the retry queue with the same IDs. The Server remains authoritative for validation, official figures, and day finality.
- **Autostart is a hidden watcher.** The Windows autostart entry passes `--autostart`. Both automatic and manual launches use the same fresh Server eligibility rules for capture. Overtime is not part of the Desktop at all; those decisions belong to Server/Mobile.
- A Desktop shutdown, crash, or sleep never ends the official Mobile session; only the Server/Mobile lifecycle does.
- Official shift times and holidays are Server-owned (`Hello.shift` / `Hello.holidays`), not editable or stored as local configuration. Old `work_start`, `work_end`, `work_days`, and `holidays` keys are removed from existing config files on load. The local end-of-day summary has been removed. After `SessionChanged`, Desktop reports a mobile clock-out only when the prior session/attendance matches a non-null `clockOutAtUtc` from `/api/Attendance/state` and capture is no longer authorized.
- Local reports count observed tracked intervals without applying a local work calendar. They do not infer late arrival, shift remaining, or holiday/weekend status from time of day. The client stores no daily, weekly, or monthly target and performs no target/progress/remaining calculation; those figures are Server-owned.

---

## Logging, Crash Capture & Diagnostics

Every run writes to `%LOCALAPPDATA%\TimeTracker`:

| File | Content | Rotation |
| --- | --- | --- |
| `timetracker.log` | INFO and above (DEBUG with `--verbose` or `log_level`) | 5 MB x 5 |
| `timetracker-errors.log` | WARNING/ERROR/CRITICAL only, for quick triage | 2 MB x 3 |
| `timetracker-faults.log` | Native crash stacks (`faulthandler`) | 1 MB x 1 |

Each line carries milliseconds, the thread name, an 8-character session id, the module and the
line number:

```
2026-11-17 11:15:01.475 INFO  [MainThread] [8b631a55] root:159 - Database initialized at ...
```

Every start writes a banner with the version, PID, executable, frozen flag, Python and Windows
build, locale, elevation, data dir and effective level, so one log excerpt is enough to reproduce
a report.

- **Verbosity:** `log_level` in `config.json` (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`;
  default `INFO`) or `TimeTracker.exe --verbose` for a single session. Changing it in Settings
  applies live.
- **Crash capture:** unhandled exceptions (main thread *and* worker threads) are logged as CRITICAL
  with the full traceback, native faults are captured by `faulthandler`, and a fatal error shows a
  dialog that offers to open the log folder - the windowed build has no console, so nothing is
  silent any more.
- **Support bundle:** tray menu -> *Create Diagnostics Bundle...* (or
  `TimeTracker.exe --diagnostics`, which works even when the tray is broken) writes a zip with the
  logs, `system.txt`, `session.json` and `config.json` to
  `Documents\TimeTracker\Diagnostics`. Nothing is uploaded; send the zip yourself.
- **Log level is a persisted setting:** see `DECISIONS.md` section 9.2.1.

---

## Tests

```cmd
python -m pytest tests -q
```

The suite is fully offline and has grown past older release counts. Run `python -m pytest tests -q` for the current verified count. Coverage includes the grace model, interval algebra, presence-credit cap, meeting/break accounting (D1/D2), migrations (including a simulated crash), retention aggregation, holiday import, CSV encoding, projects, updater path safety, pause sessions, i18n key coverage, logging/rotation/crash capture/diagnostics bundles, ERP sign-in/API/SignalR behavior, quit hardening and the dashboard (including `</script>` escaping).

A single instance per Windows session is enforced with the `Local\TimeTrackerSingleton` mutex, so a second Windows user (RDP / fast user switching) gets their own instance.

---

## Multi-Employee Report Aggregator (for Managers)

Run the aggregator tool:
```cmd
python scripts/aggregate_reports.py
```
Presents a folder picker to select the directory containing employee `TimeReport_*.xlsx` files, then generates `Team_Consolidated_Report_<date>.xlsx` with team totals, daily breakdowns, and top applications across all team members.

The `What's changed` sections below are **historical release notes**: their test counts and build sizes describe those specific releases, not the current state (see *Current status* above).

## What's changed in 1.5.2

- **The presence prompt follows the interval you set, inside the Server's limit.** 1.4.8 made the
  cadence Server-owned and turned the Settings field read-only, which left the desktop value
  unreachable: the prompt kept arriving after the organization's default three minutes even when
  the employee had set one. The field is editable again and offers **1 to `presenceCheckMinutes`**
  minutes — the Server's value is both the ceiling and the credit cap per confirmation, so a longer
  interval (hours) would let one confirmation credit a whole day, and below one minute the prompt
  would ask while the employee is still typing. Saving stores the choice in
  `presence_check_override_min` (`0` = follow the Server). A Server `0` now means **"not
  configured"** and falls back to the 3-minute default instead of switching the prompt off; the
  local "Presence check" switch is the only way to turn it off.
- **The cadence is logged once per change:**
  `Presence check: every N min (organization=…, desktop override=…, offline fallback=…)`, so a
  prompt that arrives at the wrong moment can be explained from the log instead of guessed at.
- **Clocking out closes the "You are now working Remote" banner.** A clock-out inside the shift
  window used to look exactly like "never clocked in": the state machine went
  `REMOTE_ACTIVE → MISSING_CLOCKIN_PROMPTED`, and the banner-creation path reuses an existing
  banner instead of replacing it, so the green success banner (with a duration that kept
  counting) stayed on screen. `MCState.CLOCKED_OUT` now ends the session, and leaving
  `REMOTE_ACTIVE` always closes the banner first. Capture had already stopped at the clock-out.
- Tests: 4 new cases in `tests/test_tracker.py` (override shortens, override cannot lengthen,
  Server `0` wins, override ignored while offline) and 3 in
  `tests/test_missing_clockin_integration.py` (clock-out today, yesterday's clock-out still
  prompts, leaving `REMOTE_ACTIVE` closes the banner); 697 tests pass.

## What's changed in 1.5.4

- **Database access got ~1000× cheaper.** `Database` opened a connection, set three
  PRAGMAs, ran one statement and closed it on *every* operation, while holding the write
  lock: ~12 ms per call, and every other thread waited for it. It now keeps one connection
  per database (`Database.close()` drops it, `close_databases_under(dir)` drops the ones
  inside a directory), retries a busy database with the 200 ms backoff **outside** the lock,
  and rolls back — instead of closing — when an operation raises. Measured: 12.5 ms → 0.01 ms
  per operation, the test suite 224 s → 48 s, `scripts/smoke_test.py` 108 s → 7.6 s.
  Anything that deletes a database file must call `close()` first (Windows refuses to delete
  an open file); the test suite does it from `conftest`. See `docs/DECISIONS.md` §52.
- **Silent UI failures are now visible in the log.** 49 `except Exception: pass` blocks in
  the dialogs, the tray, the banner, the tracker and the updater log at `debug` with the
  traceback; the seven inside `logging_setup.py` stay silent on purpose (logging from inside
  the logging handler recurses).

- **The dashboard stopped mixing two time zones.** The page used the device zone for
  `/api/data` and the Server's plan zone for `/api/official`, so the same day could read
  differently before and after a refresh. `get_client_dashboard()` no longer sends
  `timeZoneId` unless a caller asks for it: the Server falls back to the employee's plan
  zone and its stored summaries, and the `timeZoneId` it returns is what defines "today"
  for the page (`DashboardDataService.today()`).
- **The Server's session-close facts are consumed.** `SessionClosed` is subscribed, and
  `Hello.lastClosedSession` is parsed, so a session the Server closed (auto clock-out,
  project switch, admin override, missed clock-out) tells the employee *why*.
- **The local dashboard server serves requests concurrently.** `ThreadingTCPServer` replaces
  the single-threaded `TCPServer`: a slow Server call no longer blocks `/api/ping` or the
  page's other fetches.
- **The update fallback builds the right release tag.** `safe_version_slug` (`1.5.4` →
  `1_5_4`) was used for the GitHub tag as well as for filenames, so a manifest without
  `download_url` produced a 404. The tag keeps its dots.
- **The diagnostics bundle works again.** `create_diagnostics_bundle` was used in
  `ui/tray.py` without being imported, so the button always reported a failure.
- **Ten minutes away closes the session, and the return is explained.** A running Desktop
  never stops talking to the Server, so FR-08's "the client went quiet" clock-out could never
  fire while the app was open: an employee could leave at 11:00 with a clock-in open and the
  tray still said "working Remote" at 16:00. `core/away_clockout.py` now decides, from idle
  time and the lock state, when an attendance has been away for the ten-minute grace
  (five until 2026-12-09, when the owner asked for ten), and
  `TrayApp` closes it through the same `POST /api/Attendance/clock-out` the mobile uses
  (`departure: "break"`, so the Server does not demand an early reason nobody is there to
  answer). A lock is measured from the lock — Windows reports ~30 minutes of idle while the
  workstation is locked — and a sleep gap counts as away time. The state machine no longer
  treats *every* close as "finished for the day": `employeeClockOut` and the Server's
  end-of-day close stay silent, while `autoClockOut` (and a close the guard recorded in
  `last_auto_clockout.json`) brings the prompt back with "You were clocked out
  automatically — clock in again on the mobile app". A closed application still cannot send
  anything, so that case stays with the Server; the Desktop's part is the return.
  `tests/test_away_clockout.py` (21) and `TestAutomaticClose` (10) pin it.
- **Smaller fixes.** The outbox drain interval is 60 s; `clock_out_remote()` sends
  `departure` only when the caller passes one; the archived-project message names the
  project; tests: 920 pass.
- **One palette for the dashboard and the windows (2026-12-07).** `ui/theme.py` mirrors the
  dashboard's light/dark/warm tokens; `UI` reads the active palette when a dialog opens, so
  choosing "dark" no longer leaves white Tkinter windows behind. The light theme keeps the
  native platform widgets untouched. `tests/test_ui_theme.py`.
- **The tray says why recording stopped.** `CapturePolicy.block_reason` names one cause
  (`no_session` / `tracking_off` / `project_blocked` / `offline`); the tooltip and the status
  submenu show it next to `Last sync:`. Reconnecting the hub now flushes the outbox
  immediately. `tests/test_tray_status_and_guards.py`.
- **The Missing Clock-in banner can be dragged, and ✕ snoozes it for 30 minutes** instead of
  hiding it for the rest of the shift; the prompt returns on the next poll after the window
  passes. `tests/test_banner_hide.py`, `TestSnooze` in `tests/test_missing_clockin_state.py`.
- **A clock-out that loses the race is not an error.** The Server's no-contact rule closes a
  session after five minutes without contact and the Desktop's away guard after ten minutes
  away; `AlreadyClockedOut` and
  `NoOpenAttendance` now count as success instead of surfacing "sync failed" for a clock-out
  that already happened. The same pass found that `parse_clock_out_result` read `success` while
  the Server sends **`succeeded`**, so `succeeded: false` parsed as `None` and defaulted to
  `True` — a silent false-success. `tests/test_tts_api.py` (11 clock-out tests).
- **The token carries the device claim from the first launch after upgrade.** The Server's
  no-contact auto clock-out only applies to tokens holding `tracker_device_id`, and the client
  only refreshes after a 401 — which a long-lived token may never produce. One forced refresh
  per install, gated on the `device_claim_refreshed_v1` flag and persisted only on success.
- **An unusable project time zone is no longer silent.** `_zone()` returns `None` for anything
  `zoneinfo` cannot resolve (a Windows id such as `"Egypt Standard Time"` arrives verbatim), and
  every shift window then becomes uncomputable — capture stops with no cause in the log. It is
  now logged once per distinct bad id, naming the fix. `docs/DECISIONS.md` §60–§61.
- **Dashboard:** print / save-as-PDF with a print stylesheet, a skeleton loader while the
  Server calls are in flight, and `aria-*` coverage from 12 to 54 (live status bar, KPI groups,
  a real tablist). The Official tab's three Server reads now run concurrently, so it opens
  after the slowest one instead of their sum.
- **The updater's signature check was asking PowerShell for the status of nothing.** The file
  path was passed as a trailing argument after `-Command`, which PowerShell concatenates into
  the command *text* — so `$args[0]` was `$null`, the query returned an empty string, and the
  check failed. Invisible while `required_update_publisher` is empty; the moment it was pinned,
  **every update would have been refused**, including correctly signed ones. The path now travels
  through the environment and the command string is a constant.
- **The build refuses to publish an installer the updater would reject.** `scripts/signing.py`
  resolves the certificate from `signing.json` or the store, `build_installer.bat` signs and then
  verifies, and `upload_release.py` re-checks before uploading — so pinning a publisher can no
  longer strand every employee on an old version. Signing now timestamps (`/tr`), without which
  every published installer would start failing on the certificate's expiry date.
  `docs/SIGNING.md` covers the part that cannot be engineered away: **Smart App Control only
  trusts certificates from a CA in the Microsoft Trusted Root Program**, so a self-signed
  certificate secures the update channel but does not clear a fresh-install block.
  `tests/test_update_signing.py` (25).

## What's changed in 1.7.10 (2026-12-14)

- **A clock-in outside the shift window shows its confirmation card again.**
  The state machine checked the shift window before the live remote session, so
  a 00:17 phone clock-in was recorded but never painted the green "You are now
  working Remote" card — and the card also vanished at 17:01 while the phone
  session was still open. The session now wins: the card appears at any hour,
  uses the session's own check-in time, and closes on clock-out. On-site
  attendance outside the window stays silent. `docs/DECISIONS.md` §92.

## What's changed in 1.4.8

- **The Server now owns the presence-check cadence.** `presenceCheckMinutes` was parsed from
  `GET /api/tracker/settings/{employeeId}` but never applied: the "Are you still working?" prompt
  was driven by the local, user-editable `active_check_interval_min`. Because the Server credits at
  most `presenceCheckMinutes × 60` seconds per confirmation, any mismatch silently discarded
  employee time. `Tracker._evaluate_active_check` now derives its interval from
  `tracker.presence_check_minutes`, and a Server value of `0` disables the prompt entirely.
  The Settings dialog shows the interval read-only with a "managed by your organization" hint
  instead of an editable spinbox that no longer does anything, and saving no longer rewrites
  `active_check_interval_min` while the Server owns the value.
- **Idle threshold aligned with the Server.** `DEFAULT_GRACE_PERIOD_SECONDS` changed from 300 to
  180 to match `TrackerUserSettings.DefaultIdleThresholdSeconds`. A `grace_period_seconds` of 300
  already stored in `config.json` (the retired default, never exposed in the Settings UI) is
  normalised to 180 on load.
- Tests: 5 new cases covering Server override, `0` = disabled, clamping/clearing and the
  hello→`SettingsChanged`→`None` round trip; the 3 suites asserting the old 300 default were
  updated.

## What's changed in 1.3.5

- **Startup crash fixed in the shipped build.** The 1.3.4 binary built on 2026-11-15 aborted
  immediately after launch with `ValueError: <function TrayApp._build_menu.<locals>.<lambda>>`
  from `pystray._base._assert_action`, so "Launch TimeTracker" appeared to do nothing. The cause
  was a project menu entry whose action took three arguments (`icon`, `item`, a defaulted
  `pid`); pystray only accepts zero, one or two. The source was corrected to build per-project
  callbacks with a factory, and this release rebuilds the binary from that source.
  `tests/test_projects.py::test_tray_menu_builds_with_projects` now covers it.
- Version bumped so installs of the broken 1.3.4 are offered this build by the updater
  (`is_newer` requires a strictly greater version).
- **New: a real logging and crash-reporting subsystem** (`logging_setup.py`). Three rotating UTF-8
  files (`timetracker.log`, `timetracker-errors.log`, `timetracker-faults.log`), millisecond
  timestamps, thread names, per-run session ids, a startup banner, `sys`/`threading` excepthooks,
  `faulthandler` for native crashes, a fatal-error dialog that offers to open the log folder,
  tray entries *Open Log Folder* / *Create Diagnostics Bundle...*, and the `--verbose` and
  `--diagnostics` command-line flags. Verbosity is a persisted setting (`log_level`, default
  `INFO`). Details in *Logging, Crash Capture & Diagnostics* above and `DECISIONS.md` §30.
- Saving the Settings dialog no longer resets `enable_dashboard_server`,
  `enable_smart_meeting_detection`, `smart_meeting_cooldown_minutes` and `log_level` to their
  defaults.

## What's changed in 1.3.2

- **Older dashboard days are filled automatically.** A new aggregation pass runs at startup
  (background thread), after midnight, and before every dashboard/export build, so days 15-90 can
  no longer appear empty. It is idempotent, never touches today, and the retention purge refuses
  to delete raw events for a day that has not been aggregated yet.
- **Weekend / out-of-hours meetings are no longer silently dropped.** Starting such a meeting asks
  once whether it is Overtime; declining is reported in a notification and the time shows up in the
  report as **Unclassified Meeting Hours** (new last column in the Excel/CSV daily summary).
  "Add Past Meeting" gained a "Count as overtime" checkbox (default checked) and a reason selector.
- **The database is backed up before any schema upgrade** to
  `Backups\pre_migration_v<old>_to_v<new>_<timestamp>.db` (sqlite3 backup API). If the copy fails the
  upgrade is aborted with an error dialog. These copies are kept for 30 days and are not affected
  by `backup_keep_count`.
- **Overtime prompts answer themselves after 90 s** (configurable: `overtime_prompt_timeout_seconds`,
  30-600, in `config.json`). The original `MANUAL_QA.md` acceptance steps are no longer in the workspace.
- **Per-monitor DPI awareness** is enabled before Tk starts, dialogs are sized from the screen
  DPI and capped to 90% of the screen, and every Settings tab scrolls (canvas + mouse wheel).
- **The Arabic UI is properly mirrored.** Settings, Pause, Past Meeting, Meeting Note, About,
  Overtime, Consent, the presence popup and the update/date-range dialogs right-align labels,
  mirror grid columns, flip pack sides and move checkboxes/radios to the right. Latin words and
  numbers are wrapped in direction marks so they cannot scramble. Switching the language in
  Settings mirrors the window live, and the bilingual headers are gone: the section titles show
  only "Language" / "اللغة" and "Update" / "التحديث" for the current language.
- **Tests:** 237 passing (`python -m pytest tests -q`). New `scripts/smoke_test.py` simulates a full
  work week in a temporary folder and prints a PASS/FAIL invariant table.

### Verified in this pass / not verified

- Verified: the 237 automated tests and `scripts/smoke_test.py` (both run on Windows, Python 3.11).
- **Build:** `build_installer.bat` completed (PyInstaller 6.22.3 + Inno Setup 6), producing
  `dist\TimeTracker.exe` (19.5 MiB) and `dist\TimeTracker_Setup.exe` (21.1 MiB). `dist\version.json`
  reports **1.3.2** with the SHA-256 of the new installer (recomputed afterwards and matched), and
  `installer.iss` carries the same version. Code signing was skipped gracefully — the run printed
  `Signed: no` because no certificate variables are set.
- **Not run in this pass:** GUI checks (`MANUAL_QA.md` is no longer present in the workspace).
### Measurements (v1.3.2, `python scripts/benchmark.py`)

Measured on the Windows development machine, 60 000 stored events over 90 days, Python 3.11:

| Metric | Value |
|---|---|
| CPU time per tick (day-metrics refresh), average | **5.00 ms** |
| CPU time per tick, max of 40 samples | **6.17 ms** |
| Dashboard build, 90 days, first build (includes the aggregation pass) | **4.96 s** |
| Dashboard build, 90 days, repeat build | **1.34 s** |
| Dashboard HTML size | **0.37 MiB** |
| Startup: process folder → database open → first tick | **981 ms** |
| Process RAM after 5 minutes of simulated 5 s ticks | **60.8 MB RSS** |

These replace the unverified figures from earlier releases. Re-run `scripts/benchmark.py` after
any change that touches the calculator, retention or the dashboard.
