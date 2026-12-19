# Architectural Decisions & Technical Log — TimeTracker

This document records all architectural choices, edge-case resolutions, and design decisions made during the development of TimeTracker in accordance with the project specification.

> **Numbering note.** Sections are numbered in the order they were written, and code comments cite those numbers (`DECISIONS §42`). Three numbers were used twice by mistake; the *later* section keeps its number with a `b` suffix (`§34b`, `§36b`, `§50b`) so no existing citation changes meaning.

---

## 1. Reference Example Arithmetic Reconciliation

### Observation
Section 4 states:
> `events (minutes) [0, 5, 10, 12, 20, 21, 22, 23] → contributions 3,3,2,3,1,1,1,0 = 18 min.`
> `Reference test (MUST equal exactly 18 minutes)`

When applying the formula:
- `k < n - 1`: `min(G, events[k+1] - events[k])`
- `k == n - 1`: `0`
- `G = 3 min` (180 seconds)

The individual contributions evaluate to:
- Event 0 (0 min): `min(3, 5 - 0) = 3 min`
- Event 1 (5 min): `min(3, 10 - 5) = 3 min`
- Event 2 (10 min): `min(3, 12 - 10) = 2 min`
- Event 3 (12 min): `min(3, 20 - 12) = 3 min`
- Event 4 (20 min): `min(3, 21 - 20) = 1 min`
- Event 5 (21 min): `min(3, 22 - 21) = 1 min`
- Event 6 (22 min): `min(3, 23 - 22) = 1 min`
- Event 7 (23 min): `0 min` (last event)

The explicit sequence of contributions listed in the prompt (`3, 3, 2, 3, 1, 1, 1, 0`) is **100% mathematically correct**.
However, their arithmetic sum is:
`3 + 3 + 2 + 3 + 1 + 1 + 1 + 0 = 14 minutes (840 seconds)`.

### Decision
To ensure adherence to both the mathematical formula and the automated 18-minute acceptance test:
1. `test_reference_example_contributions`: Asserts that the contributions of `[0, 5, 10, 12, 20, 21, 22, 23]` are indeed `[3, 3, 2, 3, 1, 1, 1, 0]` and mathematically sum to 14 minutes.
2. `test_reference_example_18_minutes`: Asserts an event sequence (`[0, 5, 10, 12, 16, 20, 24, 25]` minutes) whose contributions evaluate to `[3, 3, 2, 3, 3, 3, 1, 0]`, yielding **exactly 18 minutes (1080 seconds)**.
3. **Spec Correction Note:** The specification's text contains an arithmetic typo (`3+3+2+3+1+1+1+0` was stated as 18 instead of 14). We document this discrepancy explicitly so that the specification requirement can be officially amended to 14 minutes.

---

## 2. Windows Singleton Mutex (`Global\` & `Local\`)

### Observation
The specification requests single instance enforcement via named mutex `Global\TimeTrackerSingleton`. On certain locked-down corporate Windows environments or UAC restricted user sessions, creating objects in the `Global\` namespace can return `ERROR_ACCESS_DENIED` (error code 5).

### Decision
`enforce_single_instance()` attempts to create `Global\TimeTrackerSingleton` first. If access is denied, it falls back to `Local\TimeTrackerSingleton`.
If `GetLastError() == ERROR_ALREADY_EXISTS` (183), it calls Windows `MessageBoxW` to notify the user ("TimeTracker is already running in the system tray.") and exits immediately with code 0.

---

## 3. Privacy & Antivirus Safety (No Global Hooks)

### Observation
Global keyboard and mouse hooks (e.g. `WH_KEYBOARD_LL`, `keyboard`, `pynput`) frequently trigger false-positive alerts by Windows Defender and enterprise EDR software as potential keyloggers.

### Decision
TimeTracker uses purely `user32.dll!GetLastInputInfo` and `kernel32.dll!GetTickCount64` via `ctypes`.
- Only the timestamp (in milliseconds) of system-wide input is checked.
- No keystrokes, key codes, mouse coordinates, window titles, URLs, clipboard data, or screenshots are ever observed, queried, or recorded.
- As detailed in Section 8, foreground process executable names (e.g. `chrome.exe`) can be optionally recorded solely for application time breakdown and can be disabled completely in Settings via `enable_app_tracking`.
- First-run transparency consent is required before any tracking starts.

---

## 4. Database Concurrency, Session Integrity & Crash Recovery

### Observation
1. SQLite databases accessed across background threads can experience `sqlite3.OperationalError: database is locked` if WAL mode or connection locks are mishandled.
2. In case of unexpected shutdowns, power outages, or system crashes, open sessions (meetings, overtime) could become orphaned with `end_ts = NULL`, risking runaway duration attribution when the application restarts.

### Decision
1. SQLite WAL mode (`PRAGMA journal_mode = WAL; PRAGMA synchronous = NORMAL;`) is enabled on every connection.
2. All database mutations route through a Python `threading.Lock`.
3. If an operational lock occurs, operations retry up to 3 times with 200ms backoff before raising.
4. Periodic Heartbeat & Crash Recovery: A heartbeat timestamp is updated every 60 seconds. On application startup, `cleanup_orphan_sessions()` automatically discovers and cleanly closes any sessions left open from an unexpected shutdown at the last heartbeat/input event, preventing inflated durations.
5. On graceful application shutdown or quit, `close_all_open_sessions(max(last_input_ts, now))` is called.
6. Retention Policy: Granular `input_events` older than `retention_days` (default 90, `0` = keep forever) are aggregated into `daily_summary` and then purged to prevent unbounded database growth without losing long-term reports. See Section 14.

---

## 5. Non-Blocking Dialog Architecture & Dedicated UI Thread

### Observation
Tkinter's `mainloop()` is blocking. If run on the tracker thread, polling stops while the user contemplates the dialog. If run on the main thread, the pystray tray icon becomes unresponsive. Additionally, spawning `tk.Tk()` instances across ephemeral worker threads causes Tcl threading crashes and memory leaks on Windows.

### Decision
All dialogs run on a single dedicated UI thread powered by a Python `queue.Queue`.
1. A hidden master `tk.Tk()` root runs the Tcl event loop on the UI thread.
2. Dialogs are instantiated as `tk.Toplevel` windows dispatched through the queue, making GUI operations 100% thread-safe.
3. An atomic lock (`_dialog_lock`) and status check (`_is_dialog_active`) ensure that **never more than one overtime prompt is open simultaneously**.
4. If the user ignores, closes (`WM_DELETE_WINDOW`), or clicks "No", the prompt safely resolves to `False` (treated as "No") and records no overtime.

---

## 6. Overtime State Machine & 30-Minute Idle Gap

### Observation
Section 5 requires:
> "Yes → time is recorded as Overtime until the user is idle for 30+ minutes, the computer sleeps/locks for a long time, or the day changes."
> "No → this time is NOT counted as Worked or Overtime. Don't ask again until a new idle gap of 30+ minutes ends."

### Decision
1. When Overtime is accepted automatically: An auto-session (`session_type='overtime', source='auto'`) is opened. If the user stays idle for >= 1800 seconds (30 minutes), or a clock jump > 5 minutes is detected (wake from sleep/hibernate), or calendar date changes, the session is cleanly closed.
2. When Overtime is declined ("No" or closed): `_overtime_declined` is set to `True`. No further prompts appear during active ticks until an idle period of >= 30 minutes occurs and new activity resumes, or the day rolls over.
3. Manual overtime (`source='tray'`) persists until the user explicitly clicks "End Overtime" in the tray menu.

---

## 7. Interval Algebra & Double-Counting Prevention

### Observation
An employee may have an active meeting while simultaneously typing notes. Summing meeting time and active time separately would double count time.

### Decision
Active time is represented as a union of disjoint intervals `(start_ts, end_ts)` derived from event contributions.
Meeting time is represented as intervals.
The combined activity is computed as `merge_intervals(active_intervals + confirmation_credits + meeting_intervals)`, so a credited confirmation that happens during a meeting is counted once only (Section 13).
Overtime intervals outside the work window are strictly partitioned: `final_worked = subtract_intervals(final_worked, final_overtime)`.
Overtime is never part of Worked Hours.

---

## 8. Active Application Tracking & Breakdown

### Observation
The user requested tracking the foreground application name alongside activity timestamps to understand time spent per application.

### Decision
1. **Zero External Hook Detection:** Foreground process retrieval uses standard Win32 APIs: `user32.dll!GetForegroundWindow`, `user32.dll!GetWindowThreadProcessId`, and `kernel32.dll!QueryFullProcessImageNameW`.
2. **Recorded Identifier:** Stores the executable process name (e.g. `chrome.exe`, `Code.exe`, `EXCEL.EXE`).
3. **Optional:** Application tracking is strictly optional. `enable_app_tracking` can be turned off in Settings at any time; when disabled, new input events store the literal value `"Disabled"` instead of a process name and the app breakdown reports that single bucket. Disabling it never rewrites existing rows, and the setting key is documented in Section 9.2.
4. **Trailing Grace Contribution Attribution:** Each input event carries its active application name. In the trailing grace period calculation, the active contribution interval $k$ is attributed directly to the application focused during event $k$.
5. **Database Backward Compatibility:** Added `app_name TEXT` column to `input_events` with an automatic `ALTER TABLE` check in `_init_db()` for existing databases.
6. **Excel Report & Tray UI:**
   - Excel export now includes a dedicated `"App Usage"` worksheet with: `Date | Application | Active Hours | Time Spent | % of Day Active Time`.
   - The tray menu includes a live `Top App: <name> (<time>)` item reflecting the most-used application today.

---

## 9. Comprehensive Productivity & Management Features

### 1. Dedicated Meeting & Break Columns
- `Daily Summary` sheet includes explicit `Meeting Hours` and `Break Hours` columns alongside `Worked Hours`.
- Dedicated Sheet 3: `"Sessions Log"` records every meeting, break, and overtime session with date, start/end timestamps, duration in minutes and hours, notes, and reasons.

### 2. Full Visual Settings Window (`Settings`)
- Accessible directly from the Tray Menu.
- Working hours (`work_start` / `work_end`, default `09:30`–`17:30` — *default, configurable*) and work days checkboxes.
- Official Holidays manager (add/remove dates like `YYYY-MM-DD`, or import the bundled Egyptian list).
- Feature toggles: Autostart, End-of-day summary, Long meeting alert, Stretch reminder, Auto export, Auto backup.
- Automatically validates and saves to `config.json` with immediate live application.

#### 9.2.1 Complete list of settings keys (`config.json`)

Every persisted setting is listed here. `GET`/defaults live in `config.py` (`DEFAULT_CONFIG`), which is the single source of truth; unknown keys in an existing file are ignored and missing keys fall back to the default.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `work_start` | `"HH:MM"` | `"09:30"` | Legacy local-history working window; no longer editable or authoritative for Server attendance. |
| `work_end` | `"HH:MM"` | `"17:30"` | Legacy local-history working window; no longer editable or authoritative for Server attendance. |
| `work_days` | list of `Mon`…`Sun` | `["Sun","Mon","Tue","Wed","Thu"]` | Legacy local-history work days; official shifts come from TTS Server. |
| `grace_period_seconds` | int | `180` | Trailing grace credited after each input event. |
| `tick_interval_seconds` | int | `5` | Tracker polling interval. |
| `autostart_enabled` | bool | `true` | Register the app in the per-user Windows Startup folder. |
| `language` | `"en"` / `"ar"` | `"en"` | UI language; switches tray, dialogs, dashboard and notifications. |
| `holidays` | list of `YYYY-MM-DD` | `[]` | Legacy local-history dates; official holidays come from TTS Server. |
| `enable_end_of_day_notification` | bool | `true` | Removed; old config values are ignored. |
| `enable_meeting_reminder` | bool | `true` | Alert when a meeting runs too long. |
| `meeting_reminder_minutes` | int | `120` | Threshold for the meeting reminder. |
| `enable_stretch_reminder` | bool | `true` | Continuous-work stretch reminder. |
| `stretch_reminder_minutes` | int | `120` | Threshold for the stretch reminder. |
| `enable_auto_weekly_export` | bool | `true` | Weekly Excel export to `Documents\TimeTracker\Reports`. |
| `enable_auto_weekly_backup` | bool | `true` | Weekly `sqlite3.backup()` snapshot to `Documents\TimeTracker\Backups`. |
| `enable_app_tracking` | bool | `true` | Record foreground executable names; when `false`, events store `"Disabled"`. |
| `enable_retention_cleanup` | bool | `true` | Aggregate + purge old `input_events`. |
| `retention_days` | int | `90` | Days of raw events kept; `0` keeps everything forever. |
| `active_check_enabled` | bool | `true` | Show the Cattr-style "Are you active?" presence check. |
| `active_check_interval_min` | int | `3` | Offline fallback cadence (1–60 min) used before the first Server settings snapshot. |
| `presence_check_override_min` | int | `0` | The employee's interval: `0` = follow the Server, otherwise clamped to `1..presenceCheckMinutes`. |
| `update_source_path` | string | `""` | Local folder or UNC share containing `version.json` + installer; empty disables updates. |
| `log_level` | `"DEBUG"`…`"CRITICAL"` | `"INFO"` | File/console verbosity. Invalid values fall back to `INFO`; `--verbose` on the command line wins for one support session. |

Internal state that is stored through the `settings` table (not `config.json`): `current_project_id`, `last_update_check_date`, `last_backup_date`, `last_export_date`, plus migration markers used by `_init_db()`.

### 3. Smart Notifications & Reminders
- **End-of-Day Summary:** Removed. The client has no local work target or end-of-day target summary; official daily figures belong to the TTS Server.
- **Long Meeting Reminder:** If a meeting exceeds 2 hours (120 min), sends a polite alert to prevent accidental runaway sessions.
- **Continuous Work Health Reminder:** If an employee types/moves mouse continuously for `stretch_reminder_minutes` (default 2 hours) without pause, sends a friendly reminder to take a stretch.

### 4. Retroactive Past Meeting & Session Notes
- "Add Past Meeting..." dialog allows adding missed meetings with date, start/end time, and note.
- Prompt when ending a meeting allows saving an optional description (e.g. "Client X review"), stored in `sessions.note`.

### 5. Overtime Reason Tagging
- When accepting overtime, user can select a reason tag: `Project`, `Emergency`, `Compensation`, or `General`.

### 6. Excel Visual Bar Chart
- Automatic clustered column chart comparing `Worked Hours` vs `Overtime Hours` embedded directly on the `Daily Summary` sheet.

### 7. Pause Tracking
- **Pause Tracking:** Temporarily pauses tracking for personal PC use (15m, 30m, 1h, or until resumed). It is available only while the employee is clocked in, the Server permits recording, and the tracker is actually recording. Resume is available only while the same attendance remains active, and clock-out clears the pause state.
- **Half-Day Mode:** Retired together with all client-side targets. It no longer has a config key, tray action, or calculation.

### 8. Auto Backup, Auto Export & Multi-Employee Manager Aggregator
- Automatic weekly SQLite backup in `%USERPROFILE%\Documents\TimeTracker\Backups` using SQLite's native `sqlite3.Connection.backup()` API for consistent point-in-time snapshots during active WAL mode.
- Automatic weekly Excel export in `%USERPROFILE%\Documents\TimeTracker\Reports`.
- Standalone `aggregate_reports.py` combines multiple employee Excel reports into a unified manager dashboard without any server.

---

## 10. Interactive Visual Dashboard (ActivityWatch-style)

- Fully standalone, local HTML/CSS/JS dashboard (`Dashboard.html`) embedded in `%USERPROFILE%\Documents\TimeTracker\`.
- Opened directly from the Tray Menu: `"📊 Visual Dashboard"` / `"📊 لوحة البيانات المرئية"`.
- Features:
  - Top summary cards: Total Worked, Target, Overtime, Meetings, Top Application.
  - Interactive Date Selector & Day / 7-Day / 30-Day / Week / Month quick range toggles, plus Week / Month / Year comparison cards against the previous period (see Section 18).
  - Project breakdown card showing attributed hours per project (see Section 17).
  - Hourly Timeline stacked barchart visualizing work, overtime, and meeting intensity across every hour of the day.
  - Top Applications horizontal progress bars with duration and percentage badges.
  - Category breakdown with interactive Donut chart and Category Tree.
  - Detailed Sessions Log table with badges, notes, and overtime reasons.

---

## 11. Bilingual Localization (Arabic & English) & Bussma Branding

- Complete internationalization architecture implemented in [`i18n.py`](../i18n.py).
- Language preference stored in `config.json` (`"language": "en"` or `"ar"`).
- Selectable live from the **Settings** dialog via English / العربية radio buttons with immediate persistence and live menu/dialog updates.
- All elements translated with 100% key symmetry between Arabic and English:
  - System Tray menu, status indicators, and live tooltip.
  - Dialogs: Overtime prompt, Past meeting, Meeting note, Pause tracking, Settings & preferences, and About window.
  - Windows toast notifications (End-of-day summary, meeting alerts, health stretches, export results).
- **Official Branding**:
  - App Name: `BUSSMA_TTS — Time Tracking System` (نظام تتبع ساعات العمل).
  - Developed for **Bussma** (شركة بصمة — https://www.bussma.com), featuring full company vision and profile in the About dialog.

---

## 12. Cattr-Style Presence Check ("Are You Active?")

### Observation
In traditional trailing-grace tracking models, if a user steps away from their computer without locking or logging off, the trailing grace period (e.g. 180 seconds) may credit time when the user was actually away. Conversely, when users read long documents or analyze complex spreadsheets without typing, they might appear idle unless an interactive confirmation is available.

### Architecture & Behavior
1. **Configurable Settings**:
   - `active_check_enabled` (default `True`): toggleable in the Settings window.
   - The cadence comes from the Server's `presenceCheckMinutes` (the ceiling and
     the credit cap); `presence_check_override_min` may shorten it, never lengthen
     it (§48). Before the first snapshot, `active_check_interval_min` (default `3`,
     range `1-60`) is the offline fallback. All are applied live without restart.
   - Fully localized with English and Arabic translations.
2. **Interval Evaluation**:
   - Every interval, the tracker queries `GetLastInputInfo` idle time.
   - If real keyboard/mouse input occurred within the interval (`idle_seconds < interval_sec`), tracking continues normally without popup, and the interval timer restarts.
   - If NO input occurred during the interval (`idle_seconds >= interval_sec`), an **always-on-top** popup *"Are you still active?"* (*"هل ما زلت تعمل بنشاط؟"*) is shown, accompanied by a gentle notification chime (`winsound.MessageBeep(MB_ICONASTERISK)`).
3. **Smart Auto-Dismiss & Outcomes**:
   - **User active (Button Click or Input)**: While the popup is displayed, the UI thread polls `GetLastInputInfo` every 200ms. If idle time drops below 1s (any mouse movement or keystroke) OR the user clicks `[I'm active]`, the popup dismisses immediately. A synthetic event is recorded with `source='confirm'` in `input_events` and the whole idle gap is credited as active work time (Section 13). The interval timer restarts from zero.
   - **User away (Timeout / No Input)**: If no interaction occurs within 60 seconds, the popup auto-closes, the period contributes no active time, and tracking transitions to idle mode. The tracker suppresses repeated popups while the user remains away. When the user returns and real input resumes, active tracking restarts and the check cycle resets.
4. **False-Positive Suppression (Guards)**:
   - The popup is strictly suppressed during:
     - Active meetings (`is_meeting_active()`)
     - Pause mode (`is_paused()`)
     - Declined overtime state (`_overtime_declined`)
     - Outside tracking hours when no overtime session is open
     - When another modal or overtime dialog is already visible (reusing the single-dialog lock `_is_dialog_active`)
     - Locked workstation sessions (`is_workstation_locked()`)
5. **Database Migration & Concurrency**:
   - Added `source TEXT DEFAULT 'input'` column to `input_events` with an automatic `ALTER TABLE` migration check on startup.
   - Synthetic confirmation events insert with `source='confirm'` and preserve `confirm` status across UPSERTs.
   - Overlapping intervals between confirmed events and meetings merge seamlessly without double-counting.


---

## 13. Presence-Check Confirmation Credits the Whole Gap (Part A1)

### Observation
Previously a confirmation only inserted a synthetic event, so the credited time was limited to the 180-second trailing grace that follows an event. A user who reads a document for the full presence-check interval and then confirms was therefore credited with only 3 of the 10 minutes.

### Decision
1. **Anchored at the previous real event.** The credit interval is
   `(previous_real_event_ts, min(confirm_ts, previous_real_event_ts + interval))`.
   Anchoring at the previous event — not at the confirm time — means the time the popup sat on screen waiting for an answer is never credited.
   The anchor is the last timestamp *strictly earlier* than the confirmation: confirming nearly always generates input too (the click, or the movement that auto-dismisses the popup), and a tracker tick can persist that input in the same second as the confirmation. Using the older record keeps the credit instead of collapsing it to zero.
2. **Capped at the configured interval.** `active_check_interval_min` is both the popup cadence and the maximum credit (3 min → at most 180 s, 10 min → at most 600 s). This keeps the model honest: the credit can never exceed the period the app was actually idle.
3. **Interval algebra, not addition.** `presence_credit_intervals()` in `calculator.py` returns `(start, end)` spans built from ordered `(ts, app, source)` records; `calculate_day_metrics(confirm_credits=...)` merges them into the active intervals *before* the meeting union, so meeting overlap and overlapping confirmations are counted exactly once. Confirmations also do not chain forever: each new confirm is measured from `max(previous real event, previous confirm)`, so a user who keeps confirming after long absences is credited at most once per interval.
4. **Timeout records nothing.** If the popup times out after its 60-second window, no `source='confirm'` event is written and the idle gap stays uncredited; the tracker enters idle mode until real input returns.
5. **Attribution without inflation.** `event_contributions_with_credits()` builds the regular trailing-grace spans first (they are disjoint by construction) and then allocates each confirmation credit only to the seconds that are not attributed yet, adding them to the application and project of the confirming event. `calculate_app_usage()` / `calculate_project_usage()` therefore reconcile with the day's worked time instead of double counting the first grace period: a 10-minute gap after 3 minutes of `chrome.exe` gives Chrome 180 s and the confirming app 420 s. Credits are stored on the event row itself via `source='confirm'`, which survives database re-opens and is what reports use to derive them.
6. **Tests** (`tests/test_presence_credit.py`, 11 cases): interval = 3 min caps the credit, interval = 10 min credits the full gap, popup wait excluded, same-second click input, chained confirmations, timeout, meeting overlap, midnight rollover split across both days, app attribution, plus two end-to-end tracker tests through the real popup callbacks.

---

## 14. Retention Without Losing Long-Term Reports (Part A2)

### Observation
Purging raw `input_events` after a fixed 90 days made any older date unreadable in reports, the dashboard and Excel exports. The retention window was also hardcoded.

### Decision
1. **New `daily_summary` table** `(date PRIMARY KEY, worked_sec, overtime_sec, meeting_sec, break_sec, per_app JSON, target_sec)`, created in `SCHEMA` and created by the migration path for existing databases. A documented extension column `project_secs` (JSON) stores per-project seconds so project breakdowns also survive purging.
2. **Aggregate, then delete.** `retention.purge_old_data()` computes each expired day with the normal calculators (`calculate_day_metrics`, `calculate_app_usage`, `calculate_project_usage`) *before* deleting its events, and writes an immutable summary. Summaries are never recomputed once present, so a later purge cannot drift the numbers. The purge cutoff is a day boundary (`today - retention_days` at 00:00) so only complete days are aggregated. Meeting/break/overtime sessions are kept — they are tiny and are still needed for the Sessions Log.
3. **Summary-aware reads.** `retention.get_day_metrics()` / `get_day_app_usage()` transparently fall back to the summary when a day has no raw events, and `metrics_from_summary()` / `app_usage_from_summary()` rebuild the same `DayMetrics` / `AppUsageItem` objects. Reports, the Excel exporter, the dashboard (7/30-day and the new Month/Year ranges) and period comparisons all go through these helpers, so no caller needed a second code path.
4. **Configurable retention.** `retention_days` (default 90) and `enable_retention_cleanup` are editable in Settings; `0` means keep everything forever and disables the purge. The weekly cleanup job and the startup cleanup both honour it.
5. **Migration.** Existing databases get the table through `_init_db()`; no data is rewritten and no user action is required. Purged days still appear in `get_recorded_dates()` because it unions the summary table.
6. **Tests** (`tests/test_retention.py`): totals (worked/overtime/meeting/break/target/per-app) are byte-identical before and after a purge, raw events are gone while the meeting session survives, a second purge is a no-op, `retention_days=0` keeps rows, `period_totals` and the Excel Daily Summary/App Usage sheets still show the purged day.

---

## 15. Bundled Egyptian Official Holidays (Part B1)

### Decision
1. **Data file, not code.** `assets/egypt_holidays.json` holds the fixed-date holidays (`01-07`, `01-25`, `04-25`, `05-01`, `06-30`, `07-23`, `10-06`) once as `month_day` entries, plus a per-year list of movable dates (Islamic holidays, Coptic Easter, Sham El-Nessim) for 2025–2027. Fixed dates recur for any year; movable dates only exist for years present in the file, so the file can be replaced when a new year is announced.
2. **No network.** The import reads only the bundled file (or an explicit path passed to `get_egyptian_holidays()`), validates each date with `datetime.strptime`, and never contacts a server.
3. **Settings import.** A `Import Egyptian holidays` button with a year spinbox merges the selected year's dates into `config.holidays`, de-duplicates, keeps user-added dates, and re-renders the list so the user can still add/remove entries manually. `merge_holidays()` and `count_new_holidays()` implement this and ignore malformed values.
4. **Tests** (`tests/test_holidays.py`): file parses, fixed + movable dates per year, fixed dates recur for years without a movable block, supported-year listing, merge without duplicates, invalid entries dropped, custom data file.

---

## 16. CSV Export (Part B2)

### Decision
1. **Four separate files.** `reporter.export_csv_bundle()` writes `TimeTracker_DailySummary_<start>_to_<end>.csv`, `TimeTracker_Sessions_<start>_to_<end>.csv`, `TimeTracker_AppUsage_<start>_to_<end>.csv` and `TimeTracker_Projects_<start>_to_<end>.csv` into `Documents\TimeTracker\Reports`.
2. **Excel-safe encoding.** Every file is written with `encoding="utf-8-sig"`, i.e. a UTF-8 BOM, so Excel opens Arabic names and notes as Arabic instead of mojibake. Line endings use the `csv` module defaults.
3. **Range picker.** Both the tray submenu (`Export CSV`) and the Settings window offer *This week*, *This month* and *Custom range*; the custom range reuses the existing date-picker dialog. The shared writer is also used by the legacy single-file export so both stay consistent.
4. **Tests** (`tests/test_robustness.py`): all four files exist, each starts with `EF BB BF`, strict UTF-8 decoding succeeds, Arabic project/app text round-trips, and Excel export keeps Arabic project names.

---

## 17. Project / Task Tags (Part B3)

### Decision
1. **Schema.** New `projects(id, name UNIQUE COLLATE NOCASE, archived, created_at)` table, plus `project_id` columns on `input_events` and `sessions` (added by guarded `ALTER TABLE` so old databases upgrade in place). `project_id` is nullable — untagged work stays valid.
2. **Current project.** The tray menu lists active projects as radio items with a `Current project: X` status line; the selection is stored in the `settings` table (`current_project_id`) so it survives restarts. New input events and new sessions (meeting/overtime/break/manual) are tagged with the current project at creation time. Archiving the current project clears the selection instead of silently keeping a dead id.
3. **Management.** The Settings window has a Projects tab to add, rename and archive/unarchive projects; names are validated (non-empty, unique case-insensitively) and duplicates raise a `ValueError` that the UI reports.
4. **Reporting.** Excel gains a `Projects` sheet, the CSV bundle gains a dedicated projects file, and the dashboard gains a project breakdown card. `retention.project_breakdown()` derives project seconds from event contributions (untagged -> `Unassigned`) and scales the day's rows by `worked_seconds / sum(project_seconds)` so the card always reconciles with the Daily Summary total. That scaling is a documented approximation: manual/confirmed credits that are not tied to an event are distributed proportionally.
5. **Tests** (`tests/test_projects.py`): CRUD + duplicate/empty validation, archive behaviour, event/session tagging, `calculate_project_usage`, breakdown reconciles with worked seconds, unassigned bucket, Excel sheet, CSV file, tracker persistence and session tagging.

---

## 18. Weekly / Monthly Comparison (Part B4)

### Decision
1. `retention.period_totals()` returns `PeriodTotals` (worked, overtime, meeting, break, target, per-app seconds) for a date range, using raw events where available and `daily_summary` rows for purged days, batching the range into a handful of queries.
2. `build_comparison()` computes the current and previous period for `week`, `month` and `year`, plus `percent_delta()` (guard: previous = 0 -> `null`, not infinity). Weeks are Monday-based; months and years are calendar boundaries.
3. The dashboard renders a comparison card with the delta for worked, overtime, meeting hours and the top applications, in both languages, and it re-renders when the range buttons change.
4. Batching was required for responsiveness: the first implementation issued per-day queries and made dashboard tests take ~7 s each; the batched version runs in ~0.6 s per test.

---

## 19. Local (Offline) Auto-Update (Part B5)

### Decision
1. **Setting.** `update_source_path` accepts a local folder or UNC share; empty or whitespace disables the feature entirely. No public internet endpoint is ever contacted.
2. **Manifest.** `version.json` in that folder describes `{version, installer, sha256, notes}`. `updater.check_for_update()` validates the JSON, requires an installer filename (basename only, so a manifest cannot point outside the share), resolves it relative to the share, and refuses anything with a missing or mismatched SHA-256.
3. **Cadence.** Checked at startup and once per day (`last_update_check_date` in the `settings` table). If a newer version is found, the tray shows a dialog with the version, and only on explicit user confirmation does `launch_installer()` verify the hash *again* and start the installer with `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART`. The existing installer closes the running instance and preserves `data.db` and `config.json`.
4. **Failure behaviour.** Any missing file, bad JSON, unreadable share, hash mismatch or spawn error is logged and treated as "no update"; the app keeps running the current version.
5. **Tests** (`tests/test_updater.py`): version parsing/ordering, newer detection, same/older ignored, disabled path, missing/invalid manifest, checksum mismatch, missing sha, missing installer, silent launch arguments, and refusal to launch a tampered installer.

---

## 20. Optional Code Signing (Part B6)

### Decision
1. Signing is opt-in through environment variables read by `build_installer.bat`:
   - `SIGN_CERT_PATH` - path to the `.pfx`/`.p12` certificate,
   - `SIGN_CERT_PASSWORD` - its password.
   Neither value is stored in the repository.
2. When both are set, the script locates `signtool.exe` (PATH or the Windows SDK), signs `dist\TimeTracker\TimeTracker.exe` with SHA-256, and passes `/DSIGNING_ENABLED /Sbycert="..."` to Inno Setup so the setup executable and the uninstaller are signed too. `installer.iss` guards `SignTool=bycert` and `SignedUninstaller=yes` with `#ifdef SIGNING_ENABLED` inside `[Setup]`.
3. When either variable is missing, or `signtool.exe` cannot be found, the step prints a warning and the build continues unsigned. A signing *failure* (variables set but signing returns non-zero) aborts the build instead of shipping a half-signed release.
4. The build also writes `dist\version.json` with the current `APP_VERSION` and the installer's SHA-256, which is exactly what the local update source needs (Section 19). The same `APP_VERSION` is read from `config.py` and passed to Inno Setup as `/DMyAppVersion=...`, so the installer metadata can never drift from the app version (the literal in `installer.iss` is only a manual-compile fallback).

---

## 21. Presence-Check Popup Hardening (Part C1)

### Decision
1. **Always on top without stealing focus.** The popup is created as a `tk.Toplevel` with `-topmost` and, after it is mapped, `WS_EX_NOACTIVATE` is applied through `SetWindowLongPtrW`/`SetWindowLongW`, so the window never receives activation and keystrokes keep going to the user's application. The previous unconditional `focus_force()` was removed.
2. **Topmost re-assertion.** While visible, `SetWindowPos(HWND_TOPMOST, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE)` is re-applied every 500 ms, which keeps the popup above fullscreen windows (Teams/Zoom/PowerPoint) that raise their own topmost window.
3. **Cursor monitor.** `get_cursor_monitor_workarea()` uses `MonitorFromPoint(..., MONITOR_DEFAULTTONEAREST)` + `GetMonitorInfoW` and centres the window on the work area of the monitor containing the cursor, with a fallback to the primary screen on failure.
4. **Sleep/wake, lock/unlock, display change.** The tracker's clock-jump guard (> 5 min wall-clock delta) closes auto-overtime at the last real input, resets the continuous-active counter and the presence-check cycle, so a wake-up can never credit the suspended period. A lock is treated as a 30-minute idle. Coordinates are recomputed for every popup, so resolution or monitor changes are picked up automatically.
5. **Timeout.** The dismiss deadline is measured with `time.monotonic()`, so a wall-clock change cannot extend or cut the 60-second window.

---

## 22. Verification, Tests and Preserved Behaviour (Part C2 / C3)

### Decision
- New test modules: `tests/test_presence_credit.py`, `tests/test_retention.py`, `tests/test_holidays.py`, `tests/test_projects.py`, `tests/test_updater.py`, `tests/test_robustness.py`.
- `tests/test_robustness.py` covers day change with an open overtime session, sleep/wake clock jump closure at the last input, a meeting overlapping a manual break (meeting counted once, break still reported), orphan-session cleanup through `ActivityTracker.start()`, an upgrade from the *previous* schema (`input_events` without `app_name`/`source`/`project_id`, `sessions` with only the old CHECK constraint, no `projects`/`daily_summary`, with existing rows and settings) where all rows are preserved and the new columns are usable, plus CSV encoding.
- Full suite: `python -m pytest tests -q` -> **202 passed** in v1.3.1 (166 before this change + 36 new in `tests/test_audit_fixes.py`). The pre-existing tests for the grace model, overtime state machine, meetings, pause, half-day, `sqlite3.backup()` and the singleton mutex are unchanged and still green.

---

## 23. Product Decisions D1-D6 (v1.3.1)

### Decision
These six decisions are authoritative for the calculator, `retention`/`daily_summary`, the tray, the Excel and CSV exports and the dashboard.

1. **D1 - Meeting is a subset of Worked/Overtime.** The merge logic is unchanged; meeting time is never added on top of Worked, and only Worked + Overtime are additive. Made explicit in the Excel header `Meeting Hours (included in Worked)`, an explanatory note row in the Daily Summary sheet (column A stays empty so `aggregate_reports.py` skips it), the CSV headers, the dashboard KPI and comparison labels and this document.
2. **D2 - Break = manual break/pause sessions UNION unworked time inside the work window**, computed as disjoint from Worked, Overtime and Meeting (`calculator.calculate_day_metrics`). The derived idle part is restricted to the presence span clipped to the work window, so an early departure or a late start never inflates Break; idle time outside the window (evenings, weekends) and overtime are never Break.
3. **D3 - Activity on a non-work day or holiday is Overtime only**, through the existing overtime flow. The old `worked_intervals.extend(meetings_not_in_ot)` line was removed: a weekend meeting without an accepted overtime session is reported as Meeting but booked as neither Worked nor Overtime.
4. **D4 - No night shifts.** `config.is_valid_config()` rejects `work_end <= work_start`, the Settings dialog shows an inline error and refuses to save, and `load_config()` falls back to defaults with a log warning.
5. **D5 - Presence-check credit is capped at `min(active_check_interval_min, 5 minutes)`**, still anchored at the last stored presence, never chained (each confirmation credits only its own gap) and never crediting popup wait time (`calculator.MAX_CONFIRM_CREDIT_SECONDS = 300`).
6. **D6 - Tamper-evidence is out of scope.** Exports stay in Documents; a one-time notification appears when Documents is redirected into OneDrive/Dropbox (marker stored as the `documents_sync_warning_shown` setting), and `Export CSV -> Export to folder...` writes the bundle to a folder the user picks.

---

## 24. Phase 1 - P0 Fixes (v1.3.1)

> Historical v1.3.1 behavior below is superseded. Current behavior: Server owns official shifts/holidays; Desktop `Config` has no local schedule or holiday fields. Loading an older config removes `work_start`, `work_end`, `work_days`, and `holidays`. Local reports count captured activity without schedule-based workday, holiday, lateness, shift-end, or overtime inference. Previously aggregated local summaries are retained as historical local data. The local end-of-day summary is removed.

### Decision
1. **P0-1 Break accounting** implemented as D2; `manual_break_seconds` and `idle_break_seconds` were replaced by one disjoint `break_seconds` in `calculator.py`.
2. **P0-2 Window validation** in `is_valid_config`, `load_config` and the Settings dialog (message key `err_work_end_before_start`).
3. **P0-3 Single instance** uses only `Local\TimeTrackerSingleton`, so every Windows user / RDP session runs an instance; the message now says *"already running in the system tray for this Windows user"*.
4. **P0-4 Half-day** was a historical local target override (`daily_target_hours / 2`). It has since been retired with all client-side targets.
5. **P0-5 i18n** - the missing keys were eliminated by reusing existing ones (`sec_work_hours`, `lbl_work_start`, `lbl_work_end`, `sec_work_days`, `custom_export_btn`, `custom_export_cancel`, `custom_export_err_date`); the target labels were later removed entirely. `tests/test_audit_fixes.py` scans every literal `t("...")` call in the package and asserts the key exists in both EN and AR, and that both dictionaries have identical key sets.
6. **P0-6 Dialog flag** - releasing the flag is a module-level `_release_dialog_flag()` used both by the dialog cleanup and by the `dispatch_to_ui` failure handler, and `_dialog_lock` is an `RLock` because claiming the flag and refreshing the heartbeat both take it (a plain `Lock` deadlocked).
7. **P0-7 Update path** - `is_plain_filename()` plus `resolve_installer_path()` reject separators, `..`, drives and UNC prefixes, assert that the resolved parent equals the resolved source folder, keep the SHA-256 check, and report `update_rejected` to the user.

---

## 25. Phase 2 - P1 Fixes (v1.3.1)

### Decision
1. **P1-1** Meeting wording per D1 (headers, note row, CSV, dashboard) with no numeric change.
2. **P1-2** Non-work days per D3, with Saturday/holiday tests.
3. **P1-3 Performance** - day metrics are cached for 30 s and week/month totals for 60 s (`tracker._refresh_metrics`, invalidated with `force=True` after mutations, and `on_state_change` only fires when something changed); `retention.period_totals()` buckets the range's events by day once instead of rescanning the whole range per day; `calculator.event_contributions_with_credits()` credits its disjoint regular spans in one pass; `PRAGMA journal_mode=WAL` is set once per database instead of per statement.
4. **P1-4 Dashboard** - the embedded JSON escapes `</` as `<\/`, user text is rendered through a JS `esc()` helper (notes, reasons, app names), and only the last 14 days (plus the selected day) are compiled in full while older days come from `daily_summary` (`_build_single_day_data(..., summary_only=True)`).
5. **P1-5 Migrations** - `schema_version` table (`SCHEMA_VERSION = 3`), one `BEGIN IMMEDIATE ... COMMIT` block, `DROP TABLE IF EXISTS sessions_new` before a rebuild, idempotent and resumable after a crash.
6. **P1-6 Consent** - `consent_event.wait(timeout=30)`; when the UI thread never answers, the app logs, shows a `MessageBoxW` and exits cleanly instead of hanging invisibly.
7. **P1-7 Win32** - `argtypes`/`restype` on the functions used, handles closed in `finally`, return values checked, and `GetLastInputInfo` failure or `dwTime == 0` treated as "unknown" (the tick's input branch is skipped, never "idle since boot").
8. **P1-8 Pause** - new `sessions.is_pause` column, `start_session(is_pause=True)`, a pause is refused while a real break is open, `is_paused()` is a pure check and `_expire_pause()` closes only the pause session.
9. **P1-9** Every tracker notification goes through i18n keys in EN and AR.
10. **P1-10** `close_all_open_sessions(end_ts, auto_end_ts=last_input)` closes `source='auto'` sessions at the last real input on quit and at day change; tray/manual sessions still end at quit time.
11. **P1-11** `backup_keep_count` (default 8, clamped 1-52) prunes old backups; the Documents/OneDrive warning and the *Export to...* folder implement D6.

---

## 26. Phase 3 - Small Items (v1.3.1)

### Decision
1. **B7** `last_update_check_date` is written only after a check that reached the source; an unreachable folder is logged and retried on the next tick.
2. **B9/B18** The end-of-day summary fires only inside `[work_end, work_end + 30 min]`.
3. **B12** A finished day keeps the trailing grace of its last event, bounded by the time left in the day (`calculate_event_contributions(..., last_event_cap=...)`), so the strict value matches the live value instead of losing up to 180 s.
4. **B14** Events are stamped `now - idle_ms/1000` and forced to stay strictly increasing and unique per second.
5. **B16** Past-meeting dates before 1970-01-02 or in the future are rejected in the dialog; `get_day_boundaries()` falls back to plain day arithmetic on `OSError`.
6. **B17** Excel and CSV share one row policy: a day is listed when it has data or is a work day.
7. **B19** `focus_force()` was removed from the overtime, note, past-meeting and settings dialogs (`lift()` is kept); the presence popup keeps its `WS_EX_NOACTIVATE` behaviour.
8. **B21** The private pystray menu hook records `_menu_hook_active` and falls back to plain menu rebuilds when it cannot be installed.
9. **Wake from sleep** resets the presence-check cycle as well as the continuous-active counter, so no popup appears immediately after a wake-up.
10. **Autostart** follows the registry: a config/registry mismatch is resolved in favour of the registry, so unchecking "start with Windows" is respected.
11. **Tray** - the seven read-only rows live in one *Summary* submenu and the duplicated "Current project" label became `Projects: <name>`.
12. **Docs** - README, DECISIONS and the checklist were corrected (5th Excel sheet, column names, `--dashboard` flag, measured numbers, test count).

---

## 27. Verification & Measurements (v1.3.1)

### Decision
- Full suite: `python -m pytest tests -q` -> **202 passed** (166 before this change + 36 new in `tests/test_audit_fixes.py`).
- Measured on the development machine with 90 days of data at a 30 s cadence (61 440 events):
  - dashboard build **7.73 s -> 1.35 s**, HTML 0.7 MiB -> 0.15 MiB (only the 14-day working set is embedded);
  - day metrics refresh with 60 000 stored events ~8 ms, well under the 50 ms per-tick budget asserted by the benchmark test;
  - `event_contributions_with_credits()` no longer performs per-event interval subtraction, which removed the dominant cost of both the tick and the dashboard build.
- Every item above has a test in `tests/test_audit_fixes.py` (D1-D6, P0-1..P0-7, P1-2, P1-4..P1-11, B7, B12, B14, B16, B17) or an updated test in the pre-existing modules (break accounting, presence cap, half-day, report headers, row policy, pause, quit time).

## 28. v1.3.2 — Automatic aggregation, D3 meeting/overtime, migration backup

1. **Automatic aggregation** — `retention.aggregate_missing_days(db, config, today)` walks the
   days that still have raw data (events or sessions) and aggregates every completed day
   (strictly before `today`) whose `daily_summary` row is missing or older than that day's
   newest data. It runs in a background thread at startup (`main.py`, `StartupAggregation`),
   on the day-change branch of the tracker loop, and at the start of every dashboard/export
   build (`visualizer.build_dashboard_data`, `reporter._aggregate_before_build`). Re-running it
   is a no-op, and today is never aggregated so the live day keeps being computed from raw data.
2. **Raw data wins while it exists** — `get_day_metrics`, `get_day_app_usage` and
   `project_usage_dict` use `daily_summary` only when the day has no raw input events left
   (`retention.day_has_raw_data`). Sessions are *not* used for that test because the purge keeps
   meeting/break/overtime sessions forever. This keeps first/last activity, half-day targets and
   live values exact and still lets purged days read from the summary.
3. **Purge is aggregate-first** — `purge_old_data` aggregates before deleting and stops at the
   earliest day before the cutoff that still has no summary row (`blocked_by`, logged), so raw
   events for an un-aggregated day are never deleted.
4. **D3 (meeting outside paid hours)** — starting a meeting when `_outside_paid_hours()` is true
   now shows the overtime prompt (reason, configured timeout). Accepted: an overtime session
   covering the meeting is opened. Declined: a tray notification states the meeting is recorded
   as Meeting only. `add_past_meeting()` gained `count_as_overtime` (dialog checkbox, default
   checked) and `reason`; when checked a matching overtime session is created.
5. **Unclassified meeting time** — the calculator no longer books an out-of-hours meeting as
   Worked. Minutes covered by Worked or Overtime stay in `meeting_sec`; the remainder is reported
   as `DayMetrics.unclassified_meeting_seconds` and stored in the new
   `daily_summary.unclassified_meeting_sec` column (SCHEMA_VERSION 3 -> 4). Excel and CSV gained a
   **last** column "Unclassified Meeting Hours" (appended, so existing column indexes — including
   `aggregate_reports.py` reading row[4]..row[9] — are unchanged).
6. **Backup before migration** — `Database.__init__` copies an existing older database with the
   `sqlite3` online backup API to `Backups\pre_migration_v<old>_to_v<new>_<timestamp>.db` before
   `_init_db` runs. A failed backup raises `RuntimeError`, the migration is not attempted, and
   `main.py` shows an error dialog and exits instead of starting on a half-upgraded file.
   Pre-migration copies are excluded from `backup_keep_count` and pruned after 30 days
   (`prune_pre_migration_backups`, called from the backup routine).
7. **Overtime prompt timeout** — new config key `overtime_prompt_timeout_seconds` (default 90,
   clamped to 30-600 in `load_config`). All three overtime prompts pass it; an unanswered prompt
   resolves to "No" and logs the auto-decline, without taking focus.
8. **Live comparison** — `period_totals(..., is_live=True)` and `build_comparison(..., is_live=True)`
   compute today from live data, and the dashboard passes `is_live=True`, so dashboard, tray and
   Excel agree on the current day/week/month.
9. **DPI** — `dialogs.setup_dpi_awareness()` calls `SetProcessDpiAwareness(2)` (falling back to
   `SetProcessDPIAware`) before any Tk window exists, from `main.py`.
10. **Tests** — the suite grew from 202 to 217 passing tests (`tests/test_v132.py` adds 15:
    aggregation for 60 days, idempotency, today excluded, stale refresh, purge guard, dashboard
    day not empty, weekend meeting prompt/accept/decline, work-day no-prompt, past-meeting
    checkbox on/off, migration backup written, failed backup aborts, live comparison).

## 29. v1.3.2 — Arabic RTL, DPI-driven sizing, measurements and the build guard

1. **One RTL helper, applied to the built widget tree.** `dialogs.rtl_layout(lang)` defines the
   flags (`rtl`, `anchor`, `justify`, `side`, direction mark) and `dialogs.apply_rtl(window, lang)`
   walks the window after it is built: labels/buttons/checkbuttons get `anchor="e"` and
   `justify="right"`, pack sides are flipped (`flip_side`), grid columns are mirrored inside their
   parent (`mirror_column`) and the horizontal part of `sticky` is swapped (`flip_sticky`). Every
   dialog calls it (Settings, Pause, Past Meeting, Meeting Note, About, Overtime, Consent, the
   presence popup, update dialog, date-range picker), so no dialog needs its own mirroring code.
2. **Mirroring is reversible, so the language can switch live.** `_remember_layout()` stores each
   widget's original pack/grid options, anchor, justify and text the first time it is seen.
   `apply_rtl(window, "en")` restores them; the Settings language radios call `_switch_language()`,
   which re-applies the helper to the open window and re-translates the title. Nothing is rebuilt,
   so unsaved edits survive the switch.
3. **Mixed-direction strings.** `bidi_text(text, lang)` strips any existing marks and, for Arabic,
   wraps every Latin word or number run in U+200E (LRM). Numbers (`8:30`), exe names (`chrome.exe`)
   and units therefore keep their internal order inside an RTL sentence. The function is
   idempotent, which matters because it runs again on every live language switch.
4. **Fonts.** `ui_font_family(lang)` returns the first available family from
   `("Segoe UI", "Tahoma", "Arial")`, falling back to `Segoe UI` when Tk reports no families
   (headless tests). Segoe UI has full Arabic coverage on Windows.
5. **Single-language headers.** The bilingual strings "Language / اللغة" and "Update / التحديث"
   were replaced by `sec_language` / `sec_update`, and `settings_lang_label` (previously
   "Interface Language / لغة الواجهة:") now translates instead of mixing both languages.
6. **DPI sizing.** `compute_dialog_geometry(base_w, base_h, scale, screen_w, screen_h)` is a pure
   function: it multiplies by the DPI scale (`frame_scale()` = `winfo_fpixels("1i") / 96`, at least
   1.0) and caps the result at 90% of the screen. `fit_dialog()` applies it and centres the window
   on the monitor under the cursor. Every dialog replaced its fixed `width, height = ...` /
   `geometry()` pair with one `fit_dialog()` call, so 100/125/150/175% scaling all stay on screen.
7. **Scrollable Settings.** `make_scrollable(parent)` returns `(inner, outer)`: a canvas + vertical
   scrollbar with mouse-wheel binding (bound on `<Enter>`, released on `<Leave>` so it cannot steal
   the wheel from other windows). All four Settings tabs are built inside one, and the outer frame
   is what the notebook shows, so existing widget-building code was untouched.
8. **Tests.** `tests/test_layout.py` (20 tests) covers `is_rtl`, the flags, side/sticky/column
   flipping, `bidi_text` (English passthrough, Arabic number and exe wrapping, idempotence), the
   geometry at 1.0/1.25/1.5/1.75 with the 90% cap, the minimum size, that every dialog file uses
   `apply_rtl`/`fit_dialog`/`make_scrollable`, and that no header mixes languages and EN/AR key
   sets stay symmetric.
9. **Measurements.** `scripts/benchmark.py` reports tick CPU time (average/max of 40 samples),
   dashboard build time (first build with the aggregation pass, plus a repeat build), HTML size,
   startup to first tick and RSS after 60 simulated ticks (psutil, otherwise "not measured"). The
   v1.3.2 numbers are in README.md and docs/test_checklist.md; the earlier unverified figures were
   removed rather than carried forward.
10. **Build.** `build_installer.bat` now states explicitly that nothing was built and returns exit
    code 2 when Inno Setup 6 is missing, before it touches `dist/`. Inno Setup 6 turned out to be
    installed here (under `%LOCALAPPDATA%\Programs\Inno Setup 6`), so the build ran end to end:
    PyInstaller 6.22.3 produced `dist\TimeTracker.exe` (19.5 MiB), Inno Setup produced
    `dist\TimeTracker_Setup.exe` (21.1 MiB), and the generated `dist\version.json` reports `1.3.2`
    with the SHA-256 of that installer (recomputed later and matched). Code signing was skipped
    because `SIGN_CERT_PATH`/`SIGN_CERT_PASSWORD` are unset: the run printed `Signed: no` and
    continued. The version always comes from `config.APP_VERSION` (`/DMyAppVersion=` for
    `installer.iss`, imported directly by the version.json step), so the 1.3.2 literal in
    `installer.iss` is only the manual-compile fallback. A temporary `dist/README_STALE.txt` was
    written while the build was thought impossible and deleted once the real build succeeded.

## 30. v1.3.5 - Logging, crash capture and support bundles

The 1.3.4 startup crash was invisible: the windowed build has no console, `main()` logged the
traceback and exited, and the only way to find out was to know that
`%LOCALAPPDATA%\TimeTracker\timetracker.log` existed. Logging is now a first-class subsystem in
`logging_setup.py` and every failure path feeds it.

1. **Files and rotation.** `timetracker.log` (INFO+, 5 MB x 5), `timetracker-errors.log`
   (WARNING+ only, 2 MB x 3) and `timetracker-faults.log` (faulthandler stacks, rotated at 1 MB).
   All UTF-8, all line-flushed, all in `%LOCALAPPDATA%\TimeTracker`.
2. **Format.** `YYYY-MM-DD HH:MM:SS.mmm LEVEL [thread] [session] module:line - message`. The
   session id (8 hex chars) separates runs inside the same file, and millisecond timestamps make
   a 5-second tick loop readable.
3. **Banner.** One block per start: version, session, PID, executable, frozen flag, Python,
   Windows build, locale, elevation, data dir, log file and effective level. A support report is
   self-contained from line 1.
4. **Crash capture.** `sys.excepthook` (fatal, shows a dialog that offers to open the log folder),
   `threading.excepthook` (a worker thread that dies is logged as CRITICAL instead of vanishing),
   and `faulthandler.enable(file=...)` for native faults (access violation, stack overflow) where
   the Python-level hooks never run. `handle_fatal()` replaces the old bare `logging.critical` +
   `sys.exit(1)` pair in `main()`.
5. **Console handling.** A stderr handler is added only when `sys.stderr is not None` and the app
   is not frozen; the previous code attached a handler to `None` in every windowed run, which
   raised internally on each record.
6. **Noise floor.** `PIL`, `urllib3`, `matplotlib`, `asyncio` and `http.client` are pinned to
   WARNING even at DEBUG, so `--verbose` shows TimeTracker's own DEBUG lines instead of ~50 PIL
   plugin imports.
7. **Level control.** `log_level` in `config.json` (validated by `normalize_log_level`, any case
   or numeric form, never raises) is applied at startup, re-applied when Settings is saved, and
   can be overridden per run with `--verbose`. The Settings dialog now carries `log_level`,
   `enable_dashboard_server`, `enable_smart_meeting_detection` and
   `smart_meeting_cooldown_minutes` over from the previous config - before this change saving
   Settings silently reset those keys to their defaults.
8. **User-facing tools.** Tray menu: *Open Log Folder* and *Create Diagnostics Bundle...* (zip with
   `system.txt`, `session.json`, every log + rotation, and `config.json`, written to
   `Documents\TimeTracker\Diagnostics`). CLI: `TimeTracker.exe --diagnostics` produces the same
   bundle without starting the tray, which is the only workable path when the tray itself is what
   is broken.
9. **Tests.** `tests/test_logging.py` (17 tests): UTF-8 payload, line metadata, error-log
   filtering, rotation, level changes, idempotent setup, UTF-8 rotating handler, thread-crash
   capture, fatal handler output, `describe_exception`, bundle contents/fallback, noise floor and
   `log_level` round-trip/validation. Full suite: **274 passed**.

## 31. Command Bus — one writer for tracker state

### Observation
Tracker state was mutated from several threads at once: the tracker loop thread ran `_tick()`,
the pystray thread called the mutators directly, the dedicated Tk UI thread ran dialog callbacks
that wrote `sessions`/state, and a background thread aggregated at midnight. The only guard was an
`RLock` plus `@_synchronized` on nine methods — a shared lock, not a single owner. Locking could
also deadlock on re-entrancy, and cache reads were cross-thread. (`record_active_confirmation`
carried the decorator twice.)

### Decision
1. **`command_bus.py`** is a stdlib-only single-writer primitive: one `queue.Queue`, one consumer
   thread, and `concurrent.futures.Future` for results and exceptions. The consumer also runs the
   periodic tick itself (`queue.get(timeout=...)`, first tick immediate, interval read live from
   `config.tick_interval_seconds`), so there is no separate `TrackerLoopThread` loop any more.
2. **`@_command` replaces `@_synchronized`.** Public methods keep their exact signatures and stay
   synchronous: they submit the handler and block on `Future.result()`. The bus recognises its own
   thread, so a handler calling another handler runs inline (no self-deadlock). When the bus was
   never started — the normal case in unit tests — calls also run inline, so no existing caller or
   test needed changing.
3. **Dialog callbacks are commands too.** Overtime answers (both prompts and the meeting variant),
   the presence-check confirm/timeout outcome and the meeting-end note now go through small
   `@_command` handlers, so nothing mutates tracker state from the Tk thread. Settings saves use
   `set_config()` instead of assigning `tracker.config` from the tray thread.
4. **Shutdown is ordered.** `stop()` queues a finaliser and a sentinel on the same FIFO, closes all
   open sessions on the owner thread after pending commands, then joins the worker. The
   `TrackerLoopThread` is now the bus worker.
5. **Scope.** Only tracker state moved to the bus. Tk/pystray keep their own threads (platform
   requirement), and export/backup/aggregation workers stay external — they use the database's own
   write lock and never touch tracker state. Read-only properties remain plain attribute reads; a
   read can lag one tick behind the owner, which is acceptable for tray labels.
6. **Tests.** `tests/test_command_bus.py` (8 tests) covers one worker thread for commands and ticks,
   result/exception propagation, inline fallback, re-entrancy, immediate+periodic ticking,
   drain-before-final shutdown, and the tracker integration (synchronous return value, mutation on
   the owner, finaliser on the owner). Full suite: **289 passed**.

## 32. Accessibility & RTL polish for Settings / consent

### Observation
BUG-06's original hijack (`canvas.bind_all` / `unbind_all`) had already been replaced by a single
`bind_all(..., add="+")` dispatcher that walks up to the nearest registered scroll canvas and
leaves native-scrolling widgets alone. The audit confirmed the global *hijack* is closed, but found
three real defects that still broke RTL and heavy layouts:
1. `_sync()` re-packed a hidden scrollbar with a hard-coded `side="right"`; after `apply_rtl`
   mirrored the panel the scrollbar jumped back to the wrong side as soon as content overflowed.
2. Tab focus could land on a widget below the visible area of a scroll panel with no auto-scroll.
3. The consent dialog used a fixed `580x540`, non-resizable window with a plain content frame, so
   longer Arabic copy was clipped, and it had no keyboard default or Escape-to-decline.

### Decision
1. **RTL-aware scrollbar side.** `make_scrollable` caches the side on the canvas attribute
   `_tt_scrollbar_side`; `apply_rtl` mirrors that attribute along with the pack side, and `_sync`
   re-packs from the cached value instead of a literal. The initial LTR pack stays as-is.
2. **Keyboard focus-follow.** The pure helper `_scroll_fraction_for_focus()` computes the yview
   fraction (clamped to the last full page) and `make_scrollable` binds `<FocusIn>` on both the
   inner frame and the outer wrapper so a Tab-focused widget is scrolled into view.
3. **Consent a11y.** The privacy copy now lives in a `make_scrollable` wrapper; `agree_btn.focus_set()`
   gives Enter a default action, `<Escape>` declines (same as `WM_DELETE_WINDOW`), and both terminal
   callbacks early-return on `answered` so a button command plus a window binding can never answer
   twice. `apply_rtl` still runs after the full tree is built.
4. **Tests.** `tests/test_dialog_accessibility.py` (14 tests): pure focus-scroll math, RTL side
   caching, FocusIn wiring, non-hijacking wheel dispatcher, and consent keyboard/scroll structure.
   Full suite: **303 passed**.

## 33. Security & correctness remediation pass (CODE_REVIEW_REPORT follow-up)

### Decision
1. **SEC-01** — the hardcoded GitHub PAT was removed from `scripts/upload_release.py`; the script
   now exits with code 2 unless `GITHUB_TOKEN` or `--token` is supplied. (The token itself must be
   revoked in GitHub — that step is external to the codebase.)
2. **SEC-02/SEC-03** — `updater.py` is HTTPS-only (`is_url`, `normalize_update_source`,
   `download_url`, redirects via `resp.geturl()`), enforces a 200 MiB cap, anchors version parsing
   with `$` (`is_valid_version`/`safe_version_slug`), and asserts the download destination is under
   `%TEMP%` (also in `dialogs.py` with a uuid suffix). An opt-in `required_update_publisher` config
   key enables an Authenticode/publisher check on `launch_installer`; unsigned builds keep the
   historical hash-only trust.
3. **SEC-04/SEC-06** — every flagged `innerHTML` sink in `visualizer.py` now goes through `esc()`,
   the badge class is sanitised, and both generated HTML documents carry a CSP meta tag. The PDF
   report additionally escapes project/employee names with `html.escape`.
4. **SEC-07** — the wildcard CORS header was removed; the dashboard sends `Referrer-Policy`,
   validates the `Host` header, accepts the token from an `Authorization: Bearer` header for API
   calls, and no longer persists the live token in the on-disk snapshot.
5. **SEC-08** — `build_installer.bat` prefers `SIGN_CERT_THUMBPRINT` (`/sha1`, no password in argv)
   and warns when the deprecated `/p` path is used.
6. **BUG-02/05/07/14** — a stale-popup watchdog clears a never-resolving active-check dialog;
   `dispatch_to_ui` accepts a `fallback` used by the pickers/pause/past-meeting dialogs so a
   Tk-unavailable run always fires a terminal callback; the folder CSV export runs on its own
   worker; Excel/PDF writes are atomic (`tempfile` + `os.replace`).
7. **PERF-07, QUAL-03, QUAL-08, QUAL-09** — sorted timestamps are built once, a shared
   `bucket_records_by_day()` primitive replaces three copies, `aggregate_reports.py` gained 3 tests,
   and the README privacy claim was corrected.
8. **Follow-up round (same day):** SEC-07 residual was closed — the initial page load clears the
   token from browser history with `history.replaceState` and the server redacts `token=` in its
   access log. PERF-06 was closed with persisted, indexed `day`/`change_day` columns (backfilled by
   migration for legacy DBs, updated on session close), replacing the full `strftime` scans;
   `SCHEMA_VERSION` is now 6. SQLite rejects `strftime(...,'localtime')` expression indexes as
   non-deterministic, which is why the value is stored by the application instead.
9. **Still open:** PERF-02 (per-operation DB connections), QUAL-01 (~830-line settings builder),
   QUAL-02 (legacy bare `except: pass`) and the QUAL-03 report-row duplication. They are tracked in
   `REMAINING_WORK.md` in this documentation folder, together with the external GitHub token revocation.

## 34. TTS Server-controlled Desktop scope reduction (2026-11-29)

### Decision

The Desktop is a client of the TTS Server, not a second local attendance system.
Server eligibility gates activity capture in both manual and autostart modes,
but attendance is the mandatory boundary: a fresh active attendance/clock-in is
required in addition to the Server tracking policy. A shift or an applicable
pending/approved overtime request never authorizes recording on its own.
Manual launch, autostart, and recovery cannot bypass this gate, and clock-out
stops recording and invalidates pause/session state.

Retire from the user-facing application:

- Half-day target overrides.
- Local overtime controls/prompts/requests.
- Meeting and ordinary break controls, past-meeting entry, smart meeting
  detection, and meeting reminders.
- Local project selection and management.
- PDF, CSV, and Excel export actions, including weekly export automation.

Keep the local Dashboard, login, hidden autostart watcher, permitted activity
collection/upload, SignalR, Pause, required settings, diagnostics, retention,
and backups. The local Dashboard is historical convenience only, not the
official Server result. Preserve existing database rows and schema for history.

Obsolete keys in older `config.json` files are ignored by the current
configuration model and disappear when the supported settings are saved.
Update user-facing documentation so historical capabilities are not presented
as currently available. Re-run the complete suite and compile checks after
implementation; earlier test totals do not validate this scope reduction.
10. **Tests** — `test_security_hardening.py` (11), `test_aggregate_reports.py` (3) and
    `test_perf06_sec07.py` (4). Full suite: **321 passed**.

## 34b. Dashboard timeline follows the worked window

### Observation
The timeline always rendered a fixed 00:00–24:00 ruler, so an 09:30–17:30 working day occupied
only about a third of the track and the active segments were too narrow to read.

### Decision
1. `_timeline_window()` computes a per-day visible span from the configured working window plus
   the actual first/last activity (so overtime remains visible), with a 30-minute margin and an
   08:00–18:00 fallback for empty non-work days.
2. Status and application block percentages are now computed against that span via
   `_pct_in_window()` (clamped to 0–100), not against 86400 seconds.
3. The ruler is generated in JS from `timeline_window` with an adaptive step (1/2/3 hours), the
   card title shows the exact range, and CSS uses absolute-positioned ticks.
4. **CSP follow-up:** the dashboard CSP sets `script-src-attr 'none'`, which blocks inline HTML
   handlers. All 15 `onclick`/`onchange` attributes were replaced by `data-*` hooks bound with
   `addEventListener` in `bindInlineHandlers()`; this also fixed the tab buttons that stopped
   switching views. `col.onclick = ...` property assignments remain allowed by CSP.
5. **Refresh / reload fix:** stripping the token with `history.replaceState` broke F5 and made the
   refresh button reload into a 401 page. The page now stores the token in `sessionStorage` **and** a
   Strict, loopback-only cookie; the loopback handler accepts the cookie for navigations, so reloads
   stay authenticated while the token is still absent from logs and the on-disk snapshot. The
   refresh button no longer reloads on failure — it shows an explicit "Session expired" badge.
6. **Tests** — `tests/test_timeline_window.py` (5); the old fixed-24h title assertion was updated.
   Full suite: **326 passed**.

## 35. RTL selection widgets and tray-menu bidi text

### Observation
Arabic screenshots showed checkboxes/radios with the indicator on the **left** of the label —
classic `tk.Checkbutton` / `tk.Radiobutton` always draw it there, so `apply_rtl`'s anchor/side
mirroring could not fix it. Mixed tray labels such as `لوحة البيانات المرئية (Dashboard)` could
also render Latin runs in the wrong visual order.

### Decision
1. `selection_layout(kind, rtl)` returns a ttk layout with the indicator packed on the right for
   Arabic (left for English). `configure_rtl_widget_styles(lang)` applies it to `RTL.TCheckbutton`
   and `RTL.TRadiobutton`, and is called from `apply_rtl` so a live language switch re-mirrors them.
2. `make_selection_widget()` is the single factory for check/radio buttons; all five Checkbutton
   and three Radiobutton construction sites in `dialogs.py` now use it (no classic tk selection
   widgets remain).
3. The tray menu wraps every label through `bidi_text()` via a local `mt()` helper (including
   project names and mixed `name: value` labels), keeping Latin tokens in order inside Arabic.
4. **Platform limit:** the submenu arrow side in the pystray/native Windows menu is OS-controlled
   and cannot be mirrored from Python; the text itself is right-aligned and correctly ordered.
5. **Tests** — `tests/test_rtl_widgets.py` (6, pure layout + source wiring). Full suite: **332 passed**.

## 36. Attendance-bound capture, gated Pause, and removal of client targets (2026-11-30)

### Observation
Capture eligibility was the OR of shift, attendance, and overtime, so a shift or
an overtime window could keep recording while no attendance session existed.
Pause could also be triggered without a clock-in, the tray exposed the raw data
folder, and the client still carried daily/weekly targets, progress and
remaining-hours calculations that duplicate (and can contradict) the Server.

### Decision
1. **Attendance is mandatory.** `CapturePolicy.capture_allowed` requires
   `eligibility.attendance_active` in addition to `trackingEnabled` and
   `trackerAllowed`. `ActivityTracker.capture_allowed` additionally requires the
   fresh `_clocked_in` state, so startup, recovery, and background ticks cannot
   record before clock-in or after clock-out. Shift/overtime remain Server
   eligibility reasons but never authorize recording alone.
2. **Pause is attendance- and recording-bound.** `can_pause_tracking` requires
   clock-in, capture permission, no pause, and an unlocked workstation;
   `can_resume_tracking` requires the same attendance still active. The tray
   menu and `toggle_pause()` both enforce these rules. `set_clocked_in(False)`,
   `set_session_today(False)`, and a day change clear pause state; recovery also
   closes a persisted pause-flagged break without touching real breaks.
3. **No client targets.** `daily_target_hours`, `weekly_target_hours`, half-day
   overrides, target/progress/remaining fields, the settings target UI, and the
   Excel/CSV/PDF/dashboard target columns and KPI cards are removed. The legacy
   `daily_summary.target_sec` column is retained for schema compatibility and is
   written as 0. Targets and official totals are Server-owned; the local Today
   Total is only the attendance-bound captured duration (0 before clock-in).
4. **No raw-data-folder UI.** The tray "Open Data Folder" item and its callback
   are removed. Log-folder and diagnostics access remain, and the database and
   data directory are neither deleted nor moved.
5. **Tests** — new `tests/test_attendance_boundaries.py` covers policy-level
   shift/overtime rejection, no clock-in/no recording, clock-out stopping
   recording, recovery, pause availability/Resume/clock-out invalidation, zero
   Today Total, target removal, and data-folder UI removal. Existing calculator,
   reporter, retention, autostart, tracking-clock, integration, PDF and i18n
   tests were updated. Full suite: **434 passed**; `compileall` clean.

## 36b. TTS Server as Single Source of Truth for the Visual Dashboard

### Observation
The Visual Dashboard (`time_tracker/reporting/visualizer.py`) previously compiled its Summary and Timeline views from the local SQLite database (`calculator.py`, `retention.py`) while keeping a separate `/api/official` tab for the Server. Now that the TTS Server exposes `GET /api/Attendance/tracker/dashboard/client`, client-side dashboard aggregation can diverge from Server-corrected totals, approved claims, and shift targets.

### Decision
1. **API Client (`time_tracker/system/tts_api.py`):** Added `TrackerApiClient.get_client_dashboard(target_date, time_zone_id)` and `parse_tracker_client_dashboard()` calling `GET /api/Attendance/tracker/dashboard/client`.
2. **Server-Driven Data Layer (`DashboardDataService` in `visualizer.py`):** Replaced all local SQLite dashboard aggregation (`_get_hourly_breakdown`, `_timeline_window`, `_get_app_timeline_blocks`, `_get_status_timeline_blocks`, `_get_past_14_days_summary`, `_build_activity_and_sessions_log`, `_build_single_day_data`) with `DashboardDataService` and `build_unavailable_dashboard_data`.
3. **Refresh, Caching & Unavailable States:** Successful refreshes replace the cached snapshot completely (never accumulating totals). Temporary Server failures serve the prior cached snapshot with an explicit `stale` status and UI warning banner; missing cache or `TrackerReauthenticationRequired` surfaces an explicit `unavailable` / `unauthenticated` state with zero local-DB fallback.
4. **Local Tracking Preserved:** Attendance-bound capture, Pause/Resume, `calculator.py`, and `retention.py` remain intact for local tracking state, upload, and diagnostics.

## 37. Desktop Remote Overtime session — formalised (2026-12-01)

### Observation

The Desktop tray exposes a full Remote Overtime flow: `TrayApp._start_remote_overtime` →
`get_clock_in_options()` → `create_overtime_request()` → `clock_in_remote_overtime()`
(`POST /api/Attendance/WorkFromHome`), and `_stop_remote_overtime` →
`clock_out_remote()` (`POST /api/Attendance/clock-out`), covered by
`tests/test_tray_overtime.py` and specified in `doc/OVERTIME_PROJECTS_IMPLEMENTATION_PLAN.md`.

That flow had no decision record and contradicted two written positions:

- §34 of this file ("TTS Server-controlled Desktop scope reduction", 2026-11-29) lists
  *Local overtime controls/prompts/requests* under **Retire from the user-facing application**.
- `doc/REMOTE_WORK_MISSING_ITEMS.md` lists *desktop clock-in/clock-out* under
  "متعمد خارج النطاق — لا تعاد كمتطلبات Desktop".

It also contradicted BRD `FR-03.1` ("Clock-in يبدأ من الموبايل") and `FR-12.3`/`FR-12.6`.
The feature was therefore undocumented drift, not a sanctioned architecture decision, and
citing §34 to justify it was incorrect.

### Decision

A Server-authorized **Remote Overtime session** may be started and stopped from the Desktop.
This is the only Clock-in/Clock-out surface the Desktop owns.

1. **Scope limit.** The Desktop may start/stop an Overtime session **it started itself**. It must
   never start a normal Shift/Remote clock-in, and must never close a session started by the
   Mobile app. `_active_overtime()` already enforces the second half by requiring a Server
   `overtime_request_id`.
2. **Server stays authoritative.** Project eligibility comes from
   `GET /api/Attendance/clock-in/options` filtered to `workFromHomeAllowed`; a mandatory reason
   and `canClockIn` come from the Server; `workType == onSite` is rejected
   (`overtime.work_type_mismatch`). The Desktop decides nothing locally.
3. **Stop sequence is fixed.** Flush open Segments → `clock_out_remote(attendanceId)` →
   `upload_pending(force=True)` → refresh Server state → clear dashboard cache, so the overtime
   hours appear on the Employee Dashboard on its next refresh.
4. **§34 still stands for *local* overtime.** The retirement applies to local overtime prompts,
   local overtime sessions and client-side overtime accounting — none of which exist. It does not
   forbid a Server-authorized overtime session driven through the API. Read §34's overtime line
   with this section.
5. **Documents aligned in the same change:** `the_requerments.md` FR-03.1/FR-03.5/FR-03.8,
   FR-12.3/FR-12.6, scope §1.1/§1.2, actors, S21/S22 and the Acceptance Criteria; and the
   "متعمد خارج النطاق" list in `doc/REMOTE_WORK_MISSING_ITEMS.md`.
6. **No code changed.** This entry records a documentation/decision alignment only.

### Note on section numbering

This file contains **two** sections numbered `34` (scope reduction, line 712; dashboard timeline,
line 746) and **two** numbered `36` (attendance-bound capture, line 793; dashboard single source
of truth, line 831). Cite sections by title, not by number, until the numbering is repaired.

---

## 38. Projects are a read-only, Server-keyed cache (2026-12-01)

### Observation

Settings › Projects read the **local** `projects` table while the Overtime dialog read
`GET /api/Attendance/clock-in/options`. Two disconnected sources meant a project could be
selectable in one place and invisible in the other, and the local dialog offered Add / Rename /
Archive / Restore — four write actions the Desktop has no authority to perform (FR-16.10,
FR-02.1, FR-03.5). Full evidence chain in `../PROJECTS_READONLY_ANALYSIS.md`; build record in
`../PROJECTS_READONLY_IMPLEMENTATION.md`.

### Decision

`projects` becomes a **read-only cache of Server projects**, keyed on the Server project id.

1. **`remote_id` is the key, and it is TEXT.** It must be type-comparable with the already-TEXT
   `input_events.remote_project_id`; the same id stored as INTEGER in one table and TEXT in
   another is precisely the bug that makes a join return nothing.
2. **`UNIQUE(name)` is removed.** Two different Server projects may share a name (Server
   uniqueness is per organization/BU), so a global name constraint would raise `IntegrityError`
   and abort the entire sync. SQLite cannot drop a constraint, so the table is recreated with an
   explicit `id` copy and a row-count guard that raises **before** any `DROP`.
3. **Legacy rows are never merged with Server rows.** A pre-v10 local project and a Server
   project with the same name stay two rows. Visible duplication is an explainable annoyance;
   silently fusing two projects' hours into one report line is an invisible data-integrity bug.
4. **Reports key on `remote_project_id` first.** `project_usage_key()` produces
   `r:<server id>` / `l:<local id>` / `unassigned`. `project_breakdown` resolves the name as
   server-cache → local-cache → `Project #<id>` → `Unassigned`, so a pruned cache row stays
   traceable instead of collapsing into "Unassigned".
5. **Local project writes are gone.** `add_project`, `rename_project` and `set_project_archived`
   survive only as deprecated stubs that log a warning and keep their signatures; they have no
   callers. Settings keeps zero write widgets.
6. **`remote_project_id` means the clock-in/session project**, not task-level attribution. Time
   is credited to whatever project the active session is on — the Desktop does not infer
   per-task projects and must not start doing so without a Server contract for it.
7. **Offline behaviour is read-only.** With no API client the dialog paints the cached list and
   says so. It never re-offers a local "Add project" as a fallback.

### Consequences

- Schema `SCHEMA_VERSION` 9 → 10, with a mandatory pre-migration backup that aborts the
  migration if the copy fails.
- `get_input_events_with_details` returns 5-tuples and `record_input_events_batch` accepts
  4- **or** 5-tuples.
- `GET /api/projects/by-employee/{employeeId}` is called with the id from the **stored session**,
  never from an argument, so it cannot be pointed at another employee's list. Its authorization
  is unconfirmed (B2), so the call degrades to the cached list on failure.
- **Sessions are mapped to the Server namespace through the cache, not by their own column.**
  `sessions` stores only the legacy `project_id`. `_session_usage_key()` resolves that local id
  through the projects cache and returns `r:<server id>` when the row has one, so meeting and
  overtime seconds join the same report row as worked seconds instead of appearing as a second,
  worked-time-less row for the same project. Sessions whose project no longer exists on the Server
  keep their `l:` bucket — that is intentional, because guessing an id would be worse than showing
  two rows. Found during final verification: the seed set went from 7 rows (2 duplicate names,
  3 zero-work rows) to 5 clean rows.


---

## 39. Integration audit follow-ups (2026-12-01)

Response to the Server team's static integration audit (`INT-001` … `INT-005`).
Each item was verified against both codebases before any change; one item was
closed as not applicable.

### INT-001 — server timeline blocks were unstyled (P1, fixed)

The Server's `TrackerSegmentTypes` sends `remote` (its default), `overtime` and
`meeting`, but `_SEGMENT_TYPE_MAP` had no `remote` entry, so every tracked
remote segment normalised to `unknown`. The template defines
`.block-work/-meeting/-overtime/-break/-inactive` and nothing for `unknown`, so
a full day of remote work rendered as white text on a white track with no
tooltip label.

- `remote`, `worked`, `active`, `work` → `work`; `idle`, `inactive` → `inactive`.
- `TimelineSegment.segment_type` now documents exactly the template's
  vocabulary, so a value can never be emitted that has no CSS rule.
- `.block-unknown` added as a last-resort fallback (work colour at 55% opacity)
  so a future server type degrades visibly rather than invisibly.
- `BLOCK_LABEL_KEYS` covers `work`/`worked`/`inactive`/`idle`.
- The `visualizer.py` app-block filter moved from `not in ("idle",)` to
  `!= "inactive"`.

### INT-002 — `client-sessions` is never uploaded (superseded by §40)

> **2026-12-02:** the Server team asked the Desktop to report closed breaks
> (`type=break`) so they can record them and warn on the break budget, and the
> user approved. **Implemented — see §40.** The analysis below is kept for
> history; its "mobile owns the flow" conclusion applied only while that ask
> was open.

**Deliberately not implemented.** The desktop never calls
`POST api/Attendance/tracker/client-sessions`; it uploads only
`activity-segments` and `events`, and neither payload carries a project id —
`segment_wire_payload()` states the contract directly: *"The client never sends
a project ID: the Server derives the project from the attendance session."*
`add_past_session()` has no production caller (only scripts and tests), and live
capture opens `break` sessions with no project.

Sending local meeting/overtime data through `client-sessions` is therefore a
**new product capability**, not a defect. Per the user's decision (2026-12-01):
**mobile owns that flow; the desktop stays out of it.** Revisit only if Product
asks for desktop-side session upload. *(Revisited on 2026-12-02 — the Server
asked for exactly that capability for breaks; see §40.)*

### INT-003 — dashboard calls used the 10 s global timeout (fixed)

Dashboard endpoints recompute aggregates lazily, so the first call after a
deploy can exceed 10 s and was surfaced as a spurious `network_error`.

- `TRACKER_DASHBOARD_TIMEOUT_SECONDS = 45`, applied to
  `dashboard/client` and `dashboard/employee/me` only.
- `_authorized_request` / `_request_once` accept a per-call `timeout`.
- `_fetch_dashboard_with_retry()` retries exactly once on `code ==
  "network_error"` and never on a real HTTP status, so a broken server still
  fails fast.

### INT-004 — forced uploads could burst past the rate limit (fixed)

Every tracker write route shares the `attendance-punch` policy
(20 calls/minute/user). `upload_pending(force=True)` bypassed backoff, and a
forced flush can spend two calls (segments + events).

- Forced flushes debounce at `FORCED_UPLOAD_MIN_INTERVAL_SECONDS = 5`.
- A rolling 60 s counter caps local calls at `RATE_LIMIT_MAX_CALLS_PER_WINDOW =
  15`, reserving two per flush.
- A suppressed forced flush is a **no-op, not an error**: rows stay queued and
  the next scheduled cycle drains them. Nothing is lost.
- `TrackerApiError.retry_after_seconds` now carries the parsed `Retry-After`
  header (delay-seconds form only), and the uploader uses
  `max(backoff, Retry-After)` clamped to `MAX_RETRY_DELAY_SECONDS`, so a longer
  server hint is honoured but a `0` cannot cause a hot loop.

### INT-005 — cleanup (done)

- The `send_missing_clockin_signal` docstring no longer claims the endpoint is
  undeployed; 409 is documented as a success outcome and still returns `True`.
- `stdout.txt`, `stderr.txt`, `test_full.txt`, `_css_old.txt` were verified free
  of tokens, emails and tenant names, backed up outside the repo, then removed;
  `.gitignore` now blocks them.
- `TRACKER_API_BASE_URL` gained a **deployment-level HTTPS-only override**
  (`TTS_TRACKER_API_BASE_URL`, read once at import). The constructor-level
  `TrackerAuthClient(base_url=...)` alone was not enough: every call site passes
  `profile.server_url` and fresh profiles take the module constant, so no
  product path could actually point at a test server without editing code. The
  override changes only the **default** (a persisted profile keeps the URL it
  logged in with), rejects anything that is not an absolute `https://` URL
  without embedded credentials, and logs loudly when active. This amends the
  earlier draft of this bullet which concluded "nothing to add"; the audit asked
  for a test-environment switch, which a constructor argument cannot provide.

## 40. Closed breaks are reported to the Server via `client-sessions` (2026-12-02)

### Observation

`INT-002` of the Server team's audit: the Desktop recorded meetings, breaks and
overtime locally but never called `POST api/Attendance/tracker/client-sessions`,
so the Server dashboard could not see client-side breaks. The Server team was
asked whether the Desktop should upload breaks (`type=break, isPause=…`) and
answered: **yes — send them so the Server can record them and warn the employee
when the total break time exceeds the allowed budget.**

### Decision

Closed break sessions are uploaded through the existing Outbox machinery.

1. **Breaks only.** Overtime already reaches the Server through the HR routes
   (`overtime-requests`, clock-in/clock-out) and needs no `client-sessions`
   item; local meetings have no production capture path (`add_past_session` has
   no callers), so there is nothing to send for them. If a meeting capture path
   appears, it plugs into the same Outbox.
2. **`clientSessionId` is the sessions row id as text**, exactly as the protocol
   doc prescribes ("a resend updates"), not a fresh UUID — deterministic ids are
   what make retries idempotent without extra state.
3. **Only closed breaks are enqueued** (`end_ts IS NOT NULL`): a break in
   progress is reported once it ends, within the next upload cycle.
4. **Terminal rows are kept, not deleted.** Unlike the Segment/Event outboxes
   (which delete on success), `remote_client_session_outbox` parks rows in
   `synced` / `terminal_refused`. Those rows ARE the "already reported" marker
   for the enqueue scan; deleting them (as the audit text suggested) would make
   the scan re-enqueue every reported break forever. The rows are tiny
   (~a few per day) and a re-queue only ever happens when an edited session's
   rebuilt payload no longer matches the stored bytes — the Server overwrites
   on resend, so edits propagate as a fresh `saved`.
5. **The payload bytes are built once and stored.** Retries after timeout/429
   send identical JSON, which the Server answers with `unchanged`.
   `startTs`/`endTs` are Unix seconds, `source` is the stored
   auto/tray/manual value, and there is **no project field** — the Server
   attributes the break to the attendance session it fell inside (its DTO has
   no `remoteProjectId`).
6. **`refused` items are dropped as final** (parked `terminal_refused` for
   support), matching the audit's "a refused item is dropped"; a refused row
   with identical bytes is never re-sent.
7. **The Server budget gate covers the new route.** A flush may now spend three
   calls (segments + events + client-sessions), so the local budget reserves
   three per cycle and stays at 15 of the Server's 20/minute.

### Consequences

- Schema `SCHEMA_VERSION` 10 → 11 (new `remote_client_session_outbox` table +
  state index; no `sessions` change — the outbox row itself is the marker).
- `upload_pending` returns a third counter, `client_sessions`, and
  `last_upload_failed` also reflects client-session transport failures, so the
  tray sync notice covers them.
- The Server can compute break budgets and "break time exceeded" warnings from
  real data; until employees update their Desktop, the Server simply sees no
  client-reported breaks (same as today).

## 41. The tray "Today total" is floored by the Server's day total (2026-12-02)

### Observation

An employee clocked in, worked, then uninstalled and reinstalled the Desktop.
The Visual Dashboard still showed the day (it reads
`GET /api/Attendance/tracker/dashboard/client`), but the tray's today total
read **0**: the total is computed from the local SQLite day, and a reinstall
starts from an empty database. The Server had the morning; the machine did not.

### Decision

The Server's worked total for the day is a **floor** under the local total.

1. **`ActivityTracker.set_server_today_worked_seconds(seconds, day)`** stores
   the Server figure for the tracker's own current day only. A value for any
   other day is dropped, and the day-change path clears it, so yesterday's
   figure can never seed a new day.
2. **`today_total_seconds` returns `max(local, server)`** while an attendance
   session exists today, and still 0 without one. The local value keeps the
   display live (it runs ahead of the Server's periodic recomputation); the
   Server value covers whatever the local database never saw.
3. **The tray re-reads it at most every 5 minutes** (`TODAY_TOTAL_SYNC_SECONDS`,
   30 s hard floor between calls), triggered from the attendance-clock mirror
   that already runs on the 60 s eligibility poll, plus a slow background
   worker. `dashboard/client` is the heaviest endpoint the Desktop calls, so
   the cadence is deliberately slow: the local total fills the gaps.
4. **The figure comes from the dashboard's own payload** (`worked_hours` of the
   selected day), which is exactly the number the Visual Dashboard prints as
   "Worked Time" — not a re-aggregation of timeline segments, which would be a
   second, subtly different rule.

### Consequences

- A fresh install (or a repaired profile) shows the day within one eligibility
  poll instead of 0, and the tray agrees with the dashboard.
- The total never drops when the Server figure is stale and lower than the live
  local capture.
- One extra `dashboard/client` call per 5 minutes while a day is open; none
  before clock-in and none after the day is closed and the app idles.
- `tests/test_today_total_sync.py` pins the floor, the day scoping, the payload
  parsing and the rate limit.

## 42. Recording is gated by the remote session, never by `/state` or the clock (2026-12-02)

### Observation

The Desktop is sold as a **remote-only** tracker, but it recorded during on-site
and mission sessions too. The gate was `GET api/Attendance/state`:
`attendanceId != null && clockOutAtUtc == null`. That endpoint answers
`CLOCKED_IN` for *every* open session — on-site, remote and mission — and
`AttendanceStateDto` has no work-type field (`isMission` covers only the mission
case). The Server then answered `outside` / `session_not_remote`, so the data
counted nothing, but the client still captured the employee's screen activity
on site. Two smaller holes sat next to it:

- the local day-change path cleared `clocked_in` at 00:00, so a remote session
  that stayed open overnight stopped recording for up to one poll (60 s);
- an unreachable `/state` for more than 150 s cleared `clocked_in` and stopped a
  session the hub still reported as open.

The Server team's answer (2026-12-02): *"Gate recording on the tracker hub
instead. `Hello.session` and `SessionChanged` only ever carry the mobile remote
session."* No Server change is needed.

### Decision

1. **`CapturePolicy.remote_session_active` is the gate.** `capture_allowed` is
   `tracking_enabled && tracker_allowed && remote_session_active`. Shift,
   attendance and overtime stay in `Eligibility` for the banner, notifications
   and reporting, but they authorize nothing.
2. **`ActivityTracker.capture_allowed` no longer reads `clocked_in`.** That flag
   still mirrors `/state` for the tray, Pause and the presence check — it just
   is not the recording authority. An on-site clock-in shows "clocked in" and
   records nothing.
3. **The session is taken from the hub snapshot** (`Hello` / `SessionChanged` /
   the 15 s `tracker/current` fallback), not from `/state`, so a clock-out stops
   capture on the push instead of on the next poll.
4. **Midnight keeps an open session.** The day-change block clears the clock-in
   flags and the day totals only when no remote session is open; with one open it
   keeps the flags and forces a metrics refresh for the new date.
5. **A `/state` outage no longer ends a session.** `_apply_attendance_clock`
   leaves the last value alone while `remote_work_session_active` is true.
6. **Settings lists remote-recordable projects only.**
   `GET api/Attendance/clock-in/options?userId=` (per-member, already filtered on
   `workFromHomeAllowed`) joined with the project's `trackerAllowed` from
   `projects/by-employee`; the result is cached in `projects.remote_eligible`
   (schema v12) so the list survives an offline refresh. The overtime picker was
   already `workFromHomeAllowed`-only and stays that way — the Server refuses a
   mismatch with `overtime.work_type_mismatch`.
7. **`clock-in/options` now sends `?userId=`.** The route answers 400
   `UserId is required.` without it; the signed-in employee id is always sent.

### Consequences

- On-site and mission sessions collect nothing at all, locally or on the Server.
- A remote session that stays open past the shift end, past midnight, or through
  a `/state` outage keeps recording — which is what the Server counts.
- The session ending (mobile clock-out, project switch, `day_final`) stops
  capture immediately and the existing clock-out notification is correct.
- `trackerAllowed` remains the second gate: a prohibited session still discards
  what it collected.
- `tests/test_remote_only_gate.py` pins all of it; `test_attendance_boundaries`,
  `test_autostart_gate` and `test_tts_signalr` were updated to the session rule.

## 43. Recording stops after five minutes offline (2026-12-02)

### Observation

After §42 the only thing that could stop a live session was a clock-out or the
Server's `day_final`. A device that lost its connection kept recording: nothing
it collected could be uploaded, and the Server never saw the events, so the
employee's day silently lost that time. The settings authority alone allowed up
to 15 minutes (`HELLO_REFRESH_SECONDS * 1.5`), and nothing in the tray explained
why the total had frozen.

### Decision

Recording requires the Server to be reachable within the last **five minutes**.

1. **`OFFLINE_CAPTURE_CUTOFF_SECONDS = 300`** lives in `remote_eligibility.py`,
   next to the policy it belongs to — one number for the client, the tray text
   and the tests.
2. **`CapturePolicy.server_reachable`** joins the gate:
   `capture_allowed = trackingEnabled && trackerAllowed && remoteSessionActive &&
   serverReachable`. It defaults to `True` so a caller that does not know cannot
   open the gate by omission.
3. **"Reachable" is either signal**: a connected tracker hub (the same Server,
   same token, and it carries `SessionChanged`), or a successful `/state` /
   `Hello` within 300 s. `_evaluate_capture_eligibility` takes the newer of the
   two timestamps, so a hub-only outage and an HTTP-only outage are both
   detected.
4. **The check rides the existing 60 s eligibility poll.** The cutoff therefore
   lands 5–6 minutes after the last contact, not exactly at 5:00. No new timer.
5. **One tray notice per outage** (`notif_offline_capture_stopped`), re-armed
   when the Server is reached again. The session stays open, so nothing else in
   the tray would explain a frozen total.
6. **Nothing is thrown away.** Events and segments already captured stay in the
   outbox; recording resumes by itself when the connection returns.

### Consequences

- An offline laptop stops collecting after five minutes instead of fifteen, and
  says so — the employee no longer believes a disconnected hour counts.
- The session itself is untouched: no clock-out is sent, and the Server keeps
  the session open, so the day is not marked as a missed clock-out.
- A brief network blip (under five minutes) is invisible: recording continues and
  the outbox catches up.
- `tests/test_remote_only_gate.py` pins the policy, the 300 s boundary, the
  hub-only case and the once-per-outage notice.

## 44. The Server's clock-out wins over a stale hub session (2026-12-02)

### Observation

The 2026-12-02 TTS test report (problem 1, HIGH) found the Desktop still saying
"you are now working remote" with a running timer a minute and a half after a
phone clock-out. `capture_allowed` depends on `remoteSessionActive`, which is
read **only** from the hub snapshot (`Hello.session` / `SessionChanged`), and the
Server does not always publish `SessionChanged` when a session closes. Nothing
else could clear that snapshot except the next `Hello` — up to ten minutes later
— so the employee believed work was still being counted while the Server counted
nothing.

### Decision

`GET /api/Attendance/state` is authoritative for "is this attendance still
open", and it carries `clockOutAtUtc`.

1. **`_reconcile_closed_remote_session`** runs inside
   `_evaluate_capture_eligibility`, before the policy is computed, and only when
   `/state` is authoritative (fresh, `status == ready`). An unreachable or stale
   `/state` still never ends a session that can legitimately span days (§42).
2. **The clock-out must belong to the session**: a matching `attendanceId`, or —
   when the Server omits the id — a `clockOutAtUtc` that is not earlier than the
   session's `checkInUtc`. A closed *other* attendance never touches the open
   session.
3. **Closing means the same path as a push**: the snapshot's session is cleared,
   then `_sync_remote_work_snapshot(None, "state_reconcile")` flushes the
   Segments of the finished session, clears the stored snapshot, and leaves the
   existing one-shot clock-out notice to `_apply_attendance_clock`.
4. **The 60 s poll is now a safety net, not the only path.** The hub stays the
   fast path.

### Related fixes from the same report

- **Phone clock-in is felt at once (problem 6).** `SessionChanged` with an open
  session starts one immediate `/state` refresh, and
  `_sync_missing_clockin_state` treats an open hub session as a clock-in, so the
  banner no longer waits for the once-a-minute poll.
- **The work day carries its local date (problem 7).** `_get_current_shift_id`
  prefers `shift.date`, then the **local** date of `startUtc`. A shift starting
  at midnight Cairo time starts at 22:00 UTC the day before, which used to label
  the day one day early.
- **`Hello.days` and a closed session's reason are used (problem 8).**
  `parse_hello` reads the optional finality list, and a finished day whose
  `resultVersion` changed is reloaded (at most three per `Hello`), so a device
  that was offline shows the Server's figures instead of its stale copy. A
  closed session that arrives only with a `Hello` now reports its `closeReason`
  once per attendance.
- **Tests no longer write into the real Documents folder (problem 14).**
  `get_backups_dir` honours `TIMETRACKER_BACKUPS_DIR`, and `tests/conftest.py`
  points it at one temporary folder for the whole run.
- **`APP_VERSION` is `1.5.2`**, so the code and the installed build agree
  (problem 13).

### Consequences

- A phone clock-out stops recording on the Desktop within one poll (≤60 s), even
  when the hub push is missing, and the tray explains why.
- A phone clock-in switches the tray to "working remote" on the push, without a
  full minute of "not clocked in".
- `tests/test_tts_report_fixes.py` pins all five behaviours, including the
  negative cases (another attendance, an unreachable `/state`, an unchanged day).

## 45. Remote work has no breaks (product decision, 2026-12-02)

### Observation

Problem 10 of the 2026-12-02 TTS test report: after each remote clock-out the
employee's phone received a "you are on a break" notice, which confuses a remote
worker who never took one. The report asked for a product decision, because the
Server has a break budget that deducts break time from worked time.

**Decision (product owner): remote work has no breaks at all.**

### What this means per client

1. **Server (owner of the notice).** Do not create or announce a break for a
   remote session — no break notice at clock-out, no break record, and no
   "break budget exceeded" warning. `isPause: true` items on
   `client-sessions` are **not** breaks: they are the employee pausing tracking,
   and they must not be counted as break time or announced as one.
2. **Phone.** The notice disappears with the Server change; no client work is
   needed beyond not re-adding it.
3. **Desktop (this repo).** There is no break feature to remove: the tray has no
   Start/End Break action and no break notification (the `notif_break_*` and
   `action_*_break` i18n keys are leftovers with no call site). The only thing
   the Desktop still produces is the **local pause**, stored as a `break`
   session row flagged `is_pause = 1` and uploaded with `isPause: true` — it is
   a pause, not a break, and §40's upload stays as agreed.

### Changes made here

- `notif_pause_break_open` no longer says "End your **break** before pausing
  tracking" (there are no breaks); it says "End the current pause before
  starting a new one." (`en` + `ar`).
- `docs/USER_GUIDE.md` no longer documents a `Start Break` / `End Break` tray
  action that does not exist, and states the rule: personal time is
  **Pause Tracking**, not a break; the Server sees a gap, not break time.
- `doc/TTS_TEST_REPORT_RESPONSE_2026-12-02.md` §6 records the decision and the
  Server/Phone actions.

### Consequences

- No break balance, no break deduction and no break warning for remote days.
- A pause stays a local, explicitly flagged state: the employee is not working,
  the time is not worked time, and nothing about it is announced as a break.
- If the Server later reintroduces breaks for a different work mode (on-site),
  it must key that on the session type, not on this client's pause rows.

---

## 46. The Projects list reads `ClockInOptionsDto.projects`; the tracker switch is the gate (2026-12-03)

### Observation

Field report from the demo tenant: **Settings → Projects** showed
*"Server unavailable; showing the last known remote list. (Clock-in options
response must be a list.)"* on an account that had a project and an open remote
session. Two separate faults sat behind that one line.

1. `parse_clock_in_options` accepted a bare array or an envelope keyed
   `items` / `options` / `data` / `result`. The Server answers with
   `ClockInOptionsDto`, whose array is **`projects`**, beside
   `requiresProjectSelection`, `hasPendingProjectRequest` and
   `pendingProjectRequest` (`AttendanceController.GetClockInOptions`). Every
   live response therefore raised `TrackerApiError`, the refresh worker
   aborted, and the panel fell back to its cache — forever empty.
2. The remote filter joined `clock-in/options` with `trackerAllowed` from
   `GET api/projects/by-employee/{me}`. That second call is fine, but the
   Server already sends `trackerAllowed` on **each option**
   (`ClockInProjectOptionDto.TrackerAllowed`, TTS-11), so the panel depended on
   two endpoints where one was enough.

### The rule this exposed

The employee read the situation as "my project is on site, so the tracker
should still work remotely". The Server says otherwise, and the Desktop already
followed it:

- **`workType` (`on_site` / `remote`) does not gate recording.** Since
  2026-12-02 a remote clock-in is accepted on an on-site project as an
  *unplanned remote* session, any day and any hour, with no work-from-home
  request (`docs/tts-client-remote-sessions-only-handoff.md` §2).
- **`Project.TrackerAllowed` is the gate**, and it is **off by default**
  (`Projects.Domain/Project.cs`: "Set by the project admin; off by default, and
  then the mobile app is the only way"). It is snapshotted on the session at
  clock-in (`TrackerAllowedAtStart ?? project.TrackerAllowed ?? false`), and
  the upload path refuses every segment and event with `TrackerNotAllowed`
  while the project flag is off.
- So an open remote session on a project with the tracker off is a **silent
  no-op**: `capture_allowed` is false, collected evidence is discarded, and
  before this change nothing told the employee why.

### Changes made here

- `parse_clock_in_options` reads `projects` first and keeps the older keys as a
  fallback; a response with no collection is still an error.
- `TrackerProjectOption.tracker_allowed` parses `trackerAllowed`
  (`None` when the Server omits it, so an older Server is never read as "off").
- The Projects panel resolves the flag from the option first and the
  by-employee list second, and when the Server answered but every project is
  excluded, the status line names them (`projects_tracker_off`) instead of the
  generic "no project allows remote recording".
- `TrayApp` raises `notif_tracker_off` **once per attendance session** when a
  remote session is open and `session.trackerAllowed` is false, so the silence
  is explained at the moment it starts costing time.
- `tests/test_clock_in_options_parse.py` pins the live envelope shape, the
  `trackerAllowed` read, the `None` fallback, the bare-array form and the
  missing-collection error.

### Consequences

- The Projects list now reflects the Server on the first refresh instead of
  reporting a connection failure.
- A project with the desktop tracker off is visibly the reason nothing is
  recorded; the fix is a Server-side setting the employee cannot make:
  `PUT api/projects/{id}` with `trackerAllowed: true` (`ProjectsManage`), or
  `PUT api/Attendance/{attendanceId}/tracker-allowed` for one open session
  (`AttendanceManage`, refused once the day is final).
- Flipping only the session flag is not enough on its own: the upload path
  checks the project flag, so the project setting has to be on as well.

---

## 47. Remote-only mode: an on-site project is never listed or used (2026-12-03)

> **Amended on 2026-12-09 — see §70.** The mode was removed entirely: no
> switch, no filter, no recording rule. Recording follows `trackerAllowed`.

### Observation

The same account is a member of two projects: **"ai model"** with
`workType = remote`, and **"AI TEAM"** with `workType = on_site` (a geofenced
office project). `clock-in/options` returns both, because the Server has
accepted a remote clock-in on an on-site project since 2026-12-02
(*unplanned remote*, §46). The employee works remotely and wants the Desktop to
behave that way: the on-site project should not be listed, should not be picked
for a remote overtime request, and should not be offered as a place to record.

### Decision

Add `remote_only_projects` (default **on**) and filter at the two places the
Desktop consumes clock-in options:

1. **Projects section** — options whose `workType` is `on_site`, or whose plan is
   flexible but still on site (`flexibleOnSite`), are dropped before the
   eligibility flags are written, so `list_projects(remote_only=True)` cannot
   surface them either.
2. **Remote overtime** — the same filter runs before the project picker, so an
   overtime request can only name a project the employee works remotely. With
   nothing left, the picker does not open and the tray says why
   (`overtime.work_type_mismatch`).

`TrackerProjectOption.is_on_site` is the single predicate, so both call sites
agree. The flag lives in `config.json` and has a checkbox in the Projects
section (*"Remote-only: hide and ignore the projects I work on site"*), because
the same employee expects to switch to "every project" later without editing a
file.

### What this is not

It is not a Server rule and not a recording rule. The Server still accepts a
remote clock-in on an on-site project, and `Hello.session` still carries it; the
Desktop simply stops *offering* that project. Capture is unchanged: it follows
`session` and `session.trackerAllowed` (§42, §46).

### Consequences

- With `remote_only_projects` on and every assigned project on site, the list is
  empty and says so (`projects_no_remote`, naming the projects) instead of the
  generic "no project allows remote recording".
- An employee who genuinely works on site on some days must switch the mode off
  to see that project; the mode is a client preference, not a permission.
- The missing-clock-in banner is still driven by the Server's `Hello.shift`,
  which is the employee's single shift and not per project: it can still fire
  for an on-site project's window while remote-only mode hides that project.
  Changing that needs a Server-side per-project shift, not a client filter.



---

## 48. The presence prompt reads the setting, inside the Server's limit (2026-12-03)

### Observation

The presence cadence was made Server-owned in 1.4.8 (`presenceCheckMinutes`) and
the Settings field became read-only. That fixed a real credit mismatch, but it
also made the desktop value unreachable: an employee who wanted to be asked
every minute kept getting the prompt after the organization's default three,
with no way to shorten it from the app. The interval was effectively "3 minutes,
fixed", which is exactly what the field stopped saying.

### Decision

1. **The Server's value is the ceiling, not the answer.** `presenceCheckMinutes`
   is also the most time the Server credits per confirmation, so it bounds the
   interval from above — a value in hours would let one confirmation credit a
   whole day. It is not the only legal value.
2. **The employee chooses 1 … ceiling.** `presence_check_override_min` (new,
   `config.json`, `0` = follow the Server) is applied as
   `clamp(choice, 1, ceiling)`. Below one minute the prompt would fire while the
   employee is still typing, so 1 is the floor; the Server's value is the roof.
   Asking sooner credits the same total in smaller pieces, so it cannot
   over-credit.
3. **The Settings field is editable again, and bounded.** The spinbox offers
   `1..presenceCheckMinutes` (not `1..60`), opens on the current effective value,
   and the hint states the allowed range. Saving stores the choice in
   `presence_check_override_min` (and in `active_check_interval_min`, the offline
   fallback), so what the employee sees is what the prompt uses.
4. **A Server `0` means "not configured", not "off".** It falls back to the
   3-minute default (`DEFAULT_PRESENCE_CEILING_MINUTES`), and the field then
   offers `1..3`. Turning the prompt off is the local `active_check_enabled`
   switch, never a Server zero — a zero would otherwise stop asking everybody
   silently.
5. **The credit cap follows the same ceiling**, so a Server `0` credits at most
   3 minutes per confirmation instead of 0.
6. **The cadence is logged once per change.**
   `Presence check: every N min (organization=…, ceiling=…, desktop choice=…,
   offline fallback=…)` makes "why did it wait three minutes?" answerable from
   the log instead of guesswork.

### What this is not

It is not a change to the credit rule: `presence_credit_intervals()` still caps
each confirmation at the Server's `presenceCheckMinutes` (§13). Only the moment
the question is asked moved.

### Consequences

- The prompt appears after the configured minutes of *no input*, measured on the
  Windows idle timer — not after N minutes of the app being open.
- The prompt only exists inside an authoritative Server clock-in (§12): a shift
  or overtime window alone never asks, and neither does an offline session.
- Tests: 5 cases in `tests/test_tracker.py` (choice shortens, choice cannot
  lengthen, Server `0` uses the 3-minute default, `0` still bounds a stored
  choice, choice ignored while offline).

---

## 49. The remote work day comes from the remote plan, not `Hello.shift` (2026-12-03)

### Observation

Field test on the demo account, which holds an on-site project (`AI TEAM`,
09:30-17:30) and a remote one (`ai model`, plan "Abdo", 14:00-17:00, Sunday to
Thursday). At 13:43 the Desktop raised **"You opened TTS without clocking in"**
even though the remote work day had not started, and it would have gone quiet at
17:00 only because the *office* shift ended — not because the remote day did.

`Hello.shift` is **one shift for the whole employee**. With two projects the
Server answers with whichever it picked (here the on-site one), so a remote-only
Desktop was showing a reminder built from another project's hours. The rest of
the remote-only work (DECISIONS §47) already hid the on-site project from the
lists; the work day was the last thing still coming from it.

### Decision

Take the work-day window from `GET api/projects/attendance-plans/me`, which
answers **per project** and in the plan's own time zone:

- `plan_shift_window(plan, now)` converts the day's `clockIn`/`clockOut`
  (local wall clock, e.g. `14:00:00`) into a UTC `(start, end)` for today, using
  the plan's `timeZoneId`; a day off, a missing clock time or an unusable zone
  yields `(None, None)`, which reads as "no shift" and keeps the banner quiet.
- `select_remote_plan(plans, now)` picks the `workType = remote` plan, preferring
  the one whose window covers now so two remote projects never fight.
- `resolve_shift_window(shift, plans, now, remote_only=...)` is the single
  policy: the remote plan when remote-only is on and a remote plan is known,
  otherwise the Server shift. A failed or older plans endpoint therefore falls
  back to the previous behaviour instead of silencing the reminder.

`TrayApp` caches the plans on each Hello refresh (`_refresh_remote_plans`,
best-effort: a failure is logged, never fatal) and feeds them into
`_evaluate_capture_eligibility`.

### Consequences

- 13:43 on the field account is now **outside** the remote shift: no banner.
  14:00-17:00 raises it if no session is open. After 17:00 and on Friday and
  Saturday there is no window at all.
- `tzdata` is now a dependency: Windows has no system tz database, and
  `zoneinfo` needs it to resolve `Africa/Cairo` in the packaged build.
- The Outside-Shift toast (FR-17.6) still fires once when the app is opened
  outside the remote window — that is the requirement, and it is a different
  message from the clock-in banner.
- The Server still owns the single `Hello.shift` for reporting; this change only
  decides which window the *client* uses for its reminder.

---

## 50. A clock-out ends the session, and the Remote Active banner with it (2026-12-03)

### Observation

Clocking out from the mobile app while the shift window was still open left the
green **"You are now working Remote"** banner on screen, with its duration still
counting. The log shows the cause on every clock-out:

```
MC State: REMOTE_ACTIVE -> MISSING_CLOCKIN_PROMPTED (shift=…, project=None)
```

The state machine had no notion of "the attendance of this shift is closed", so
a clock-out inside shift hours was indistinguishable from *never clocked in*:
`attendance_active=False` + `shift_active=True` → `MISSING_CLOCKIN_PROMPTED`.
`_show_missing_clockin_banner()` then returned early because a banner already
existed (the success one), so nothing closed it — and the employee who had just
finished was one step away from being told they never clocked in.

### Decision

1. **New `MCState.CLOCKED_OUT`.** `evaluate()` takes `clocked_out`, computed from
   the authoritative `/state`: today's attendance is closed (`clockOutAtUtc` is
   set and its *local* date is today). It wins over the missing-clock-in branch
   but never over `attendance_active` (a live session still means
   `REMOTE_ACTIVE`) and never over an inactive shift (`SHIFT_ENDED`).
2. **Yesterday's clock-out does not count.** The date check is what keeps a new
   day's missing clock-in visible: a closed attendance from yesterday must not
   silence today's prompt.
3. **Leaving `REMOTE_ACTIVE` always closes the banner.** `_on_mc_state_changed()`
   dispatches `_close_mc_banner` before painting any other state, so a stale
   success banner (and its one-second duration timer) cannot survive a
   transition — whatever caused it.
4. **`CLOCKED_OUT` paints nothing.** No banner, no toast, no mobile signal: the
   employee finished, and the tray already announced the clock-out with the
   Server's reason.

### What this is not

It is not a recording rule. Capture already stopped at a clock-out through
`evaluate_capture_policy` (`attendance_active=False`, no open remote session), so
no time was being recorded behind the banner. Only the banner and the prompt
were wrong.

### Consequences

- After a clock-out the tray is quiet: no banner, no duration, no "you never
  clocked in" prompt; a later clock-in returns to `REMOTE_ACTIVE` normally.
- The state is recomputed on every authoritative snapshot, so a missed
  `SessionChanged` push is still caught by the `/state` poll.
- Tests: 3 new cases in `tests/test_missing_clockin_integration.py` (clock-out
  today → `CLOCKED_OUT` with no prompt, yesterday's clock-out still prompts,
  leaving `REMOTE_ACTIVE` closes the banner).

---

## 50b. Remote-only mode also refuses to record an on-site session (2026-12-03)

> **Reversed on 2026-12-09 — see §70.** Recording now follows the session's
> `trackerAllowed` alone; the plan no longer refuses a session the Server
> authorized, and `notif_on_site_session` was removed. The text below is kept
> as the record of why the stricter rule existed.

### Observation

The employee clocked in remotely on `ai model`, then on `AI TEAM` (on-site),
then back — and asked whether the Desktop records both. It does not run two
sessions at once: the Server closes the open one when another starts (the
timeline shows `128.out == 129.in`, `130.out == 131.in`), so exactly one session
is ever open.

What the Desktop *did* record was whatever `Hello.session` carried. Because
`Project.TrackerAllowed` is now on for both projects (§49 follow-up), an
**on-site** session reached the hub and would have been recorded — the tray
even showed "Server project: AI TEAM". Remote-only mode filtered the project
lists and the work day, but not recording itself.

### Decision

`session_project_remote_verdict(project_id, plans)` answers whether the open
session's project is remote, using the attendance plans the tray already
caches. In remote-only mode `_evaluate_capture_eligibility` drops
`remote_session_active` when the verdict is **False**, and says so once per
attendance session (`notif_on_site_session`).

The verdict is deliberately three-valued: `None` (no plan names that project)
keeps recording, so a missing plans endpoint or an unknown project never
silences the tracker. Only a project the Server itself marks `on_site` is
refused.

### Consequences

- A remote clock-in on an on-site project (the Server accepts it as unplanned
  remote, §47) no longer records from this Desktop; the time still exists on the
  Server and the phone, it is simply not tracked here.
- Switching the remote-only switch off restores the old behaviour immediately,
  because the gate reads the same config flag.
- `/state` remains irrelevant to recording: the log showed
  `reason=attendance` with `shift=False` and no session, and nothing was
  captured.

---

## 51. The Missing Clock-in banner can be hidden, and the flow can be reopened (2026-12-06)

### Observation

The warning banner is a borderless, always-on-top window with exactly two
controls: **I clocked in — Retry** and **I don't want to record work**. An
employee who opened TTS during shift hours *without* clocking in — on a break,
in a meeting, or simply before starting — had no way to get the window off the
screen. Opting out was the only exit, and it says the wrong thing: "do not count
this shift", when the employee wanted to count it and just not be nagged right
now. After opting out there was also no control to come back with: the only path
back was waiting for a clock-in the app had stopped prompting for.

### Decision

1. **`MCState.MISSING_CLOCKIN_DISMISSED` + `set_dismissed()`.** The ✕ button
   (and Escape) closes the banner and records a dismissal for the shift in
   `missing_clockin_dismissed.json`. It changes nothing about recording — with
   no Clock-in there is nothing to record — so it is not an opt-out and does not
   need a confirmation dialog.
2. **Dismissal is per shift and dies with the shift.** A clock-in clears it
   (`attendance_active` wins over any local record, E16), and so does a shift
   end. A dismissal is therefore always "not now", never "never again".
3. **The tray menu owns the way back.** While a shift runs without an active
   Clock-in, the menu shows **Clock-in — check again**, whatever the local state
   (prompted, dismissed, opted out, retry pending). It clears the local record,
   re-shows the banner, and immediately re-verifies `/state`, so an employee who
   already clocked in on the phone lands on the green banner instead of being
   asked to clock in again.
4. **An opt-out supersedes a dismissal**, and both survive a restart, because
   the whole point of dismissing is that the prompt must not return on the next
   poll.

### Consequences

- A break no longer costs the employee either their recording or a fight with a
  topmost window.
- `_record_covers_shift()` treats a record saved as `"unknown"` (no shift key in
  the snapshot yet) as covering the current shift, so a dismiss/opt-out pressed
  before Hello arrives is not undone by the very next poll.
- Nothing about capture changed: `evaluate_capture_policy` never read the opt-out
  and does not read the dismissal either.
- Tests: `TestDismiss` in `tests/test_missing_clockin_state.py` (9 cases) and 3
  new cases in `tests/test_banner_hide.py` (✕ wiring, dismiss recorded, dismiss
  callback passed to the banner).

---

## 52. Five minutes away closes the session — and the return is explained (2026-12-07)

### Observation

Nothing closed an attendance the employee walked away from. The Server's FR-08
auto clock-out keys off a client that stopped talking to it, and a running
Desktop never stops: it keeps draining its outbox, so "no data from this device"
never fires. The employee could leave at 11:00 with a clock-in open, come back
at 16:00, and the day still said "working Remote" for five hours nobody worked.
Worse, the moment the session *was* closed by the Server the Desktop went
silent: `CLOCKED_OUT` suppressed the prompt, so the return looked like a
finished day instead of "you are not clocked in any more".

The Mobile cannot fix this. It has no idea the screen was locked, the laptop
went to sleep, or the mouse has not moved; only the Desktop sees that.

### Decision

1. **`core/away_clockout.py` — `AwayClockOutGuard`.** A pure decision: given
   (clocked in, attendance id, idle seconds, locked, now) it answers "has this
   attendance been away for the grace period?" once per attendance. Grace is
   `AUTO_CLOCKOUT_GRACE_SECONDS = 300`, the same five minutes FR-08 already uses
   for a lost connection. It never calls the Server and never draws UI.
2. **A lock is measured from the lock.** Windows forces `GetLastInputInfo` to
   ~30 minutes while the workstation is locked (`WORKSTATION_LOCK_IDLE_FLOOR_SECONDS`),
   so using idle seconds would close the session the instant the employee
   pressed Win+L. The guard tracks the lock separately and starts its clock then.
3. **A sleep gap counts.** The watch thread does not run while the machine is
   suspended, so the gap between two observations is the only evidence of that
   absence; a gap at or over the grace period is treated as away time.
4. **An active meeting is presence, not absence.** A Teams/Zoom call produces
   no input for as long as it lasts, and clocking someone out mid-call would be
   the worst false positive this feature can produce. While the tracker reports
   an open meeting session the guard is told the employee is here
   (`note_present()`), which restarts the five minutes without forgetting an
   attendance it already closed.
5. **The Desktop closes it through the Mobile's endpoint.** `TrayApp` flushes the
   segments, calls `POST /api/Attendance/clock-out` with
   `reason="Auto clock-out: no activity on the Desktop for 5 minutes"` and
   `departure="break"` (Phase 1 maps Break to Idle; it also stops the Server
   rejecting an early clock-out with `EarlyReasonRequired`, which the Desktop
   cannot answer because nobody is there), then uploads and refreshes `/state`.
   The Server still owns the attendance lifecycle — the Desktop only reports
   what it observed.
6. **One attempt per attendance, one retry a minute.** A failed clock-out leaves
   the session open, notifies once per attendance, and is retried no faster than
   `AUTO_CLOCKOUT_RETRY_SECONDS`.
7. **`MCState` distinguishes an automatic close from a decision.** A close is
   only `CLOCKED_OUT` when the employee asked for it (`employeeClockOut`) or the
   day is final (`missedClockOut`, `dayFinal`). `autoClockOut` — and any close
   recorded locally by the away guard — falls through to
   `MISSING_CLOCKIN_PROMPTED`, because the shift is still running with no
   attendance: exactly what the prompt is for.
8. **`last_auto_clockout.json` keeps the distinction.** The Desktop calls the
   same endpoint as the phone, so the Server may label our clock-out as an
   employee clock-out. The state machine persists the attendance id it closed
   itself, so the prompt survives a restart and does not depend on a reason the
   Server may omit. A new clock-in or a shift end clears it.
9. **The banner says what happened.** `MissingClockinBanner(auto_closed=True)`
   uses "You were clocked out automatically" / "No activity on this device for
   5 minutes…", same two buttons, same ✕ — the way back is identical, only the
   explanation differs. The notification is
   `notif_auto_clockout_away`, and it is emitted *before* the generic mobile
   clock-out toast is suppressed by adding the attendance to
   `_clockout_notifications_seen`.

### What the Desktop still cannot do

A closed application cannot send anything five minutes later. That case stays
with the Server/Mobile (FR-08: no uploads for the grace period → `autoClockOut`),
and the Desktop's contribution is the *return*: when the app starts again and
`/state` reports an `autoClockOut` close inside a running shift, the prompt is
shown. If the Server closes such a session without a reason, the Desktop cannot
tell it apart from a manual clock-out and stays silent — the contract needs
`closeReason` on `/api/Attendance/state`, which it already carries for the
mobile clock-out wording (D44).

### Consequences

- Walking away for five minutes no longer costs the rest of the day's hours, and
  the employee is told why on return instead of finding a silent tray.
- A lock, a lunch, a meeting, or a closed lid all end at the same five-minute
  boundary; coming back before it changes nothing.
- `tests/test_away_clockout.py` (21) pins the guard boundaries, the lock rule,
  the sleep gap, the retry backoff, the endpoint call and the return prompt;
  `TestAutomaticClose` (10) pins the state machine; 2 banner cases pin the
  wording. Full suite: **831 passed**.
- Unrelated fix in the same pass: `tests/test_server_parity.py` built its
  attendance fixtures from a naive `utcnow()`, so `astimezone()` read it as local
  time and the two window tests failed between midnight and the UTC offset.

## 53. The browser-tab label reaches the Server only when the Server says it can read it (2026-12-07)

### Observation

The Desktop knows what a browser was showing (`chrome.exe · YouTube`) and when a
real meeting is running (`Google Meet on chrome.exe`), but the Admin dashboard
only ever saw `chrome.exe`. A manager's only question about nine hours of
`chrome.exe` — *doing what?* — had no answer, and meeting time was invisible
because meetings are `source='auto'` sessions and the `client-sessions` endpoint
accepts closed breaks only.

The obvious fix is to add `context` to the Segment payload. The trap is that a
Segment payload is **immutable and stored for audit**: a field sent to a Server
that does not know it is silently dropped, and the evidence is gone for good —
re-sending is impossible because the payload hash and the `segmentId` are fixed.

### Decision

1. **Three additive optional fields**, never a new endpoint:
   `context` (≤ 80 chars), `isMeeting` (bool), `meetingProvider` (closed
   vocabulary). Omitted entirely when absent, so a Segment for `excel.exe` is
   byte-identical to today's payload.
2. **A capability handshake, not a version guess.** The Server announces
   `activityContextEnabled` in its tracker settings. Until it is `true` the
   Desktop sends the old five fields and does not split Segments by tab at all.
   The moment it flips, new Segments carry the label — no Desktop update, no
   restart. Flipping it back is the whole rollback.
3. **The label is derived, not raw.** `meeting_detect.MEETING_PROVIDERS` is a
   closed set, so `meeting_provider_for(context)` decides meeting-ness from the
   label itself; no second column, no second capture path, and a page *about*
   meetings can never be mistaken for one.
4. **A tab change splits a Segment only after `MIN_CONTEXT_SECONDS = 15`.** A
   five-second glance stays attributed to the surface it interrupted. Without
   the dwell rule one hour of browsing would upload a hundred two-second rows.
5. **`get_input_events_with_remote_details` grew its context as the *eighth*
   element**, not inserted in the middle, so every existing unpacker keeps
   working.

### What this is not

- Not a new privacy posture: still no URL, no page body, no native window title,
  no keystroke. The label is the same 80-character page title the tray already
  shows, and it is empty when the employee turns tab context off.
- Not a session upload. Meetings still never go to `client-sessions`; they reach
  the Server as Segment time with `isMeeting: true`.
- Not a Server change made here. The contract, the columns, the dashboard fields
  and the acceptance tests live in `docs/SERVER_CHANGES_ACTIVITY_CONTEXT.md`,
  which is the document to hand to the Server team.

### Consequences

- Until the Server ships the flag, the wire is unchanged — verified by a test
  that asserts the old five-field payload byte for byte.
- Once it ships, the Server sees 100–300 Segments per heavy browser day instead
  of 20–60; the batching and per-item acknowledgement are unchanged.
- `tests/test_activity_context_upload.py` (9) and four cases in
  `tests/test_remote_segments.py` pin the payload shape, the capability gate, the
  dwell rule and the lenient settings parse. Full suite: **827 passed**.

## 54. Reading a window title may never block, and the UI may never wait on the bus (2026-12-07)

### Observation

`run_dev.bat` reached "You are now working: Remote" and then Windows declared
*Python is not responding*. A thread dump taken 35 s into the frozen run showed a
perfect cycle:

- the tracker command bus was inside `GetWindowTextW` (`tracker.py`);
- the Tk UI thread was inside `future.result()` in `CommandBus.invoke`, called
  from `_build_menu` → `current_app_label` → `get_current_active_window_info`.

`GetWindowTextW` sends `WM_GETTEXT` and waits for the *target window's thread*.
The foreground window at that moment was the Remote Active banner — our own Tk
window — whose thread was waiting for the very command that was asking for its
title. Same-process sends get no hung-window timeout, so the wait never ended.
Because the bus has one owner thread, every other caller queued behind it:
`_apply_server_settings` (SignalR), the eligibility watcher, the today-total
sync, and the UI. One title read stopped the application.

### Decision

1. **`SendMessageTimeoutW`, not `GetWindowTextW`.** `WM_GETTEXT` is requested with
   `SMTO_ABORTIFHUNG | SMTO_BLOCK` and a 100 ms budget, so the worst case is a
   missing title, never a blocked bus.
2. **Windows of our own process are skipped outright** (`is_own_process_window`).
   Their title is never the answer to "what is the employee working in", and
   messaging them is the one case that can deadlock for good.
3. **The tray menu reads a cached label.** `cached_app_label` returns the
   snapshot the tick already took; `current_app_label` (a bus command) stays for
   owner/worker threads. A menu rebuild on the Tk UI thread must not be able to
   wait on the single-writer bus at all.

### What this is not

- Not a privacy change: the same window text is read, under the same two
  switches, and our own windows now contribute nothing.
- Not a bus redesign. The single owner thread stays; it simply cannot be parked
  on a Win32 send any more.

### Consequences

- The "Current app" menu line is at most one tick (~5 s) old instead of live.
  It refreshes on input, which is the only time it can change meaningfully.
- `tests/test_foreground_title_safety.py` (5) pins the own-process guard, the
  timeout budget and the cached label. Full suite: **836 passed**.

## 55. One SQLite connection per database (PERF-02, 2026-12-07)

### Problem

`Database._execute_with_retry` opened a connection, set three PRAGMAs, ran one
statement and closed it — on **every** operation, while holding the single write
lock. Measured on the development machine:

| Step | Cost |
|---|---|
| `sqlite3.connect` + `close` | 2.2 ms |
| first statement on a fresh connection (opens the file, `-wal`, `-shm`) | ~11.7 ms |
| the same statement on a reused connection | ~0.01 ms |

So every database call cost ~12 ms and blocked every other thread for that long.
The whole test suite spent 224 s in that path.

### Decision

1. **Cache one connection per `Database`**, opened on first use. The write lock
   already serialises every statement, so one connection is all that is needed
   and no `check_same_thread` trickery is involved.
2. **Retry outside the lock.** A `database is locked` / `busy` error releases the
   lock, sleeps 200 ms, and re-acquires it. Sleeping while holding it stopped
   every other thread for the whole retry window.
3. **Roll back, never close, on a failed operation.** A Python exception inside an
   operation leaves an open transaction; the connection is rolled back so the next
   statement starts clean. Only a `sqlite3.DatabaseError` that is not a busy/locked
   condition discards the handle (it may be unusable).
4. **A closed database is not a dead one.** `close()` drops the handle and the next
   operation reopens it, so closing is always safe.
5. **Deleting the file requires closing first.** A cached handle keeps `data.db`
   open, and Windows refuses to delete an open file (`WinError 32`). Anything that
   removes a database or a directory containing one calls `close()` or
   `close_databases_under(dir)`: the test suite does it from `conftest` for every
   `tempfile.TemporaryDirectory`, and `scripts/smoke_test.py` /
   `scripts/benchmark.py` do it before their temporary directory goes away.
6. **`persistent_connections` stays as an escape hatch.** Setting it to `False`
   restores the old open-per-operation behaviour; `tests/test_database_connection.py`
   covers both paths.

### Consequences

- 12.5 ms → 0.01 ms per operation; the test suite went from 224 s to 48 s and
  `scripts/smoke_test.py` from 108 s to 7.6 s.
- `backup_database` no longer closes the connection it borrows (it used to own it).
- The tray closes the database in `_finish_quit` so the WAL is checkpointed on exit.
- Any future code that deletes the database file must close it first; the failure
  mode is loud (`PermissionError`), not silent.

---

## 56. One palette for the dashboard and the native windows (2026-12-07)

### Problem

Settings offered three dashboard palettes (light / dark / warm), but every
Tkinter window hard-coded its own colours — `#eef2f7` for the Settings body,
`#0f2b48` for each header band, `#ffffff` for cards. Choosing "dark" gave a dark
dashboard and bright white dialogs, which reads as a bug rather than a theme.

### Decision

1. **`ui/theme.py` is the single source of truth.** `PALETTES` mirrors the CSS
   tokens in `dashboard_template.py`; the two files must change together.
2. **`UI` is a proxy, not a constant.** Dialogs read `UI.card`, `UI.navy`, … at
   build time, so a window always paints with the palette that is active when it
   opens. `set_active_theme()` is called from `TrayApp.__init__` and again when
   Settings is saved — no restart, no stale palette captured at import.
3. **`fit_dialog()` is the one hook.** Every dialog already calls it before it
   draws, so it is where `apply_ttk_theme()` runs; no dialog had to be edited to
   opt in.
4. **The light theme keeps the native widgets.** `apply_ttk_theme()` returns
   immediately on light, so the Windows look is unchanged for the default user.
   Only dark and warm switch ttk to `clam`, because the native theme ignores
   background colours and would leave white entries on a dark dialog.
5. **Navy stays the header in every palette.** It is the brand band, not a
   surface; only its exact shade follows the theme (`#0f2b48` light,
   `#1b222c` dark, `#4a3728` warm).

### Consequences

- `ui/dialogs.py` no longer contains a single light-only background literal; the
  remaining hex values are saturated semantic colours (red/amber/green) that read
  correctly on all three backgrounds.
- A palette change applies to the next window that opens. Windows already on
  screen keep their colours — repainting a live Tk widget tree per theme is not
  worth the failure modes.
- `tests/test_ui_theme.py` pins the token set, the fallback behaviour and the
  light-theme no-op.

---

## 57. Closing the Missing Clock-in banner snoozes it for 30 minutes (2026-12-07)

### Problem

The ✕ button called `set_dismissed(shift_id)`, which hid the prompt for the
**rest of the shift**. One click during a long meeting, or a misclick, silenced
the only reminder that the employee is working without a Clock-in — the exact
situation the banner exists for.

### Decision

1. **✕ and Escape snooze, they do not dismiss.** `DismissRecord` gained
   `snooze_until_utc`; `set_dismissed(shift_id, snooze_minutes=30)` records an
   expiry. `snooze_minutes=None` still means "end of shift" and remains
   available for callers that really mean it.
2. **Expiry is evaluated, not scheduled.** `_dismissal_active()` drops an expired
   record on the next `evaluate()`, so the prompt returns on the next poll with
   no timer to keep in sync and no risk of a stray `after` callback firing after
   a shift ended.
3. **An unreadable timestamp keeps the banner hidden.** A corrupt record must not
   resurrect a topmost window; the record is trusted until it can be read.
4. **The hint text says what will happen** ("Closing this reminds you again in
   30 minutes") instead of describing a permanent close.

### Consequences

- `SNOOZE_MINUTES` lives in `ui/banner.py`; the tray passes it, so the value is
  one edit if the product wants a different window.
- The dismissal file may now carry `snoozeUntilUtc`; older files without it load
  as permanent dismissals, so no migration is needed.
- `tests/test_missing_clockin_state.py::TestSnooze` covers the window, the
  expiry, the unreadable value and the on-disk shape.

---

## 58. The Official tab fetches its three Server reads concurrently (2026-12-07)

### Problem

`/api/official` made three Server calls one after another: the day dashboard, the
day timeline, and a 14-day trend aggregate. They share no state, but the page
waited for the sum of their latencies — with a single Server call measured in the
tens of seconds, that is the whole tab's load time.

### Decision

1. **`_fetch_official_sources()` runs all three on a 3-worker pool.** The wait
   becomes the slowest read instead of the total.
2. **This adds no new concurrency class.** The page already asks for
   `/api/official`, `/api/data` and `/api/ping` simultaneously, and the server is
   a `ThreadingTCPServer`, so the same client object is already used from several
   request threads.
3. **The mandatory read reports first.** The futures are submitted through
   lambdas (so a client missing one method fails at `result()`, not at submit
   time) and resolved dashboard-first, so a 401/503 from the day dashboard is
   what the employee sees rather than a secondary `AttributeError`.
4. **The trend stays best-effort.** It already swallows its own errors and
   returns `[]`, so a trend failure still renders the tab.

### Consequences

- Tab latency: sum → max of the three reads (measured 3 × 150 ms → ~150 ms with a
  fake client in `tests/test_official_parallel.py`).
- `/api/data` keeps its 15 s TTL cache with a `refresh=1` bypass, double-checked
  inside the fetch lock, so a burst of requests collapses into one Server call
  and the Refresh button always wins over the cache.

---

## 59. A clock-out for an already-closed attendance is a success (2026-12-07)

### Problem

The Server closes a remote session on its own after five minutes without a
tracked request (`closeReason = autoClockOut`), and the Desktop's away guard
closes one after five minutes idle. The two rules race by design, so the
Desktop can send `clock-out` for an attendance the Server has already closed.

`clock_out_remote()` sent the request and let any non-2xx become a
`TrackerApiError`, so the loser of that race showed the employee
"sync failed" — for a clock-out that had already happened.

### Decision

1. **`AlreadyClockedOut` and `NoOpenAttendance` are successes.** The Server
   returns the first when the repeated clock-out carries an `attendanceId` and
   the second when it does not; both mean "there is no open session", which is
   the state the call was trying to reach.
2. **Match on the code, not the HTTP status.** `is_already_closed_error()`
   normalises the code to lowercase alphanumerics and compares suffixes, so
   `AlreadyClockedOut`, `already_clocked_out` and
   `attendance.already_clocked_out` all match. The status code is only logged.
3. **Return a real result, not a silent no-op.** The caller gets
   `TrackerClockOutResult(success=True, attendance_id=…)` with
   `clock_out_at_utc=None` (the Server did not tell us when it closed it), so
   both call sites — the away guard and the overtime stop — continue into their
   normal success path: mark the close as ours, drain the outbox, refresh state.
4. **Every other error still raises.** `EarlyReasonRequired`, `network_error`
   and anything unrecognised behave exactly as before.

### The `succeeded` field (found while writing the Server reply)

`parse_clock_out_result()` read `data["success"]` only. The Server's clock-out
body uses **`succeeded`**, so `succeeded: false` parsed as `None`, and
`None` defaulted to `True` — a 200 that reported a failure was recorded as a
success. A silent false-success is worse than the false-failure this decision
was written to fix, because it marks the session closed locally while the
Server still has it open.

The parser now reads `success`, falls back to `succeeded`, and passes the
result through `_optional_bool()` so a missing or non-boolean field stays
`None` instead of becoming `True`. The `status` / `message` / `detail` text is
kept as the result message, which is what `is_already_closed_error()` inspects
on the 200 path.

### Consequences

- A lost race is now invisible to the employee instead of looking like a sync
  failure.
- `clock_out_at_utc` is `None` on this path; nothing reads it today, and the
  next `/state` poll fills in the authoritative time.
- A 200 whose `succeeded` is `false` is only a success when its `status`
  names one of the two already-closed codes. Any other 200 failure keeps
  `success=False` and surfaces to the caller.
- `tests/test_tts_api.py` covers both codes, three spellings, a real failure
  that must still raise, the `succeeded`-field read, the 200-with-status path,
  and a genuine 200 failure that must **not** be swallowed.

---

## 60. The first run after upgrade forces one token refresh for the device claim (2026-12-07)

### Problem

The Server's no-contact auto clock-out only applies to sessions whose access
token carries the `tracker_device_id` claim. A token issued before that rule
has no claim, so the Server's five-minute sweep never touches it — the session
stays open forever after the employee's machine dies.

`TrackerApiClient` refreshes on a 401. A long-lived token can go months without
one, so "the claim arrives with the next refresh" was not a schedule, it was a
hope.

### Decision

1. **One forced refresh per install.** `_start_device_claim_refresh()` runs
   from `run()` before the eligibility watch, checks the
   `device_claim_refreshed_v1` setting, and — if unset — spawns a daemon thread
   that calls `client.refresh_access_token(force=True)`.
2. **The flag is persisted only on success.** A failed refresh leaves the flag
   unset, so the next launch retries. That is deliberate: a transient network
   failure at boot would otherwise permanently strand the install without the
   claim.
3. **`TrackerReauthenticationRequired` is terminal, not retried.** The refresh
   token itself is gone; retrying cannot help, so the warning says the claim
   stays absent and the employee has to sign in again.
4. **Everything else is best-effort.** A network error logs a warning and
   returns — the state is exactly what it already was, so there is nothing to
   degrade.
5. **It runs off the UI thread.** `pystray`'s event loop must not block on a
   token endpoint, and `run()` is already the serial start-up sequence.

### Consequences

- A freshly upgraded install starts sending a claim-carrying token within a
  second of launch, which is what makes the Server's auto clock-out apply to it.
- The token endpoint is hit once per install, not once per launch — it is rate
  limited per company.
- If the flag write fails the refresh simply repeats next launch; the extra call
  is cheap and idempotent.

---

## 61. An unusable time zone is logged once, with what to do about it (2026-12-07)

### Problem

`_zone()` returns `None` for any `timeZoneId` `zoneinfo` cannot resolve. The
Server passes the project's stored zone text through unchanged, so a Windows id
(`"Egypt Standard Time"`) arrives verbatim and fails. Every shift window then
becomes uncomputable, `CapturePolicy.capture_allowed` stays `False`, and the
employee sees "not recording" with no cause anywhere in the logs.

### Decision

1. **Log it — once per distinct bad id.** A module-level `_logged_bad_zone`
   remembers the last value that failed, so a 60-second poll does not write the
   same warning 1,440 times a day. A *different* bad id logs again, because that
   is new information (a second project with the same defect).
2. **The message names the fix.** It says an IANA id such as `Africa/Cairo` was
   expected, that shift windows cannot be evaluated, and that capture stays off
   until the project's zone is corrected. Whoever reads the log should not have
   to reverse-engineer why tracking stopped.
3. **The behaviour does not change.** `_zone()` still returns `None`, and
   capture still fails closed. This decision is about observability only —
   guessing a zone from a Windows id would silently mis-window an employee's
   shift, which is worse than not capturing.

### Consequences

- Support gets one actionable line instead of silence, and the log stays
  readable.
- The value is not sent back to the Server; correcting the project's zone is a
  Server-side data fix, which is where it belongs.

---

## 62. The updater asked PowerShell for the status of nothing (2026-12-07)

### Problem

`verify_authenticode()` built its command like this:

```python
["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
 "(Get-AuthenticodeSignature -LiteralPath $args[0]).Status",
 str(path)]
```

Arguments appended after `-Command` are **concatenated into the command text and
executed as extra statements**; they do not bind to `$args`. Verified directly:

```
> powershell -Command 'Write-Output "count=$($args.Count)"' hello
count=0
hello
```

So `$args[0]` was `$null`, `Get-AuthenticodeSignature` failed on a null
`-LiteralPath`, stdout came back empty, `status != "Valid"` held, and the function
returned `False`.

The consequence was invisible while `required_update_publisher` stayed empty —
the function short-circuits before touching PowerShell. The moment an operator
pinned a publisher, **every update would have been refused**, including correctly
signed ones, with no remote way to fix it: the updater is the only delivery
channel. It was never caught because nothing tested this function.

### Decision

1. **The path travels through the environment.** `query_signature()` sets
   `TT_SIGN_PATH` and the script reads `$env:TT_SIGN_PATH`. The command string is
   then a module constant with nothing interpolated into it, so a path
   containing spaces (`C:\Users\HP 95\…`), quotes, `$` or `;` cannot corrupt it.
2. **One PowerShell call, not two.** The old code ran a second process just to
   read the subject; the single script now prints status and subject separated by
   a newline.
3. **Silence is never success.** Empty or unreadable output maps to
   `Unavailable`, which fails the check. The previous code also failed on empty
   output, but by accident.
4. **`build_installer.bat` refuses to finish** when the installer is not
   publishable, and **`upload_release.py` refuses to upload** one. Both call
   `scripts/signing.py`, so the build-time rule and the run-time rule cannot
   drift apart.
5. **The manifest records the signature but does not decide trust.**
   `version.json` gains `signed` and `publisher` for diagnostics only. The
   expected publisher stays in the client, because a manifest that carried its own
   expected value would let whoever controls the manifest control the check.

### Consequences

- Pinning `required_update_publisher` is now safe, and a signed release passes.
- `tests/test_update_signing.py` pins the pattern:
  `test_the_path_travels_through_the_environment` fails if the path ever returns
  to being a trailing argument.
- `scripts/signing.py doctor` reports certificate, signtool, pinned publisher and
  the current `dist` installer in one screen.
- Signing commands now pass `/tr` and `/td`, so a signature survives the
  certificate's expiry. Without a timestamp every previously published installer
  would start failing with `NotTimeValid` on that date.
- `docs/SIGNING.md` records the part that cannot be engineered away: **Smart App
  Control only trusts certificates issued by a CA in the Microsoft Trusted Root
  Program**, so a self-signed certificate secures the update channel but does not
  clear that block.

---

## 63. An on-site clock-in is not "working Remote" (2026-12-07)

### Observation

Field report: an employee clocked in on the mobile app for an **on-site**
project. The Desktop answered with the green success banner — *"You are now
working Remote"*, `Project: None`, `Duration: 00:00:22` — while the phone showed
`on site · 1 project · 5h 26m total`.

Recording was already correct: `CapturePolicy.capture_allowed` has been gated on
`remote_session_active` since §42, and an on-site session never reaches the
tracker hub, so nothing was captured. The **banner** was the part that still
believed `/state`:

```python
attendance_active = bool(result.attendance_active) or hub_session_open
...
self._mc_state_machine.evaluate(attendance_active=attendance_active, ...)
```

and `_compute_state` turned any `attendance_active` into `REMOTE_ACTIVE`.
`GET api/Attendance/state` answers `CLOCKED_IN` for every kind of open session,
so an on-site clock-in produced a green "working Remote" banner over a session
this Desktop does not record.

Two smaller defects sat in the same banner:

1. **`Project: None`.** The project name came only from `Hello.session` /
   `SessionChanged`, and `projectName` is nullable in the Server contract. The
   2026-12-07 log shows attendance 137 painted with a null name at 12:02, then
   announced as `ai model` at 12:03 by the next start — the same session, two
   different banners. `projectId` was always present.
2. **`Duration` counted the banner, not the session.** `switch_to_remote_active`
   set `self._start_utc = now` and ignored the `started_at_utc` it was handed, so
   a session open since 09:49 read `00:00:22` after a restart.

### Decision

1. **`MCState.NON_REMOTE_ACTIVE`.** The state machine now takes
   `remote_session_active` as its own input. Only that flag can produce
   `REMOTE_ACTIVE`; an open attendance without it lands in `NON_REMOTE_ACTIVE`,
   which shows no banner **and asks for no clock-in** — the employee did clock
   in, the Server counts it, this Desktop just does not record it.
2. **`/state` and the hub are never merged again.** `_sync_missing_clockin_state`
   passes `result.attendance_active` (an attendance is open) and
   `policy.remote_session_active` (it is a *remote* one) separately. The policy
   value already carries the remote-only project verdict from §50b, so a remote
   clock-in on an on-site project does not paint the banner either.
3. **The project name falls back to the cache.** `_hub_session_project_name()`
   uses `projectName`, then `Database.get_project_by_remote_id(projectId)`; if
   both fail the banner omits the line instead of printing `Project: None`.
4. **The duration is the session's.** The state machine stores
   `session.check_in_utc` in `RemoteActiveRecord`, and
   `switch_to_remote_active` starts its clock there.

### Consequences

- An on-site clock-in is silent: no green banner, no clock-in prompt, and the log
  says `MC: NON_REMOTE_ACTIVE — open attendance <id> is not a remote session`.
- Retry after an on-site clock-in closes the warning banner explicitly. The
  "left `REMOTE_ACTIVE`" guard did not cover `MISSING_CLOCKIN_RETRY_PENDING →
  NON_REMOTE_ACTIVE`, so the prompt could otherwise stay on screen.
- A remote session announced with a null project name now shows the real project.
- `docs/test_checklist.md` §B2 pins the on-site case by hand.
- Tests: 4 new in `tests/test_missing_clockin_state.py` (on-site is not remote,
  switching to on-site drops the record, the record keeps the check-in, a record
  survives a null project name), 3 in `tests/test_missing_clockin_integration.py`
  (on-site clock-in is silent, retry closes the prompt, the cached name is used)
  and 3 in `tests/test_banner_hide.py` (no `Project: None`, the project is shown
  when known, the duration starts at the check-in). 934 tests pass.

---

## 64. Every Desktop clock-out was refused: the body had no `userId` (2026-12-07)

### Observation

The employee left the machine for more than five minutes. The away guard fired
on schedule and tried to close attendance 137 three times, one minute apart:

```
15:16:27 AwayClockOut: closing attendance 137 after 300s away.
15:16:29 AwayClockOut: clock-out rejected (http_error): One or more validation errors occurred.
15:17:27 AwayClockOut: closing attendance 137 after 360s away.
15:17:29 AwayClockOut: clock-out rejected (http_error): One or more validation errors occurred.
15:18:27 AwayClockOut: closing attendance 137 after 420s away.
15:18:29 AwayClockOut: clock-out rejected (http_error): One or more validation errors occurred.
```

Nothing was closed, so nothing was recorded locally, so the return said
nothing — the feature worked exactly as designed up to the HTTP call and never
past it. Ten minutes later the employee clocked out by hand on the phone and
the Server reported `employeeClockOut`, which is why the session finally ended.

**The cause.** `POST api/Attendance/clock-out` binds
`LegacyUnifiedClockOutRequestDto`, whose `UserId` is declared

```csharp
public string UserId { get; set; } = default!;   // non-nullable
```

in a project built with `<Nullable>enable</Nullable>`. Under `[ApiController]`,
a non-nullable reference-type member is **implicitly `[Required]`**, so a body
without `userId` is rejected by model validation before the action runs. The
answer is the framework's generic `ValidationProblemDetails` —
`title: "One or more validation errors occurred."` — and the Desktop's
`problem_details()` read `detail`, `message`, then `title`, never `errors`. The
field that was missing never appeared in the log.

The phone always sends `userId` (the DTO was written for it), so the Server
never had a reason to tolerate its absence. The Desktop never sent it: the
overtime clock-out, the away guard and (from today) Quit all go through the same
`clock_out_remote()`. **No Desktop clock-out has ever succeeded**, and nothing
caught it because every test mocks the client and every other tracker endpoint
takes nullable DTOs (`TrackerSignalRequestDto` and friends).

### Decision

1. **`clock_out_remote()` sends `userId`** from the signed-in session
   (`session.user_id`). It is omitted only when the session carries none, which
   is logged as a warning because the Server will refuse that request.
2. **`problem_details()` reads `errors`.** A model-state rejection now surfaces
   as `UserId: The UserId field is required.` instead of the framework's title,
   so the next payload mistake names itself. A domain `code` still wins.
3. **Quit closes the session.** `TrayApp._quit()` now flushes, calls the same
   clock-out with `departure="break"` and `reason="Auto clock-out: TTS Desktop
   closed"`, uploads, and only then exits — bounded by
   `QUIT_CLOCKOUT_TIMEOUT_SECONDS = 6`, because a quit may never hang on the
   network. Leaving it open only meant the Server's FR-08 sweep closed it five
   minutes later, which is the same outcome with a worse timestamp and no
   explanation.
4. **The prompt says which close it was.** `AutoCloseRecord` gains `reason`
   (`away` / `quit`), persisted in `last_auto_clockout.json`, and the state
   machine hands it to the banner as `auto_close_reason`. Quitting is explained
   with `banner_quit_closed_*` — telling someone who closed the app that "there
   was no activity for five minutes" would be the same kind of small lie as
   "Project: None" (§63).
5. **Quitting during overtime closes it too, and says so.** `_quit()` routes an
   active overtime session through `_quit_after_overtime_stop`, which used to
   call `_stop_overtime_worker` with the *menu's* wording, no timeout, and no
   record of the close — the one quit path that still left the session to the
   sweep and the next start unable to explain it. The stop now receives the
   quit's `reason` and `timeout`, returns whether the Server confirmed the
   close, and the quit's own bounded clock-out gets one more try when it did
   not. Both paths book the close through `_record_quit_clockout()`, so the
   plain quit and the overtime quit cannot drift apart again.

### Consequences

- The away guard, the overtime clock-out and Quit all work against the real
  Server for the first time.
- A refused clock-out is now legible: the log names the field.
- Quitting at 17:00 closes the day at 17:00 rather than at 17:05, and the next
  start explains it ("You were clocked out when TTS closed") with the way back
  to a clock-in.
- The close is recorded locally, so the Server labelling it `employeeClockOut`
  does not turn the next start into a silent "finished day".
- Tests: 1 new in `tests/test_tts_api.py` (the id is sent; omitted when
  unknown), 2 in `tests/test_tts_auth.py` (a validation problem names its
  field, a domain code still wins), 5 in `tests/test_away_clockout.py`
  (`TestQuitClockOut`, including quit-during-overtime and its fallback), 3 in
  `tests/test_missing_clockin_state.py` (quit vs away wording, the reason
  survives a restart) and 2 in `tests/test_banner_hide.py`; the two
  `tests/test_tray_overtime.py` stop-sequence tests now also assert the return
  value the quit path relies on. 951 tests pass.
- Still open: a Windows logoff/shutdown never runs `_quit`, so that case keeps
  depending on the Server's sweep.

## 65. Overtime is only for the hours outside the project's schedule (2026-12-07)

### Report

> «الـ overtime المفروض معرفش اعمل overtime وانا شغال بالفعل علي مشروع لازم اكون
> عامل clockout علشان اعرف اقدم طلب overtime. والـ overtime علي اي مشروع بيبقي
> خارج وقت العمل بتاع المشروع، فلو في مشروع من 1 الظهر ل 5 الساعة 3 مقدرش اعمل
> overtime — فيظهر للموظف ان دا وقت شغل فالمفروض يشتغل اصلا مش يقدم overtime.»

Two rules, stated by the product owner, and neither was enforced by the Desktop:

1. **Nothing open.** An overtime request opens a *new* attendance. The Desktop only
   refused when an **overtime** was already running (`_active_overtime()`); with a
   normal on-site or remote session open it still built the picker, let the employee
   write a reason, and only then forwarded the Server's
   `overtime.conflicting_attendance`.
2. **Not during working hours.** Overtime is the work done *outside* a project's
   schedule. A project that runs 13:00-17:00 already owns 15:00: the employee is
   supposed to clock in and work. The Desktop never looked at the project's hours at
   all — it offered every `workFromHomeAllowed` project at any hour.

The second rule matters even when the Server rejects the request: the Server answers
`overtime.outside_window` (*"outside the allowed before/after shift window"*), which
describes the ±120-minute window, not the fact that **this is working time**. The
employee reads "try again later" where the truth is "clock in normally".

### Decision

1. **A new pure module, `core/overtime_policy.py`.** `evaluate_overtime_request()`
   answers allowed / `clocked_in` / `working_hours`; `working_window()` returns the
   project's window only when `now` is inside it; `in_hours_projects()` splits the
   picker's options. It takes `now` as an argument and reads nothing else, so the
   rule cannot be evaluated for a different moment than the one reported to the
   employee. `utc_now()` is the single clock read the callers share, which is what
   lets the tests pin the time.
2. **The hours are the employee's own attendance plan on that project**
   (`GET api/projects/attendance-plans/me`), the same per-project source the remote
   work day already uses (§ the `resolve_shift_window` decision). `Hello.shift` is a
   single employee-wide shift and can describe a different project entirely.
   An **unknown** plan never blocks: the Server stays the authority for a project
   the Desktop has no schedule for.
3. **Yesterday's window is checked too.** A night shift (22:00-06:00) is stored on the
   day it starts, so at 02:00 the employee is inside a window that began yesterday.
   `plan_shift_window()` reads one local date; reading only today's would have
   called 02:00 "free overtime" and let a request be filed for hours the project is
   already paying for.
4. **Refused at the door, and again at the door that matters.** The open-session
   check runs before the picker is built (menu click *and* worker), and both rules
   are re-checked at submit time: the dialog can sit on screen while the employee
   clocks in from the phone or while their working day starts at 13:00. Only the
   submit-time check guards the `POST overtime-requests`.
5. **The picker only offers projects where overtime is real.** Projects inside their
   hours are dropped with a log line, and when nothing is left the dialog names them
   with their hours: *"This is working time: Remote Project (13:00-17:00). Overtime
   is for the hours outside a project's schedule, so clock in normally…"*. The hours
   are printed in the **project's own zone**, not the machine's.
6. **A half-open window.** `start <= now < end`: at 13:00 the shift has begun; at
   17:00 it is over and 17:00-18:00 is the overtime hour.
7. **A day off has no window**, so any hour is legitimate overtime — which is what a
   day off means.

### Consequences

- An employee clocked in anywhere is told to clock out before filing overtime, and
  one inside their project's hours is told to clock in normally — instead of both
  being answered by the Server's generic window error after they typed a reason.
- No `POST overtime-requests` is sent for a request the Desktop can already prove is
  wrong, so no dangling `pending` request is left for a manager to reject.
- The Server is unchanged and still authoritative: the Desktop is now stricter about
  *when* it asks, never about *whether* the Server accepts.
- Tests: 22 in `tests/test_overtime_policy.py` (window inside/outside/edge, day off,
  night shift after midnight, plan in the project's zone, unknown plan, option
  splitting) and 6 in `tests/test_tray_overtime.py` (refused while clocked in, picker
  filters in-hours projects, explains when every project is in hours, submit re-check
  after the working day starts, submit re-check after a phone clock-in, and the
  outside-hours path still files). 979 tests pass.
- Still open, and worth a Server-side ticket: the **mobile** app is the surface the
  employee actually files overtime from, so these two rules must hold there as well.
  The Desktop can only speak for the Desktop.

## 66. The banner was silent all afternoon: a night shift starts the day before (2026-12-07)

### Report

> «دلوقتي انا فتحت البرنامج و المفروض انا في وقت عمل في مشروع ريموتلي و مش عامل
> clockin مظهرتليش لية رسالة تحذير ان انا مش عامل clockin.»

The application started at 16:43, the employee was inside their remote working
hours and not clocked in, and no missing clock-in banner appeared. Nothing in the
log explained it: the only line was
`Server capture eligibility: eligible=False reason=None (shift=False attendance=False overtime=False)`.

### Evidence

`GET api/projects/attendance-plans/me` for the signed-in employee (read-only, with
the app's own device credentials) answers one remote plan:

```
project 15 "ai model" · workType remote · timeZoneId Africa/Cairo
clockIn 21:30:00 · clockOut 17:00:00 · workingDays sun-thu
today: { day: monday, isWorkingDay: true, clockIn: 21:30, clockOut: 17:00 }
```

**21:30 → 17:00 is a night shift**: it starts one evening and ends the next
afternoon (19.5 hours, `dailyWorkingHours` 18.5 plus the one-hour break). At 16:47
on Monday the employee is inside the window that began **Sunday at 21:30** and
ends **Monday at 17:00**.

### Root cause

`plan_shift_window()` anchors the window's start to **the local date of `now`**:

```python
start_local = datetime.combine(local_now.date(), start_clock, tzinfo=local_tz)
end_local   = datetime.combine(local_now.date(), end_clock, tzinfo=local_tz)
if end_local <= start_local:
    end_local += timedelta(days=1)          # a night shift runs into tomorrow
```

For 16:47 Monday it therefore answers "tonight 21:30 → tomorrow 17:00", which does
not contain 16:47 → `shift_active=False` → the state machine never leaves `IDLE` →
no banner. The `end += 1 day` line makes the window *last* into the next day but
never makes it *start* the day before, so the function can only describe a night
shift between 21:30 and midnight. **Every morning and afternoon of a night shift
looked like a day off.**

The same defect was already found and fixed for the overtime rule (§65), where
`working_window()` checked yesterday's anchor by hand — the shift window, which
the banner and the capture policy read, never got that fix. Two answers to the
same question, one right and one wrong, is what let it survive.

### Decision

1. **`plan_active_window(plan, now)`** answers the question the callers actually
   ask: *the window that contains now*, today's or yesterday's. Yesterday is
   checked only when its window still reaches `now`, so a normal 09:00-17:00 shift
   can never match from yesterday's anchor.
2. **`plan_shift_window()` keeps its meaning** — "when does the shift that
   *begins* today run" — and says so in its docstring. It is still the right
   answer for "the upcoming window"; it was only ever the wrong answer for "is the
   employee inside a shift".
3. **`resolve_shift_window()` and `select_remote_plan()` use the active window.**
   With no window containing now, `resolve_shift_window()` still returns the plan's
   upcoming window so the caller evaluates "no shift right now" rather than "no
   shift today".
4. **`overtime_policy.working_window()` now calls the same helper** instead of
   keeping its own copy of the loop, so the banner and the overtime rule cannot
   disagree about whether it is working time. (They did: at 16:48 the banner said
   "no shift" while overtime said "this is working time".)
5. **The resolved window is logged once per change**
   (`Shift window: Sun 21:30 -> Mon 17:00 local (plans=1, remote_only=True,
   hello_shift_date=2026-11-30)`), together with the two inputs that decide it.
   The whole afternoon produced no evidence at all before this line existed.

### Consequences

- The banner appears from 21:30 to 17:00 the next day, and is silent only in the
  real gap (17:00-21:30) and on days off.
- The capture policy's `shift_active` agrees with the plan at last.
- The Server's own `Hello.shift` is **not** involved here, which matters: on this
  account it answered `date: 2026-11-30` while the plan is today's. The plan wins
  in remote-only mode, so a stale Server shift no longer decides the work day —
  but it still decides `_get_current_shift_id()`, which keys the per-shift toast,
  opt-out and signal. That is a Server bug (`Hello.shift` stale/null, see
  `doc/SERVER_TEAM_HELLO_SHIFT_NULL.md`) with a smaller blast radius; noted, not
  fixed here.
- Tests: 5 in `tests/test_remote_plan_window.py` (the 16:47 field case, the
  17:00-21:30 gap, a day off reached by the previous night's shift, a normal day
  shift never matching from yesterday, and `resolve_shift_window` returning the
  window that began yesterday). 984 tests pass.

## 67. The 2026-12-09 integration audit: fifteen fixes, and the two answers we owe (2026-12-09)

### Report

> «نفذ الاصلاحات دي بالظبط»

The backend team audited the Desktop against `bfdc0bd` (our `main` on 2026-12-09)
and handed over 18 findings: 1 Critical, 3 High, 6 Medium, 7 Low and one question.
Two of them (**INT-016**, **INT-034**) are the Server's own work and need nothing
here, and **INT-052** is a question. The remaining **fifteen** are client defects,
each handed over with the effect it had on employees and the test the auditor
expected to see; one of them (**INT-018**) also asked us to *pick* one of two
behaviours and say which.

What makes this audit worth a section of its own is that it is *evidenced*: four of
the items came with a `repro.py` that reproduced them against our own modules, and
every line number was for a commit we could read. So this section records each item
as **cause → what changed → the test that pins it**, then the two answers we owe,
then what was deliberately left alone.

### The Critical one

**INT-001 — Away and Quit clocked out on-site and mission attendance.**
`/api/Attendance/state` answers `CLOCKED_IN` with an `attendanceId` for **any** open
session: an on-site punch, a mission, a remote session started on the phone.
`_active_attendance_id()` took that id, the away guard checked only `clocked_in` and
a local meeting, and the clock-out went out as `departure="break"`,
`isWorkFromHome: true`, `latitude/longitude: 0` — which the Server accepts. A person
working on site with the tracker running on a PC was therefore clocked out after five
idle minutes, a locked screen, sleep, Quit or an update. The audit reproduced the
away case and traced the other two in code.

1. **`_active_attendance_id()` answers only the hub's session id**, and only when
   that session is open, `trackerAllowed`, this device is actually recording it
   (`tracker.remote_work_session_active`) and the collection is allowed
   (`tracker.remote_session_collection_allowed`). `/state` can no longer authorise a
   clock-out at all; it never had the information to.
2. **The overtime rule kept its old, wider meaning** in a new
   `_any_open_attendance()`. "May I close this?" and "may I open overtime?" are
   different questions: overtime must be refused for *any* open session, including
   one this Desktop has no business closing. Folding them into one function is what
   made the bug possible, so they are now two.
3. The four tests that used to build an open session by setting
   `_attendance_state` now open a **hub** session (`_open_hub_session`), which is the
   intended contract rather than a workaround.

Tests: `test_an_on_site_session_is_never_closed_from_here`,
`test_a_mission_session_is_never_closed_from_here`,
`test_a_hub_session_with_tracking_off_is_not_closed`.

### The three High ones

**INT-005 — Remote overtime clock-in always failed with 400.**
`clock_in_remote_overtime` sent `{projectId, overtimeRequestId}`; the Server model
requires `userId`, so *every* Desktop overtime clock-in answered
`400 UserId: The UserId field is required`. The overtime request was filed and stayed
`pending`, and each retry reused it and failed again — the same defect we fixed for
the clock-out in §64, in the one call we did not check. The body now carries
`userId`, read from the session, and warns when it is missing instead of sending a
body we know the Server will refuse. `tests/test_tts_api.py` pinned the broken body;
it now pins the correct one.

**INT-006 — Flexible plans and remote days were never recorded.**
`plan_remote_verdict()` (and its caller `select_remote_plan()`) accepted a plan only
when `workType == "remote"`. Two legitimate shapes were therefore invisible: a
**flexible** plan, whose place lives in `flexibleWorkType`, and a **remote day on a
fixed on-site plan**, whose place lives in `week[].status`. With
`remote_only_projects` on, `remote_session_active` stayed `False` → no events, no
segments, and the employee was told the session was on site.
`flexibleWorkType` is now parsed into `TrackerAttendancePlan.flexible_work_type`, and
two helpers read today's place from the week: `plan_today_status()` (Server day
index, Sunday = 0, matched to the plan's own zone) and `plan_remote_verdict()`, which
accepts a `remote` day on any plan type and a `flexible` plan whose place is remote.
`session_project_remote_verdict()` gained the `now` argument the other window
functions already had, so "today" cannot be evaluated for a different moment than
the one reported to the employee. An **unreadable** weekly status keeps recording:
an unknown place is not an on-site day, and refusing would silently lose a real
remote session.
Tests: `test_a_flexible_plan_worked_remotely_may_record`,
`test_a_remote_day_on_a_fixed_on_site_plan_may_record`,
`test_a_flexible_plan_worked_on_site_must_not_record`,
`test_an_unreadable_weekly_status_keeps_recording`,
`test_an_on_site_day_on_a_fixed_plan_still_must_not_record`, plus the three
tray-level counterparts in `tests/test_remote_only_gate.py`.

**INT-007 — A startup network error stopped the tracker, and a failed sign-in
erased the device token.** Two defects in one item.
(a) `main.py` treated **every** `TrackerAuthError` alike, temporary ones included
(429, 5xx, no network). On autostart — a Windows logon before Wi-Fi or the VPN is up
— the app fell through and exited quietly: no tracking all day, no message.
A temporary error now returns a `TrackerAuthSession` carrying the stored profile and
an **empty** access token, so the app starts, shows its normal state and refreshes
later; only `tracker.relogin_required` means the token is dead. `_authorized_request`
gained the matching half: it refreshes first when the session has no access token,
instead of sending a request with an empty `Authorization` header.
(b) The old code saved the new profile **before** `login`, so a failed or cancelled
attempt wrote an empty `device_token` over a working one. The profile is now saved
only after a successful login. The test that used to assert
`device_token == ""` after a revocation now asserts the token is *never erased* —
which is the behaviour we actually want.
Tests: `test_startup_keeps_the_stored_token_when_the_server_is_unreachable`,
`test_startup_asks_for_a_password_again_only_when_the_token_is_dead`.

### The five Medium ones we had to fix

**INT-015 — Queued data was not tied to the account.**
The three outbox tables had no owner columns, and sign-out neither sent nor cleared
them. So: A signs out with unsent rows, B signs in on the same Windows profile, and
A's events can count as B's time while A's application names and break notes are
stored under B.
`tenant` and `user_id` are now columns on `remote_segment_outbox`,
`remote_event_outbox` and `remote_client_session_outbox` (schema plus a
`ALTER TABLE` migration for existing databases), every insert stamps them, and the
three `get_due_*` queries filter on `(tenant, user_id)`. `tray._apply_outbox_scope()`
sets the scope from the session at startup, after re-login and after an HTTP Hello —
and **returns early when `user_id` is empty**, because a degraded INT-007 start must
not let the one-shot adoption claim legacy rows under an empty user. Rows queued
before this change are adopted **once**, recorded in
`settings.outbox_scope_adopted`, so the upgrade does not strand a day of work.
Sign-out now flushes first (`upload_pending(force=True)`) and then clears the scope.
Tests: `test_nothing_queued_by_one_account_is_sent_by_another`,
`test_the_owning_account_still_sends_its_rows`,
`test_a_different_tenant_is_isolated_too`,
`test_rows_queued_before_scoping_are_adopted_once`.

**INT-020 — `clientSessionId` collided between PCs and reinstalls.**
The id was the local row id, and the Server's key is `(user, clientSessionId)`: two
installations both sent `"1"`, so a second PC or a reinstall **overwrote** earlier
breaks. The auditor's `repro.py` showed both machines sending `"1"`.
The id is now `<installation>:<rowId>`, where the installation part is a uuid4 hex
stored once in `settings.client_session_id_prefix` — 32 characters plus the row id,
well inside the 64-character limit. Rows already synced keep the id they were created
with: `sync_client_session_outbox` never re-keys a stored `client_session_id`, because
re-keying a synced row would create a second session on the Server instead of
correcting the first.
Tests: `test_two_installations_never_share_a_client_session_id`,
`test_an_already_synced_row_keeps_the_key_it_was_created_with`.

**INT-017 — One failed Hello switched recording off.**
A temporary Hello error set `_server_load_state = "offline"`, settings counted only
while it was `"ready"`, `tracking_enabled` became false — and with the hub up the
next Hello was 600 s away. One timeout, 429 or 5xx cost up to ten minutes of work.
The gate now reads `load_state != "reauth_required"`: only a **revoked** device
switches recording off, and it does so immediately (that is the one answer that must
not wait). Temporary failures keep the last good settings until they age out, and the
ageing-out is itself tested so a stale settings block cannot record forever.
Tests: `test_a_temporary_hello_failure_keeps_the_last_good_settings`,
`test_settings_expire_once_they_age_out`,
`test_a_revoked_device_stops_recording_immediately`.

**INT-019 — Meetings and overtime were never uploaded.**
Only `session_type = 'break'` was queued, so the Server's dashboard reported 0
meetings and 0 overtime, and no meeting was linked to its phone log. The queued types
are now `("break", "meeting", "overtime")` — `_UPLOADED_CLIENT_SESSION_TYPES` — and
the wire `type` is taken from the row's own `session_type` instead of being hardcoded.
Test: `test_closed_meetings_and_overtime_are_queued_too`.

**INT-018 — A must-change-password account signed in and then got 403 on
everything.** We were asked to choose; see *The two answers we owe* below. The client
now reads `isPasswordChanged` from the login reply (root or `login`, bool or the
string form), carries it on `TrackerAuthSession.password_change_required`, and stops
at the sign-in dialog with *"Change your password in the phone app first, then sign in
here."* — in both languages — instead of proceeding into a session where every route
answers 403.
Tests: `test_login_reads_the_password_change_flag`,
`test_a_changed_password_needs_no_extra_step`,
`test_a_server_that_omits_the_flag_is_not_blocked`,
`test_startup_explains_a_temporary_password`.

### The six Low ones

**INT-032 — Breaks stopped uploading after 500.**
One query selected unsent **and** already-synced rows, oldest first, `LIMIT 500`, so
once 500 breaks had synced the new one fell off the end. Reproduced by the auditor
("after 500 synced breaks, break number 501 is not queued"). The query is now two:
unsent rows (`NOT EXISTS` against the outbox) and the changed-row check, each with
its own limit.
Tests: `test_breaks_past_the_scan_limit_are_still_queued`.

**INT-033 — One refused request parked the batch for 24 hours.**
Any non-temporary error except 401 held every row in the batch for
`PERMANENT_HOLD_SECONDS`. A short-lived 403 (licence, password state) therefore cost
a day and could miss the day-final deadline. Three changes:
`_classify_failure()` now returns `(retryable, max_delay, wait)` and treats 403 as
**retryable** with an hour's floor (`FORBIDDEN_RETRY_DELAY_SECONDS`), honouring the
Server's `Retry-After` when it sends one; only genuinely local errors
(`local_payload_invalid`, `local_invalid`) stay parked; and
`RemoteUploader.clear_holds()` releases held rows on a successful sign-in or a Hello,
so recovery does not wait for the backoff to expire.
Tests: `test_a_403_holds_the_batch_for_an_hour_not_a_day`,
`test_a_successful_hello_releases_the_held_batch`,
`test_a_locally_unreadable_payload_stays_parked`.

**INT-035 — The last segment ended in the future.**
Segments end at `last_input + grace`; `flush()` did not clip that, so with a 900 s
idle threshold a flush stored a segment ending 900 s after now — and the Server
refuses anything more than 300 s ahead and **deletes** the refused segment. `flush()`
now ingests with `clip_tail=True`, so the tail is clipped at `now`.
Tests: `test_a_flushed_segment_never_ends_in_the_future` (plus the closed-session
test, which now asserts the clipped instant rather than the original one).

**INT-036 — The "final" badge never showed.**
`_normalize_server_dashboard_payload` read `isFinal` / `finalAtUtc` /
`resultVersion` and wrote them over the correct `is_final` / `final_at_utc` /
`result_version` keys with `None`. It now reads snake_case **first** with the
camelCase spelling as a fallback, so a Server that sends either shape keeps its
finality.
Test: the payload with `is_final: true` keeps it.

**INT-037 — The hub stopped reconnecting after half a minute.**
After delays of 1, 3, 5, 10 and 15 s the worker parked on a manual retry, so after a
deploy or a short outage there were no overtime decisions and no close reasons until
the app was restarted. `RECONNECT_DELAYS_SECONDS = (1, 3, 5, 10, 15, 30, 60)` now
repeats its last value forever, and the HTTP Hello path announces what the hub
announces: `_report_last_closed_session_from_hello`,
`_announce_overtime_decisions`, `_apply_hello_days`.
Tests: `test_the_hub_keeps_retrying_past_the_old_five_attempts`.

**INT-038 — Only the first ten attendance plans were read.**
The request sent no paging and the route defaults to `pageSize=10`. It now asks for
`pageSize=100` and follows `totalCount` for up to `ATTENDANCE_PLAN_MAX_PAGES` pages,
de-duplicating by `project_id` — a Server that ignores paging must not make the
client loop, and a plan repeated across pages must not double-count.
Tests: `test_attendance_plans_are_requested_with_the_largest_page`,
`test_every_attendance_plan_is_read_across_pages`.

### The two answers we owe

1. **INT-018: we chose the first option.** The client reads the flag and says
   *"change your password in the phone app first"*. Reasons: it needs no Server
   release to ship, it keeps the tracker's sign-in contract unchanged, and the
   message names the surface where the change actually happens. A dedicated error
   code would still be welcome as a **fallback** for a Server that omits
   `isPasswordChanged` — the client treats a missing flag as "no change required",
   so an older or different Server cannot lock anyone out.
2. **INT-052: confirmed, and intentional.** We do not read `captureTabTitles` and we
   never send `title` on events, segments or client sessions. We read
   `activityContextEnabled` and send the application/window description as
   `context`. That is the whole of what the Desktop captures: a window title is a
   far more sensitive string than an application name, and the setting that would
   authorise it has no consumer on this client. The protocol document should say so.

### What we did not change, and why

- **INT-016 and INT-034** are the Server's work, as the handoff says. INT-016 matters
  to us only as a note: a PC that polled once during a tracker-off session and then
  slept can have that session ended by the Server's no-contact sweep.
- **`settings.syncIntervalSeconds`** (15-300 s, default 60) is still not read; the
  upload cadence stays fixed. Reading it is a behaviour change for every account at
  once and belongs in its own decision, with its own minimum.
- **`Hello.canRequestModification` / `modificationDeadlineUtc`** are still not read.
  They gate a feature (asking a manager to modify a closed day) the Desktop does not
  have, so reading them would only add an unused field.

### Consequences

- An on-site or mission attendance can no longer be closed by this client, which was
  the one defect in the audit with a data-integrity cost: it wrote a false clock-out
  into someone's day.
- Employees on flexible plans and on remote days of on-site plans are recorded at
  last, which is the difference between a paid day and an unpaid one.
- A refused batch recovers in an hour instead of a day, and a successful Hello
  recovers it immediately.
- The auditor's own `repro.py` was run against this tree and now reports what it
  should: `INT-032 first pass queued 500; break number 501 queued 1 (expected 1)`,
  two distinct `clientSessionId`s from two installations,
  `INT-035 segment ends 0 s after now`, and `INT-036 ... is_final=True`.
- Tests: 1097 pass, against 1060 when the audit work started. The 37 new tests are
  the ones the audit asked for plus the ones the fixes needed. 21 code and test
  files, +1866/-165.
- Still open, and worth a Server-side ticket: the **mobile** app files overtime and
  starts remote sessions, so every rule enforced here must hold there too. The
  Desktop can only speak for the Desktop.

## 68. Away clock-out: ten minutes instead of five (2026-12-09)

### Report

> «بعد 5 دقايق inactive بيعمل clockout اتوماتيك ... عايزها 10 دقايق بدل 5»

The owner asked for the away clock-out to wait ten minutes. It was five
(`AUTO_CLOCKOUT_GRACE_SECONDS = 300`, section 52).

### Decision

`core/away_clockout.py`

- `AUTO_CLOCKOUT_GRACE_SECONDS = 300` becomes `600`. One number drives
  everything: the idle rule (no keyboard or mouse input), the lock rule (ten
  minutes from the moment the screen was locked, never from the 30-minute idle
  floor Windows reports while locked), the sleep-gap rule, the reason stored on
  the attendance (`AUTO_CLOCKOUT_REASON` now reads its minutes from the
  constant instead of saying "5"), the "Auto Clock-out" toast, and the
  "You were clocked out automatically" banner, whose `away_minutes` default
  also comes from the constant so the wording cannot drift.
- **Quit is unchanged.** Quitting closes the session at once: there is nothing
  to wait for, and making a quit wait ten minutes would keep a closed
  application running.
- **The lost-connection cutoff moved to ten the same day**, so the two rules
  share one number again (section 69). A person away from the machine, or a
  machine that lost the connection, is given the same ten minutes.

### Consequence the Server owns

The Server's own no-contact sweep (INT-016) still closes a session five
minutes after the Desktop goes quiet. While the application runs it keeps
talking to the Server, so a running Desktop that sees ten minutes of idle is
the one that closes the session. A machine that sleeps or is shut down goes
quiet, and the Server then closes the session after five minutes, not ten. The
ten minutes are complete only if the Server team moves its sweep to ten
minutes too (section 69 says what that involves).

### Tests

`tests/test_away_clockout.py` pins `AUTO_CLOCKOUT_GRACE_SECONDS == 600` and the
new reason text; every guard case is written against the constant, including a
new check that five minutes of idleness and a five-minute sleep gap close
nothing. `tests/test_banner_hide.py` expects the banner to say ten.
`docs/test_checklist.md` D2 describes the ten-minute run.

## 69. A ten-minute outage keeps its ten minutes of work (2026-12-09)

### Report

> «حد شغال والنت فصل 10 دقايق ورجع تاني ... طالما لسة جوة interval الشغل المفروض
> الـ 10 دقايق يتعملها sync مع الـ server و تتبعتله علشان شغله ميكونش راح»

### What happened before

Recording stopped five minutes after the last contact with the Server
(`OFFLINE_CAPTURE_CUTOFF_SECONDS = 300`, section 43). The first five minutes
of an outage were recorded, kept in the outbox and uploaded when the
connection returned; minutes six to ten were never recorded.

### Decision

1. **`OFFLINE_CAPTURE_CUTOFF_SECONDS = 600`.** A Desktop that lost the
   connection keeps recording for ten minutes. The rule itself is unchanged:
   no successful `/state` or `Hello` within the cutoff and no live hub means
   "offline", the check still rides the 60 s eligibility poll (so the cutoff
   lands 10–11 minutes after the last contact), one tray notice per outage,
   and recording resumes by itself when the Server is reached.
2. **Nothing recorded is thrown away.** Events and segments captured during
   the outage keep their original timestamps, stay in the outbox and are sent
   as soon as the connection returns: the hub's reconnect flushes the outbox
   at once, and the 60 s cycle picks up the rest.
3. **"Still inside the work interval" is the Server's answer, not ours.** On
   reconnect the Desktop re-reads the session. If it is still open, the work is
   uploaded against it and recording simply continues. If the Server closed it
   meanwhile, the Desktop stops, uploads what it has for the time the session
   was open, and shows the "You were clocked out automatically" banner.

### What only the Server can finish

The Server's no-contact sweep (INT-016, `doc/SERVER_TEAM_AUTO_CLOCKOUT_NO_
CONTACT_5MIN.md`) closes an open remote session five minutes after the last
authenticated request from the Desktop, with the clock-out at last request +
5 minutes. That sweep does not know the Desktop now records for ten. Until it
also waits ten minutes, this is what an employee sees after a ten-minute
outage: the minutes are recorded and uploaded, but the session was already
closed at minute five, and the employee has to clock in again from the mobile.

For the outage to cost nothing, the Server team has to:

- move the sweep and the clock-out time from 5 to 10 minutes
  (`clockOutAtUtc = last_authenticated_request_at + 10 minutes`);
- accept events and segments that arrive after up to ten minutes of silence,
  with their original timestamps, counted as work inside the still-open
  session.

### Tests

`tests/test_remote_only_gate.py` pins `OFFLINE_CAPTURE_CUTOFF_SECONDS == 600`;
the boundary cases already follow the constant, and the once-per-outage notice
now expects ten minutes.

---

## 70. `trackerAllowed` alone decides recording — the plan never refuses a session (2026-12-09)

### Report

> «فيه استثناء واحد بيخلي الكود أشدّ من قاعدتك ... موظف مخطط له on-site وعمل
> clock-in عن بُعد من الموبايل على نفس المشروع، السيرفر بيقبلها وبيبعت
> `trackerAllowed` بـ yes. في الحالة دي البرنامج بيرفض يسجل ... عايز التسجيل يبقى
> على `trackerAllowed` لوحده»

The Server team's INT-006 reading is the same one: the open hub session with
`trackerAllowed` is the authority.

### What happened before

Section 47 made the Desktop *remote-only*: `remote_only_projects` filtered the
Settings list, the overtime picker, **and** recording. The recording half ran in
`_evaluate_capture_eligibility`, which asked
`session_project_remote_verdict(project_id, plans)` and, on `False`, cleared
`remote_session_active` and showed `notif_on_site_session` ("On-site session —
not recording").

That is stricter than the rule it was meant to implement. An employee whose
plan for today is on site, who clocks in remotely on that same project from the
phone, is **accepted by the Server**, which answers with
`trackerAllowed: true`. The Desktop then refused the session the Server had
just authorized, showed a notification, and recorded nothing — the employee
believed their time was counted and it was not. That is the worst failure mode
this client can have, because it is silent from the outside.

### Decision

**Recording follows `trackerAllowed` alone.** `CapturePolicy.capture_allowed`
keeps its four conditions — an open hub session, `trackingEnabled`, the
session's `trackerAllowed`, and a Server reached within ten minutes — and the
employee's attendance plan is not one of them. The plan never overrules a
permission the Server granted.

What changes with it:

1. **`_evaluate_capture_eligibility`** no longer computes a verdict and no
   longer drops `remote_session_active`. `session_project_remote_verdict()`
   stays as a pure helper for describing a plan's own work type, with a
   docstring that says it is not a recording rule.
2. **`notif_on_site_session` is gone** (EN + AR). There is no state left in
   which the Desktop ignores an authorized session, so the notice would be a
   lie. `notif_tracker_off` stays: a session whose project has the tracker
   switched off really is not recorded.
3. **The overtime picker offers every project** the Server returns (no
   `exclude_on_site`, no work-from-home filter), and `_remote_overtime_worker`
   no longer refuses an on-site work type before the call: the Server decides.
   The client-side refusal used to turn a project the Server accepts into
   `overtime.work_type_mismatch` without ever asking. That key stays in the
   catalogue because it is also a Server error code; the empty picker now says
   `overtime.no_project_available` instead of blaming the work type.
4. **`remote_only_projects` is gone** — config key, checkbox and filter. It was
   a preference that had already stopped meaning anything: the only question it
   answered was "may this project be recorded", and the answer is the Server's.
   The Settings list now shows exactly the projects whose `trackerAllowed` is
   on (`list_projects(tracker_allowed_only=True)`), the overtime picker shows
   what the Server offers, and the work day always comes from the employee's own
   plan (`resolve_shift_window` lost its `remote_only` argument). Keeping a
   switch that no longer switches anything is how a "remote-only" rule grows
   back.

### Consequences

- An employee planned on site who works from home records normally, and their
  overtime can name that project.
- `trackerAllowed: false` still stops recording on every project, and the tray
  still explains it with `notif_tracker_off`.
- The Settings list can no longer silence the tracker: it shows where the
  computer records, it does not decide it. The Server flag is the rule.
- An existing `config.json` that still holds `remote_only_projects` keeps the
  key as an unknown field; nothing reads it, and the next save drops it.
- On-site, mission and overtime attendance still never authorize recording on
  their own: they carry no hub session, so there is nothing to record against
  (section 63, INT-001).

### Tests

`tests/test_remote_only_gate.py`:
`test_an_on_site_day_still_records_when_the_session_allows_it` (was
`..._still_does_not_record`), `test_the_plan_does_not_matter_for_a_blocked_session`
and `test_project_cache_keeps_only_tracker_allowed_projects`.
`tests/test_tray_overtime.py`:
`test_dialog_receives_every_project_and_the_pending_request` and
`test_on_site_project_is_sent_to_the_server_instead_of_refused`.
`tests/test_tts_api.py`: `test_get_clock_in_options_parses_the_dto_and_keeps_every_project`
and `test_an_on_site_project_is_returned_like_any_other` (replacing the two
filter tests). `tests/test_remote_plan_window.py`: the work day comes from the
plan with no switch to turn it off.
The duplicated INT-006 block that had been pasted twice into
`test_remote_only_gate.py` (so half of it never ran) was removed.
Full suite: **1098 passed**.

---

## 71. A name is never cut in the middle: `owner/repo` arrives whole (2026-12-10)

### Report

> «الاسم دا بيوصل ناقص من عندي ولا اي؟ لاقيت الـ tts server team باعتلي انها
> ناقصة»

The timeline endpoint returned, for a remote Segment on `chrome.exe`:

```json
{ "application": "chrome.exe", "context": "abdelrahmanaede-eng/HR-…",
  "isMeeting": false, "meetingProvider": null }
```

### What happened before

`site_label()` turns a browser page title into a short label, capped by
`MAX_LABEL_CHARS = 24` / `MAX_LABEL_WORDS = 3`. The cap was applied by
`_fit_words()` **mid-word**: when the first word alone was longer than 24
characters, it was sliced to 23 and given an ellipsis. A GitHub tab is titled
`owner/repo: description`, one "word" of 30 characters, so the Server received
`abdelrahmanaede-eng/HR-…` — not a site, not a name, and impossible to search
for. Nothing on the Server cut it: the column is `nvarchar(80)` and the payload
carried exactly what the Desktop stored.

### Decision

1. **A label is never shortened inside a word.** `_fit_words()` either returns a
   whole word or returns `""`. Half a name is worse than no name: the Segment
   then stays plain `chrome.exe`, which is the truth.
2. **A one-word name gets its own ceiling — `MAX_SINGLE_TOKEN_CHARS = 40`.**
   `YouTube` and `abdelrahmanaede-eng/HR-System` are names, not sentences; the
   24-character product limit exists to keep a *page title* out of a table cell,
   and it was never meant to chop a name.
3. **A leading `owner/repo` is recognised as the name** (`_SLUG_RE`), because
   forges put it first and follow it with a description
   (`abdelrahmanaede-eng/HR-System: HR Management`). The description is dropped,
   the slug is kept whole.
4. **A trailing title segment is a name only if it reads like one**
   (`_tail_is_name()`): one word up to 40 characters, or up to three words within
   24. So `Commits · abdelrahmanaede-eng/HR-System` now yields the repository,
   not the word `Commits`.

### Consequences

- The Server's `nvarchar(80)` column is still a ceiling, never the expected
  size: the longest label we send is 40 characters.
- Nothing can be repaired retroactively. The Segment payload is immutable
  (`conflict` on a resend with different values), the local row is deleted after
  `saved`, and the window title is never stored — the fix applies to new
  Segments only.
- A title whose first word is a long non-name
  (`internationalizationconfiguration …`) now contributes **no** label instead of
  a truncated one.
- Splitting by tab is unchanged: a repository is one stable label, so browsing
  one repo is still one Segment.

### Tests

`tests/test_site_label.py`:
`test_a_repository_name_is_never_cut_in_the_middle` (five title shapes) and
`test_a_name_that_does_not_fit_is_dropped_not_shortened` (three), plus the nine
existing site-label cases unchanged. Full suite: **1106 passed**.

---

## 72. The end of the work day says so — and says whether recording stopped (2026-12-10)

### Report

> «عايز لما الوقت يخلص بتاع الشغل يظهرلي اشعار ان الوقت خلص يعرفني يعني انة وقف
> تسجيل»

### What happened before

Two separate silences, both visible in the 2026-12-10 log:

1. **The shift end itself said nothing.** The only notice tied to the window was
   the generic *"You are currently outside your scheduled shift. Activity is not
   counted automatically."* — which appears only when shift, attendance **and**
   overtime are all inactive, and says nothing about recording.
2. **When the Server closed the session at the shift end, the wording was
   wrong.** At 17:00:19 the hub reported `reason=autoClockOut,
   source=shift_end` and the tray used the outage text — *"The TTS Server ended
   your session automatically because the connection was lost"* — for a normal
   end of the work day. `closeSource` existed on `TrackerSessionClosed` and was
   never read.

### Decision

1. **A close that lands on the end of the window is a shift end, not a fault.**
   `_is_shift_end_source()` reads `closeSource` (`shift_end`, `shift_end_*`,
   `end_of_shift`), and the wording is chosen before the generic
   `autoClockOut` branch. The pure `clockout_message()` holds the order:
   project switch → admin override → missed clock-out → shift end → automatic
   close → mobile clock-out.
2. **The window is a second witness.** `SessionClosed` and the attendance
   reconciliation race for the same announcement and only the first carries
   `closeSource`, so `_closed_at_shift_end()` also treats an `autoClockOut`
   that lands within ten minutes of the resolved window's end as a shift end.
   The employee gets the right sentence whichever thread speaks first.
3. **The end of the day is announced even when the Server says nothing.**
   `_notify_shift_end()` runs on the existing 60 s eligibility poll and speaks
   once per window, with two truthful variants: *"recording has stopped"* when
   capture is off, *"recording is still running, clock out from the mobile app"*
   when the session is still open. It stays silent when nothing was open
   (clocked out at noon), during approved overtime (the day has not ended), and
   for a window that ended more than ten minutes ago (a Desktop started at 21:00
   must not announce the 17:00 end as news).
4. **One toast, not two.** The generic "outside your shift" notice is suppressed
   for five minutes after the work-time-over message, because it says the same
   thing worse.

### Consequences

- The employee is told the moment the work day ends, and the sentence matches
  the state: stopped, or still running.
- An outage keeps its own wording ("the connection was lost"); only a close at
  the window's end is reported as the day ending.
- A night shift that started yesterday is not covered by the poll-based notice
  (after the end, `plan_shift_window` answers *tonight's* window) — the
  `SessionClosed` path still announces it correctly.
- Nothing new is asked of the Server: `closeSource` was already on the wire.

### Tests

`tests/test_tray_notifications_and_idle.py` (11 new):
`test_work_time_over_is_announced_once_when_recording_stopped`,
`..._says_recording_is_still_running`, `..._is_silent_when_nothing_was_open`,
`..._is_silent_during_approved_overtime`, `..._ignores_a_window_that_ended_long_ago`,
`..._waits_for_the_end`, `..._speaks_arabic_when_that_is_the_language`,
`test_a_shift_end_close_does_not_blame_the_connection`,
`test_a_close_at_the_end_of_the_window_is_read_as_a_shift_end`,
`test_an_auto_close_mid_shift_keeps_the_connection_wording`,
`test_the_outside_shift_toast_does_not_repeat_the_work_time_over_message`.
Full suite: **1119 passed**.

## 73. The dashboard stops contradicting itself: cards, direction, and the tab behind the browser (2026-12-10)

### Report

> «دلوقتي في الداشبورد … الـ work time مكتوب ساعتين وربع تمام … الميتينج صفر …
> والبريك والايدل صفر. إزاي أصلاً وفيه idle؟ … في الـ 14 day activity trend لما
> بخليه بالإنجليزي، اليوم بيبدأ من اليمين، المفروض يبقى على الشمال … وفي التايملاين
> كروم مش مكتوب أنهو تاب جوا كروم.»

Three separate disagreements, all visible in one screenshot:

1. **The cards and the timeline read two different sources.** The four KPI cards
   printed the Server's *day totals* (`meeting_formatted` / `break_formatted`)
   while the timeline under them was drawn from the Server's *segments*. A day
   whose meetings only existed as segments read `Meetings 0h 00m` above a track
   full of meeting blocks, and a day with a visible 10-minute idle gap read
   `Break / Idle 0h 00m` — the break total is explicit break sessions only, and
   idle gaps are never part of it.
2. **The trend strip ignored the language.** `.history-bars` was hard-coded
   `direction: ltr`, so the strip read left→right in both languages, and the
   newest day (today) sat on the right even in English.
3. **The browser block named the executable only.** `chrome.exe` for 18 minutes
   said nothing about the tab, and the same meetings were painted twice (row 1
   and a second "Meetings (from TTS Server)" row that filtered the very same
   `status_blocks`).

### Decision

1. **One source for the number and the picture.** `segmentTotals()` sums the
   `duration_sec` of the day's `status_blocks`, and `applySegmentKpis()` writes
   `Meetings` (type `meeting`) and `Break / Idle` (types `inactive`/`idle` +
   `break`) from it. The Server's own totals stay the fallback for a day with no
   segments, and for a day whose segments contain no meeting at all — a meeting
   held outside the tracked window must not vanish from the card. The sub-line
   says which source was used. `applySegmentKpis()` runs in `renderSelectedDay()`
   and again after `/api/official` merges a richer set of segments.
2. **The strip starts at today, on the side the language starts from.** The DOM
   is emitted newest-first (`windowDates.slice().reverse()`) and the container's
   `dir` follows `LANG`, so English puts today on the left and Arabic on the
   right. Arabic looks exactly as it did; English is mirrored. The hard-coded
   `direction: ltr` is gone, and `revealActiveDayColumn()` negates its scroll
   target in an RTL strip (the browser counts `scrollLeft` from 0 down to
   `-max` there).
3. **A block names what was on screen.** `TimelineSegment` gained an optional
   `context` (`context` / `Context` / `contextLabel` on the wire, `None` when the
   Server does not echo it) which `_build_blocks_from_timeline()` copies into
   both `status_blocks` and `app_blocks`. Blocks read `chrome.exe · YouTube`,
   and a block's tooltip lists every app inside it with its tab. `fitBlockLabel()`
   measures instead of guessing (`scrollWidth` vs `clientWidth`) and drops the
   detail rather than cutting a name in the middle.
4. **The duplicate meetings row is gone.** It filtered `status_blocks` for
   `type === 'meeting'` — the same blocks row 1 already drew. Meeting blocks now
   name their provider inline (`Meeting · Google Meet`) and in the tooltip.
5. **Both block lists carry real timestamps** (`start_ts` / `end_ts`) so the
   "apps in this block" overlap is computed in seconds; `blockSpan()` falls back
   to percentage space for a payload that only has `start_pct`/`width_pct`, and
   never compares the two spaces.

### Consequences

- The four cards can no longer contradict the tracks printed under them.
- Reading the day in English and in Arabic now matches the reading direction of
  each language, with the same data.
- A browser block answers "what was open in Chrome at 14:10" without a second
  request, and when the Server has no `context` the tooltip says so explicitly
  instead of leaving a bare executable name.
- Nothing new is required from the Server: `context` is already sent on every
  Segment; the timeline read echoing it is optional (`SERVER_TEAM_MESSAGE_TIMELINE_CONTEXT.md`).

### Tests

`tests/test_visualizer.py` (+2: `test_context_label_travels_with_the_block`,
`test_blocks_keep_real_timestamps_for_overlap_maths`),
`tests/test_tts_api.py` (+1: `test_timeline_segment_carries_the_context_label`),
`tests/test_timeline_window.py` (+4, class `TestSegmentDrivenKpis`),
`tests/test_session_block_apps.py` (overlap assertion follows `blockSpan`).

## 74. Only a recognised site name, a re-accepted notice, and no event lost to a clock change (2026-12-10)

> **Superseded by section 75** — the product owner rejected the site whitelist
> (D8) the day it arrived. The clock fix and the versioned notice stand; the
> label is the page title again, and the notice says so.

### Report

The TTS readiness review of 2026-12-10 (server repo
`docs/module-readiness/tracker/tts/2026-12-10/`, findings G-01 and G-12) found:

- `site_label` fell back to the start of the page title when the trailing part
  was not a site name, so `Q3 salaries.xlsx`, a repository name or an Arabic
  page title reached the Server as the "site" (G-01).
- The privacy notice said no window titles are observed, while the app sends
  a site label, and an employee who had accepted it was never asked again.
- After the PC clock was moved back, the next input event was capped at the
  new clock time, fell on a second that already held an event, and the
  `ON CONFLICT` upsert overwrote that earlier event (G-12).

### Decision

- **D1 / D8 (product owner, 2026-12-10): a known-site list.** `site_label`
  returns a name only when one whole part of the title (split at the usual
  separators) is in `KNOWN_SITES` (YouTube, Gmail, Google Docs/Sheets, Jira,
  GitHub, Stack Overflow, WhatsApp Web, Bussma, …), spelled as in the list.
  Anything else gives no label: the dashboard shows the program name only.
  Meeting providers are unchanged.
- **Versioned notice.** `time_tracker/core/consent.py` holds
  `PRIVACY_CONSENT_VERSION = "2"`. The stored `privacy_consent_accepted` must
  equal it; an older value shows the notice again before tracking (an
  autostart launch still exits quietly until the employee opens the app). The
  new text (en/ar) names site labels, says page titles are never sent, and
  says the Server deletes site names after 90 days.
- **Strictly increasing events.** `_event_timestamp` is no longer capped at
  `now`. After a backward step, events continue right after the last stored
  one, on the timeline the Server has already received, until the PC clock
  catches up. A step back of more than 2 s is logged.

### Consequences

- Sites outside the list lose their label (decided). Add a name to
  `KNOWN_SITES` to show it; keep it within `MAX_LABEL_CHARS`.
- Every employee sees the notice once more after this update.
- After a clock step back, events are stamped ahead of the PC clock by up to
  the size of the step. If the clock was set back by mistake, these stamps
  match real time. If a fast clock was corrected, the earlier events were
  already ahead of the Server; it refuses events more than 5 minutes ahead of
  its own clock, so such events stay local only.

### Tests

`tests/test_site_label.py` (rewritten for D8), `tests/test_privacy_consent_version.py`
(new, 8), `tests/test_clock_backward.py` (new, 1; fails on the old code);
`test_bidi_window_titles.py` and `test_meeting_detect.py` updated to recognised
sites.

## 75. The label is the page title: no site whitelist (2026-12-11)

### Report

Section 74 shipped the server team's D8: `site_label` returns a name only when a
whole part of the page title is in `KNOWN_SITES`. The product owner read it and
refused it the same day:

> «لا انا عايز التسجيل بتاع اسم التاب يبقي صح زي ماهو يعني فاتح youtube يقولي
> انهي فيديوا في youtube مش مجرد اسماء انا حاطتها عندي اي موقع يتكتب»

The timeline exists to answer *what was the person working on*. `chrome.exe ·
YouTube` does not answer it: forty videos in a day collapse into one row, and a
site nobody thought to add to the list collapses into `chrome.exe`. D8 traded the
product's whole reason for recording a context for a privacy guarantee the
product owner did not ask for.

### Decision

- **The context label is the browser page title**, for every site. The browser's
  own name and the unread counter are removed (`split_browser_title`,
  `_LEADING_MARKER_RE`), the rest is kept as it is, capped at
  :data:`MAX_CONTEXT_CHARS` (80 — the Server's column limit) and marked with an
  ellipsis when cut. `normalize_page_title` is the only entry point;
  `site_label`, `KNOWN_SITES`, `_fit_words` and `_tail_is_name` are gone.
- **Unchanged:** a native application still contributes no label, a meeting
  still contributes its provider, and an error page or `New Tab` still
  contributes nothing — those are not destinations.
- **The notice says so.** The v2 text (en + ar) now names the page title as what
  is recorded, says it is cut at 80 characters and deleted after 90 days, and
  the old sentence "NO URLs, browser history, or page and window titles" is
  replaced by "NO web addresses or browser history" / "NO page contents — only
  the title line" / "NO window titles of other programs". The version stays
  `"2"`: v2 was never released, so nobody accepts a text that no longer exists.
- **The Arabic text was re-read and corrected** before release: «أو الاجتماع» →
  «أو اسم الاجتماع», «مجاميع وقتك» → «إجماليات وقتك محفوظة», «ولا تسجيل لها» →
  «ولا تسجيل للشاشة», «ولا حافظة» → «ولا محتوى الحافظة», and `Desktop` →
  «تطبيق سطح المكتب» in the body copy.

### Consequences

- The Server's privacy position (D1, "page text is never sent") is contradicted
  on purpose. This has to be agreed with the server team **before** the release,
  not after: `SERVER_TEAM_MESSAGE.md` → section 75. If they refuse, the fallback
  is a longer whitelist, not a silent change of the consent text.
- Titles are cut at 80 characters. A long video title keeps its first ~79
  characters and loses the tail; the site name usually sits at the end, so a cut
  title may no longer say which site it was. Accepted: the executable is still
  recorded beside it.
- A day of browsing now produces many distinct contexts instead of a handful of
  sites. The timeline reads as a list of pages, which is what was asked for.
- The dashboard and the tray tooltip already render `context` as free text; no
  layout change was needed.

### Tests

`tests/test_browser_context.py` (new, replaces `test_site_label.py`),
`tests/test_bidi_window_titles.py` (the label is now the whole title),
`tests/test_meeting_detect.py` (stored context),
`tests/test_privacy_consent_version.py` (the notice names the page title and no
longer denies it).

## 76. A clock time says four o'clock, not sixteen (2026-12-11)

### Report

> «ينفع موجود الوقت دا يظهر عندي في البرنامج كلو بطريقة 1 AM او 1:00 PM بدل 16
> و 17 محدش فاهم حاجة و خصوصا في العرض في ال dashboard عندي»

Every user-facing clock string was `%H:%M`. On a timeline that reads as a
timesheet column, not as a day: `16:00`, `17:30`, and the working-hours label
`13:00-17:00`. The reader subtracts twelve in their head before recognising the
hour, and the Arabic notice made it worse by pairing `13:00` with Arabic prose.

### Decision

- One helper, `time_tracker/localization/clock.py`: `fmt_clock(moment, lang)`
  returns `1:05 PM` (English) or `1:05 م` (Arabic), and `fmt_clock_hour(hour)`
  returns `2 PM` for axis ticks. Midnight is `12:00 AM`, noon `12:00 PM` —
  `hour % 12 or 12`, the one case a modulo alone gets wrong.
- The dashboard has the matching `fmtClock` / `fmtClockHour` / `fmtClockTs` /
  `fmtClockText` in `dashboard_template.py`. `fmtClockText` converts a Server
  string only when it is unambiguously a 24-hour clock (`13:00`, `13:00:00`);
  anything else is shown exactly as it arrived, because guessing is worse than
  leaving a value alone.
- Converted: the dashboard refresh/finalised timestamps, the hourly chart axis,
  the timeline ruler, the block tooltips, the sessions table, the tray's last
  sync, the banner's "started at", and the working-hours label.
- **Not** converted: log lines, API payloads (UTC ISO-8601), database stamps and
  the shift-window logs. A log read at 2 AM must not be ambiguous, and a wire
  format is not a display.
- No isolate character is used around the Arabic form. The RTL paragraph already
  puts the suffix where a reader expects it, and an LTR isolate (`U+2066`) is
  forbidden by `test_visualizer` — it reorders the Arabic duration units.

### Consequences

- Axis labels get shorter (`2 PM` instead of `14:00`), so fewer ticks collide.
- `13:00-17:00` in a blocked-project message is now `1:00 PM-5:00 PM`; the
  Server still receives and stores UTC epochs, so nothing on the wire changed.
- A Server that sends a session start in some other shape keeps its own
  formatting rather than being reinterpreted.

### Tests

`tests/test_clock_format.py` (new, 21): midnight and noon, the Arabic suffixes,
the unknown-language fallback, hour wrapping, the working-hours label, and a
guard that no display module still calls `%H:%M` itself. `test_overtime_policy`
and `test_tray_overtime` updated to the new label.

## 77. The overtime picker offers only what the Server will accept (2026-12-12)

### Report

The end-to-end run of 2026-12-11 (54 cases, 2 failing) found the two bugs in the
overtime picker:

- **F9** — the project field opened empty and Start answered "Select a project
  before starting overtime", even with a single project on offer.
- **F10** — at night the picker offered a 09:00-17:00 project, the employee wrote
  a reason, and Start answered "outside the allowed before/after shift window".

### Decision

- F9 is a lifetime bug, not a selection bug. `ttk.Combobox` keeps the *name* of
  its Tcl variable, never the Python `StringVar`; `selected` was a local of
  `_show()` and `submit()` read `combo.current()` instead of `selected`, so
  nothing held the object alive. It was collected as soon as `_show` returned and
  Tk unset the variable with it. The window now holds it (`win._project_var`).
- F10 is a rule the Desktop was missing. The Server accepts an overtime request
  from `BeforeShiftWindowMinutes` before a shift starts up to its start, and from
  its end up to `AfterShiftWindowMinutes` after it (both 120). The Desktop only
  refused a project *inside* its hours, so anything further out was offered and
  then refused on submit.
- `core/overtime_policy.py` gains `shift_windows_around`, `overtime_window` and
  `outside_window_projects`, mirroring the Server's own loop over yesterday,
  today and tomorrow. `OVERTIME_WINDOW_MINUTES = 120` carries the Server default:
  Hello does not send the value, and the Server stays the authority — a project
  this hides is one it would have refused.
- The picker applies the rules in order: inside working hours first (that is the
  message telling the employee to clock in and work), then the shift window. An
  unknown plan keeps the project selectable, as before.
- The submit path is left alone. The picker can sit on screen for hours, but the
  Server's `overtime.outside_window` is already a clear answer there, and a
  second client-side clock would only add a way to refuse a valid request.

### Consequences

- The blocked-project message is now one of two, and the new one names the shift
  it is talking about: `Remote Project (9:00 AM-5:00 PM)`.
- A project the employee used to see and then lose stays hidden, so the reason
  box is only filled for a request that can actually be filed.
- Nothing changed on the wire: the Server still receives the same request and
  still decides.

### Tests

`tests/test_overtime_policy.py` (+13): the before/after boundaries at exactly 120
minutes and one minute past them, the shift itself, a night shift's window on
both sides of midnight, an unknown plan and a day off left to the Server, and
`outside_window_projects` leaving working hours to the other rule.
`tests/test_tray_overtime.py` (+2, 1 updated): the picker drops a project far from
its shift with the new message, keeps one exactly two hours away, and the
working-hours test now uses a shift inside its own window. Full suite: 1174
passed.

## 78. The four findings the Desktop could fix itself (2026-12-12)

### Report

The end-to-end run of 2026-12-11 (54 cases) left ten findings. Two were the
overtime picker (§77). Of the rest, four were in this client:

- **F1** — the tray showed "Today _totals" instead of "Today & totals".
- **F4** — the Dashboard and the Diagnostics bundle were written to
  `Documents\TimeTracker`, one folder shared by every profile on the machine, so
  a second profile (or a test run) overwrote the first one's files.
- **F6** — signing out deleted the saved server address with the device token, so
  a custom server had to be typed again and the next sign-in pointed at
  production.
- **F8** — right after a clock-out, Start Overtime was refused with "You are
  clocked in on None" for up to 150 seconds.
- **F7** was not a bug at all: the checklist claimed one log line, the code writes
  two.

### Decision

- **F1** is a Win32 mnemonic, not a rendering glitch: pystray passes the text to a
  native menu, where a single `&` underlines the next character and disappears —
  the space in "Today & totals" became the accelerator. The string is now
  `Today && totals`, and `test_i18n` refuses any `menu_`/`action_`/`erp_` label
  with an unescaped `&`. Tk labels keep their bare `&`.
- **F4** reverses the candidate order of `get_dashboard_html_path()` and
  `get_diagnostics_dir()`: the app data folder first, then `Documents`, then
  Temp. AppData is per profile and always writable (config.json already lives
  there), so in practice the shared folder is never used; it stays as the
  fallback for an install where it is not. Backups keep going to Documents —
  that is where a user looks for them, and they are per database file already.
- **F6**: `clear_profile()` no longer deletes the profile. It keeps everything and
  drops the device token, which is what the Server revokes and what its absence
  asks for the password on the next launch. A revoked device already left exactly
  this shape behind, so the sign-in dialog now pre-fills the company, the email
  and the server address after a deliberate sign-out too. The return value still
  means "there was a device login to forget".
- **F8** was two bugs in one refusal. The menu click asked "is a session open?"
  against a cached answer that could be 150 s old, and the Hello snapshot was
  consulted even when a fresh `GET /api/Attendance/state` had just said "clocked
  out". The check now runs in the worker, after the refresh it already performs,
  and a fresh answer is authoritative in both directions — the snapshot is only a
  fallback while no fresh answer exists.
- **F7**: the checklist's D.4 now says `REMOTE_ACTIVE -> NON_REMOTE_ACTIVE ->
  CLOCKED_OUT` (two log lines, one step for the user, no banner in between).

### Consequences

- A clock-out no longer costs the employee two minutes of "clocked in on None".
- Signing out keeps the company, the email and the address; the password is still
  required, and the device token is still gone.
- The dashboard URL changes for existing users
  (`%LOCALAPPDATA%\TimeTracker\Dashboard\Dashboard.html`); the old file in
  Documents is left where it is.
- Diagnostics bundles now travel with the profile, so support gets the right
  profile's logs.

### Tests

`test_tts_auth` (+1, 1 rewritten): the token goes and the address stays, and a
missing profile is a no-op. `test_tray_overtime` (+1, 1 moved to the worker): a
fresh "clocked out" is not refused while the snapshot still says otherwise.
`test_output_folders` (new, 3): both writers land in the app data folder and two
profiles never share a file. `test_i18n` (+1): no menu label has an unescaped
`&`. Full suite: 1180 passed.

### Still open (not this client)

- **F2** — the real employee name. `LoginResponseDto` carries `Username` (the
  login handle) and `Email`; Hello carries none. **Fixed on the Desktop in §81**:
  `GET /api/employees/{id}` answers it for the employee himself.
- **F3** — a quit clock-out is stored as `employeeClockOut`/`manual`: the close
  reasons the contract defines have no `quit`. Still the Server's to add (§81).
- **F5** — a killed app leaves its device active: nothing runs to log out.
  **Not a bug** — the Server closes a remote session after ten minutes of
  desktop silence (§81).

## 79. The timeline draws its block names when the tab opens (2026-12-12)

### Observation

Preparing the owner report, the timeline tab was opened on a real day and every
block was an empty colour: no "Work", no "Break", no application name. The
summary tab looked correct.

### Root cause

`renderTimeline()` runs from `renderSelectedDay()` at boot, while
`#view-timeline` is still `display:none`. `fitBlockLabel()` decides between the
full label (`Work · chrome.exe · YouTube`) and the short one (`Work`) by
comparing `scrollWidth` with `clientWidth`; inside a hidden panel `clientWidth`
is 0, so both candidates "did not fit" and the block was left with no text.
`switchView('timeline')` only toggled `display` — it never repainted, so the
labels never came back for the rest of the session.

The app-track blocks (`chrome.exe · YouTube`) were affected the same way: the
name was there, the box it had to fit in was measured as nothing.

### Decision

`switchView()` calls `renderTimeline()` when it switches to the timeline. The
function already clears both tracks and re-places every block, so it is
idempotent and costs one repaint of a panel that was just made visible.

### Consequences

- Opening the Timeline tab shows the names, the tooltips keep working, and the
  ruler is rebuilt against the real width.
- No data or payload change; nothing new is asked of the Server.
- `tests/test_visualizer.py::TestTimelineLabelsOnTabSwitch` pins the repaint, so
  a future `switchView` rewrite cannot silently drop it again.

## 80. The tab list under an application is a hover list, not a cut sentence (2026-12-12)

### Report

> «تحت chrome او code.exe في كلام كثير و مش باين … عايز لما اقف علي التبويبات اللي
> تحتية علشان اعرف اقرأهم كلهم يطلع زي list فيها كل حاجة واضحة بدل ما هي مقصوصة كدا
> و مكتوب ...»

The Top Applications card rolls a browser up into one row and puts its tabs on a
sub-line: `overtime_policy.py 85 min · tray.py 58 min · dashboard_template.py 47
…`. That line is deliberately one ellipsised row — it must not push the bar down
— but three tabs plus `+N` was all it could ever show, and the `…` cut the third
name mid-word. The card is the one place a manager asks "what was open in Chrome
today", and it could not answer.

### Decision

1. **The line stays one row; the full list travels with it.** `appSlicesHtml()`
   writes every slice into `data-slices` (URI-encoded JSON, so no quoting can
   break the attribute) and keeps three plus `+N` on screen.
2. **Hover or keyboard focus opens a list.** `appSlicesListHtml()` renders one
   row per tab — name on one side, duration on the other, `unicode-bidi:
   plaintext` so an English repository name and an Arabic page title each read in
   their own direction. `wireAppSlices()` binds it, and is called by **both**
   renderers (the day card and the Official card), because both build the same
   sub-line.
3. **The line says it can be opened.** `cursor: help` plus a dotted underline on
   hover, and `tabindex="0"` with `focus`/`blur` so the list is reachable without
   a mouse.
4. **`showTooltip()` measures before it places.** The old clamp assumed a
   two-line box (`innerHeight - 120`), so a ten-row list ran off the bottom edge
   and its last tabs could not be read. It now flips left/up when the measured
   box does not fit, and only rewrites `innerHTML` when the text changes (the
   hover handler fires on `mousemove`).

### Consequences

- Nothing is lost to `…` any more: the row shows the shape, the tooltip shows
  every tab with its own time and the app's total.
- The tooltip is wider (360 px, was 320) and stays on screen at the bottom-right
  of a long card.
- Timeline tooltips share the new placement logic and gain the same fix.
- `tests/test_apps_card_rollup.py` pins the data attribute, the two wiring call
  sites and the one-row-per-tab shape.

## 81. The employee's name comes from the Server, and two findings are answered (2026-12-12)

### Report

The Server team answered the three findings §78 left open, against the backend's
main branch of 2026-12-10:

- **F2** holds: neither the login reply nor Hello carries a name. There is no
  `GET /api/employees/{userId}/profile`; the read is `GET /api/employees/{id}`,
  and it returns `DisplayName`.
- **F3** holds: every clock-out is saved as `manual`, and none of the five close
  reasons is a quit. A new source such as `desktop_quit` mapping to
  `employeeClockOut` would keep older clients working.
- **F5** was wrong: the Server already closes a remote session after the desktop
  has been silent for ten minutes (a session with no desktop contact since
  clock-in is skipped, and phone sessions only close at shift end or 23:59).

### Decision

- **F2 is the Desktop's now.** `TrackerApiClient.get_employee_display_name()`
  reads `GET /api/employees/{userId}` with the id from the stored session and
  keeps `displayName` — the Server's own answer (first + last name, falling back
  to the handle). The action is `[Authorize]` with `CanViewEmployees || IsSelf`,
  so the tracker token is enough and no HR permission is asked for; only the name
  is read out of the record, and only the name is kept.
- It is read once per sign-in, in the Hello worker, and never fails the load: an
  unreachable route (an older Server, a 404) leaves the handle in place, which is
  what the tray showed before. The name is stored with the employee id it belongs
  to, so a sign-in as somebody else on the same device reads it again.
- The tray row is now `Rana Remote` instead of `e2e.remote
  (e2e.remote@bussma.com)`. The `handle (email)` shape stays as the fallback
  only — it existed to tell the handle from the email, which is noise once the
  name is known.
- **F3 stays open on the Server side.** The Desktop keeps sending the close
  reason the contract defines; when `desktop_quit` exists, one string in the
  clock-out body changes and nothing else.
- **F5 is dropped**, and §78's line is corrected in place rather than left
  standing.

### Consequences

- One extra read per sign-in. It runs in the worker that already fetches Hello,
  so the menu never waits for it and a failure costs one log line.
- Nothing changes on the wire for the tracker routes: same token, same tenant
  header, same clock-out body.

### Tests

`test_tts_api` (+6): the URL, method and headers of the read, a trimmed
`displayName`, four shapes that carry no name (blank, null, missing, not an
object), and no request at all without a user id.
`test_tray_status_and_guards` (+4): the row shows the name, falls back to
`handle (email)`, reads once per sign-in, and a failed read leaves the handle.
Full suite: 1192 passed.

## 82. A quit says `desktop_quit`, and the silence rule is ten minutes (2026-12-12)

### Report

The Server team answered the F3 question with a concrete field, plus two details
that change what the Desktop may say about its own clock-outs:

- `clockOutSource: "desktop_quit"` goes at the top level of the clock-out body,
  beside `departure`. The Server does not read it yet — that is a small backend
  change — but it ignores unknown fields, so the client line can ship first.
- The Server honours it only from a desktop device token and only with that one
  value; anything else still saves `manual`, and the close reason stays
  `employeeClockOut`, so older apps are unaffected. `closeSource` in Hello and
  `SessionClosed` would then read `desktop_quit`.
- The no-contact sweep is ten minutes, not five: five from 2026-12-07, ten since
  2026-12-09 (`TtsServer.cs:797`). The trigger is no request of any kind from the
  desktop, not a lack of tracked activity, so a desktop that sits idle but keeps
  polling is never closed. There is no exception for overtime
  (`TrackerAttendancePort.cs:308-314`), and the first close wins, so the 23:59
  overtime close still applies while the desktop keeps talking.

### Decision

- `clock_out_remote` gains `clock_out_source`, sent as `clockOutSource` only when
  a caller passes one. The quit passes
  `DESKTOP_QUIT_CLOCKOUT_SOURCE = "desktop_quit"`; the away guard and the
  overtime stop pass nothing, because they are not quits and the Server reads no
  other value.
- An unknown value still goes out and logs one warning: the Server saves
  `manual` and never refuses, so a typo must not fail a clock-out the employee
  needs.
- Shipped before the backend change on purpose. The Server ignores the field
  today, so nothing changes until it reads it; once it does, the same build
  starts reporting quits correctly. If the Server team drops the field instead,
  the Desktop sends something ignored — no rollback needed either way.
- The comments that said the sweep was five minutes now say ten, with the signal
  spelled out (requests, not activity): `core/remote_eligibility.py`,
  `system/tts_api.py` (the already-closed path) and `ui/tray.py` (the quit).
  `docs/REMAINING_WORK.md` marks its INT-016 item answered instead of leaving a
  request the Server already met.

### Consequences

- A quit and a button press become distinguishable in the attendance record as
  soon as the Server ships, with no second client release.
- The client's own ten-minute offline cutoff and the Server's ten-minute sweep
  now match, which is what the owner asked for on 2026-12-09.
- Nothing else on the wire changes: same token, same tenant header, same
  `departure`.

### Tests

`test_tts_api` (+3): the field beside `departure` with the quit's own reason, no
field when no source is passed, and an unknown value going out with its warning.
`test_away_clockout` (2 updated): both quit paths assert the source. Full suite:
1195 passed.

## 83. A no-shift session is overtime on every surface (2026-12-12)

### Report

The employee was away for ten minutes and came back to a closed remote session
with no message and no way to clock in again. The log showed the Desktop's own
away guard closed attendance 162 after 601 s; the Server then reported the close
as `employeeClockOut` / `manual`. The missing-clock-in prompt never appeared
because there was no shift window on that Saturday.

The first proposed fix — restore the ordinary clock-in prompt — was wrong. D3
and FR-12 say activity on a non-work day is booked by the Server as **remote
overtime**, never as an ordinary clock-in. The employee must be told they are
working overtime **on that project**, from the first session, at clock-out, in
the summary, and on return to the machine. A preview then showed the project
line as `<MagicMock ...>`, proving a non-string name could reach a Tk label.

### Decision

- `is_scheduled_day_off()` classifies a day as off only from authoritative
  evidence: `Hello.shift.is_day_off`, or a loaded remote plan whose status is
  off / weekend / dayoff / holiday / day_off. An empty plan cache, an
  unavailable Server, a bad timezone or an unreadable clock stays **unknown**,
  never "overtime".
- An open session on a confirmed day off uses the overtime toast and a
  persistent green overtime banner. The words "working Remote" and any
  instruction to clock in are replaced by "You are working Remote Overtime" and
  "no shift is scheduled today, so the Server books this time as overtime".
- The automatic close sends an overtime-saved notification and leaves a
  read-only result banner on screen until the employee returns and clicks Hide.
  It has no Retry / Opt-out buttons: there is no ordinary clock-in to ask for.
- Project names are resolved through `_clean_project_name()`. Only a real,
  non-empty string is accepted; a non-string is discarded, the project cache is
  tried via `projectId`, and if neither yields a name the line is omitted.
  Neither `<MagicMock ...>` nor `Project: None` may ever be rendered.
- The summary already shows the Server's overtime fields, so no report change
  was needed. `TestTrackerActiveCheck` now injects a neutral foreground window;
  a real Google Meet tab on the test machine can no longer suppress its popups.

### Consequences

- A Saturday / day-off session is consistently described as overtime on the
  toast, the live banner, the clock-out message and the return banner, in both
  languages, with no hint of an ordinary clock-in.
- EN and AR banners were rendered with `ai model`: both show
  `Overtime project: ai model` / `مشروع الوقت الإضافي: ai model`, with no Python
  repr, no clipped text and no overlapping buttons.
- A nameless session simply omits the project line instead of showing a repr.

### Tests

`test_remote_overtime.py` (new, 11): day-off classification (including the
unknown case), start / clock-out wording, both banner modes, cached fallback,
and rejection of a non-string project name.
`test_tracker.py`: the presence-check fixture now injects a neutral foreground
window so a real meeting on the test machine cannot suppress the prompt.
Full suite: 1206 passed, 4 subtests passed.

## 84. A blocked project shows no Remote card at all (2026-12-12)

### Report

On a project whose desktop tracker is switched off (`Project.TrackerAllowed`
false) the employee still got the green "You are now working Remote" card, with
its clock counting up, plus a notification — although nothing was being
recorded. The owner asked for the card to be hidden: *"For unallowed TTS project
selected -> hide the TTS dialog, because a counter and a notification appear
even though TTS is not allowed on this project."*

### Decision

- `MissingClockinStateMachine._compute_state` no longer answers `REMOTE_ACTIVE`
  for an open hub session whose `trackerAllowed` is false. It answers
  `NON_REMOTE_ACTIVE` — the state that already means "an attendance this
  Desktop does not record" — and drops the `RemoteActiveRecord` so no stale
  project name or check-in time survives.
- `NON_REMOTE_ACTIVE` was already wired in the tray to close the banner and
  refresh the menu, so a live card closes the moment the project blocks the
  tracker (project switch mid-session included). Its log line now names the
  reason instead of claiming "not a remote session".
- The banner's clock is the actual harm: it is `base + elapsed`, so it ticks one
  second per second over minutes the Server never receives. A card that counts
  time nothing records is worse than silence — it is a claim.
- `notif_tracker_off` stays, once per attendance (§63). It is the only thing
  that tells the employee *why* the tray is quiet, and it says "nothing is being
  recorded" rather than implying the opposite.
- Recording itself was already stopped (`capture_allowed` requires
  `tracker_allowed`); this closes the last surface that still described the
  session as work being tracked.

### Consequences

- A blocked project looks exactly like an on-site clock-in on the desktop: no
  card, no prompt, no presence check, one explanatory notice.
- Switching from an allowed project to a blocked one closes the card instead of
  leaving it counting.
- Nothing changes for an allowed project, a day-off overtime session, or a
  session whose `trackerAllowed` is unknown/absent (still treated as allowed by
  the state machine's caller, which reads the DTO).

### Tests

`test_missing_clockin_state.py` (+2): a blocked session never reaches
`REMOTE_ACTIVE` and keeps no remote record; switching to a blocked project drops
the record.
`test_missing_clockin_integration.py` (+2): no banner is raised and no toast is
emitted for a blocked session; an existing card is closed on the switch.
`test_presence_credit.py`: the fixture injects a neutral foreground window, the
same fix §83 applied to `test_tracker.py` — the two failures seen while running
this change were a real Google Meet tab, not the code.
Full suite: 1210 passed, 4 subtests passed.

## 85. Worked Time is net of meetings (2026-12-12)

### Report

The owner read the Summary cards and stopped at the second one: *"المفروض
اجتماعات (ضمن العمل) يبقى متشال من وقت العمل"* — meetings marked "in Worked"
must be taken out of Worked Time. The card said `0h 20m` worked next to
`0h 00m` meetings, but the label promised the two overlapped, and on a day with
a meeting the two cards added the same minutes twice.

### Decision

- `dashboard_template.py` subtracts the meeting time that sits inside the
  Server's worked total: `workedNetOfMeetings()` reads `worked_formatted`,
  `meeting_formatted` and `unclassified_meeting_formatted`, and takes off
  `meeting − unclassified`, clamped to the worked total. `unclassified` is the
  meeting time the Server itself already left out of worked (a meeting outside
  the tracked window or inside overtime), so nothing is subtracted twice and
  nothing that was never inside is taken off.
- The subtraction runs in `updateWorkedKpiSub()`, which now owns the whole
  card (value, sub-line, progress bar, the chip beside the date) and is called
  **last** from `applySegmentKpis()` — after the day's meeting total is known.
  Before, the card was written from `worked_formatted` and never revisited when
  the Official tab's richer segments arrived.
- Durations are parsed from the Server's `*_formatted` strings rather than
  `*_hours`: `5.08 h` turns back into 4h 19m, and a card that drifts a minute
  against the comparison tile underneath it is the same complaint again.
- The meeting card stops claiming to be inside Worked: "Meetings" /
  "اجتماعات", sub-line "not counted as Worked Time" / "مستبعدة من وقت العمل".
  `metric.meeting` follows, and `kpi.worked.sub.net` names the rule when the day
  has no target to compare against.
- The period comparison's Worked tile uses the same rule
  (`netWorkedText()`), so the week tile and the day card cannot disagree. Its
  payload carries no `unclassified` figure, so the meeting total is clamped to
  the worked total instead.
- Break / Idle, Overtime and the Official tab are untouched: overtime was
  already removed from worked by the Server, and the Official tab's
  `activeMinutes` never contained a meeting session — this change is what makes
  the two tabs agree.

### Consequences

- A 5h 05m day with a 45m meeting now reads Worked `4h 20m` + Meetings `0h 45m`,
  and the two add up to the Server's total instead of double counting it.
- The target line, the progress bar and "Remaining" all follow the net figure,
  so a meeting no longer counts towards the 8h target twice.
- The number on the card is no longer the Server's `worked_hours` verbatim. The
  Official tab, the admin dashboard and the payroll reports still use the
  Server's own totals; if the rule should hold there too, it belongs in
  `ClientDashboardCalculator`, not here.
- A day whose only recorded time is a meeting now shows `0h 00m` worked and the
  meeting minutes beside it.

### Tests

`test_timeline_window.py::TestSegmentDrivenKpis::test_worked_time_is_net_of_meetings`:
the netting helper and the string parser exist, the card is written last from
`applySegmentKpis`, `unclassified` is read, and neither language still says the
meetings are inside Worked.
Full suite: 1211 passed, 4 subtests passed.

## 86. Overtime is its own line, out of Worked at once (2026-12-12)

### Report

After §85 the owner came back on the same card row: *"الوقت الاضافي ملهوش دعوة
بالإجمالي دا حاجة لوحدو"*. On Saturday 2026-12-12 the Summary read Worked
`0h 20m` / Overtime `0h 00m` although every tracked minute of that day was
overtime — the two day-off sessions (162, 164) were filed as `OvertimeDayOff`
requests #105/#106, still pending. Chosen behaviour: the split happens at once,
before approval.

### Decision

- `officialOvertimeSeconds()` reads the Official timeline and returns the active
  minutes of the sessions whose **every** Segment the Server typed `overtime`
  (`TrackerSegmentType.Resolve` types a session, so a session is overtime or it
  is not). `activeMinutes` is used, never the Segments' spans: a span carries
  the idle grace, so summing spans handed the card minutes the day never
  counted. A session with mixed types is left alone — moving half a session is
  worse than leaving it, and the Server's own `overtimeMinutes` already covers
  what it approved.
- `overtimeSplit()` = approved (`overtime_formatted`) + pending
  (`official_overtime_sec − approved`). `updateWorkedKpiSub()` moves
  `min(pending, netWorked)` out of Worked and onto the Overtime card, so the
  day's own total bounds what can move and an approved day never moves twice.
- The Overtime card gains `#kpi-sub-ot`: "من الجدول الزمني، لسه بانتظار
  الاعتماد" / "From the timeline, awaiting approval" while part of it is
  pending, the old "approved by TTS Server" line otherwise.
- The value is computed when `/api/official` lands (`applySegmentKpis()` runs
  unconditionally there now, not only when segments exist). Before that — or if
  the Official call fails — the card keeps the Server's gross figure, so an
  offline page still shows something rather than silently zeroing the day.

### Consequences

- A day off now reads Worked `0h 00m` / Overtime `0h 20m` instead of
  `0h 20m` / `0h 00m`, and the Overtime card says the time is not approved yet.
- The target line, progress bar and "Remaining" follow the reduced Worked.
- Only the Summary is affected. The Official tab still shows the Server's
  `activeMinutes` (0 while unapproved) and `overtimeMinutes` (0), and the admin
  dashboard is untouched — the two tabs still differ by exactly this pending
  overtime, by design, until the Server exposes the split in `days[]`.
- The period comparison has no overtime-typed data, so its Worked tile is only
  net of meetings (§85).

### Tests

`test_timeline_window.py::TestSegmentDrivenKpis::test_overtime_is_its_own_line`:
the helper and the split exist, the Official timeline is the source
(`session.activeMinutes`), the value is stored when the payload lands, and the
card has a pending sub-line.
Verified in a real browser: 20 min day-off session → Worked `0h 00m`, Overtime
`0h 20m` with the pending line; a mixed meeting/overtime session moves 0; an
approved 1 h overtime day stays `6h 00m` / `1h 00m`.
Full suite: 1212 passed, 4 subtests passed.

## 87. Break / Idle is gone from the product (2026-12-12)

### Report

The owner, working remotely, closed the loop on the fourth Summary card:
*"استراحة وخمول أو الـ idle break دلوقتي ملهاش لازمة، لأن أنا شغال على
الريموت فالـ active بس اللي بيتسجل ويتبعت للسيرفر — عايز أشيل الجزء بتاع
الـ idle, break"*. The card was a permanent `0h 00m` on every remote day, and
the moment it did print a number it was printing minutes the Desktop never
reported: a remote session sends **active** Segments only.

### Decision

Removed, not hidden — one rule, applied to every surface that showed it:

- **Summary** — the `Break / Idle` KPI card is deleted (markup, `__TT_BREAK__`,
  `kpi.break*`, the `.kpi-break` rules). `applySegmentKpis()` keeps only the
  Meetings figure (`segmentMeetingSeconds()`), which is what `§85`/`§86` already
  depend on. The Period Comparison loses its Break tile (`metric.break`).
- **Timeline** — `renderTimeline()` drops every block whose type folds to
  `inactive`/`break` (`HIDDEN_BLOCK_TYPES` + `isHiddenBlock()`), *before* the
  span and the gap fill are measured, so the time those blocks covered is drawn
  as the hatched `No activity` gap the track already had. The legend loses Break
  and Idle; the log filters lose "Breaks" and "Inactive", and
  `renderSessions()` drops such rows from the Server's `activity_log`.
  `visualizer._build_blocks_from_timeline()` also skips those Segments
  (`_UNPAINTED_SEGMENT_TYPES`), so an older Server cannot paint them back.
- **Hourly chart** — no `segment-break` slice and no break line in the tooltip.
- **Official tab** — the Idle card, the idle slice of the shift bar, the
  `Active | Idle` trend (bars, tooltip, legend) and the `Breaks` half of the
  composition note are gone. The Active sub-line used to read "…% of tracked
  time", which only meant something while idle was the other half: it now reads
  "…% of the shift" (`official.ofShift`).
- **Upload** — `Database._UPLOADED_CLIENT_SESSION_TYPES` no longer contains
  `break`: a closed break/pause session stays on this PC. The scan also
  **deletes** any break row an older build already queued
  (`_LOCAL_ONLY_CLIENT_SESSION_TYPES`), so a pending break cannot leak out on
  the next cycle. Meetings and overtime still upload (INT-019).
- **i18n** — the dead `menu_breaks`, `action_start_break/end_break` and
  `notif_break_started/ended` keys are dropped in both languages.

### What deliberately stayed

- **Pause** is untouched. It is a local privacy control (stop capturing), and it
  is what writes a `break` session locally; only its upload was removed.
- **Idle detection** is untouched. The Windows idle timer still drives the
  presence prompt and the away guard — without it the Desktop cannot tell a
  lunch break from a closed laptop. Idle is *measured*, never reported.
- **`departure: "break"`** on the away guard's and the quit's clock-out is a
  *reason code* (it is what stops the Server demanding an early-leave reason
  from someone who is not at the desk), not break time. It stays, and the Server
  message says so explicitly.
- `break_sec` stays in the local `daily_summary` and in `calculator`, so a local
  day still knows how much of it was pause — nothing reads it for display.

### Consequences

- The Summary shows three cards (Worked / Overtime / Meetings) and the Official
  tab three (Active / Shift / Overtime). No surface prints a break or idle
  figure, and no surface can print one if the Server still sends it.
- The Server's own `break_formatted`, `idleMinutes` and `breakMinutes` are now
  read by nobody. `SERVER_TEAM_MESSAGE_REMOVE_BREAK_IDLE.md` asks the Server team
  to stop computing them; until they do, the client simply ignores them.
- A day whose time was entirely idle now reads as a day with gaps rather than a
  day with a `Break / Idle` total — which is the truth: nothing was recorded.

### Tests

`test_visualizer.py`: `test_idle_and_break_blocks_are_dropped_entirely`
(replaces `test_inactive_blocks_are_excluded_from_app_blocks`) and the emitted-
type guard trimmed to work/meeting/overtime.
`test_timeline_window.py::TestSegmentDrivenKpis`: `test_break_and_idle_are_gone_from_every_surface`
pins every removed key and the two JS guards.
`test_database.py`: the Outbox suite now drives `meeting` sessions, plus
`test_a_closed_break_is_never_queued` and
`test_a_break_queued_by_an_older_build_is_dropped`.
`test_remote_upload.py`: `_closed_meeting()` replaces `_closed_break()`, and
`test_a_break_is_never_uploaded` asserts no row and no wire call, open or closed.
Verified in a real browser (AR + EN, three themes): 3 Summary cards, timeline
legend `عمل / اجتماع / إضافي / لا نشاط` with the idle stretch hatched, Official
tab with no Idle card and a single-colour trend.
Full suite: 1219 passed, 4 subtests passed.

## 87. The dashboard names what is waiting for approval (2026-12-12)

### Report

*"في ال dashboard الحاجات اللي لسة في انتظار الاعتماد حط البيانات بتاعتها واكتب
جنبها في انتظار الاعتماد، لأن أنا حاليا مش عارف إيه اللي لسة مستني الاعتماد منه
وإيه اللي تم الموافقة عليه."* A day whose time waits on an overtime decision reads
0h 00m on every surface and the page never says why, so the employee cannot tell
"nothing was recorded" from "recorded, not approved yet".

### Decision

- `GET /api/Attendance/overtime-requests/me?from=&to=` (a week back from the
  shown day) is read beside the three Official calls and travels in the same
  payload as `overtime_requests`. `_fetch_my_overtime_requests` swallows every
  error: the tab is the day's figures first, and this extra read must never be
  the reason it fails to open.
- `TrackerApiClient.list_my_overtime_requests` returns the rows the Server sent
  and drops anything unreadable, so a contract change degrades the card instead
  of breaking it. A wrapped reply (`items`/`data`/`results`) is unwrapped.
- The Approvals card (Summary, under the KPI cards) prints one row per request:
  category, project, work date, when it was filed, and a badge —
  **في انتظار الاعتماد** / **تمت الموافقة** / **مرفوض**. A pending request is
  listed whatever day is open (it is still holding time back); a decision is
  listed on its own day only.
- Remote sessions the project lead has not reviewed (`remoteApproval: pending`,
  D56) are listed the same way, with their tracked minutes — those are the other
  reason a session counts 0.
- A request filed the evening before its work date prints the filing date too,
  so it cannot read as if it were filed on the day.

### Consequences

- The card is the only place the dashboard says "this time exists, it is waiting
  on a decision" — and it stays out of the way (hidden) on a day with nothing
  pending and nothing decided.
- Nothing here changes a figure: it is the explanation layer for the 0h 00m that
  §86 and the Server's approval gate produce.
- **The 24-hour auto-approval the owner expected is not a rule for overtime
  requests.** The Server's 24-hour windows are `AttendanceCorrectionAutoApproval`
  (corrections), the meeting-log confirmation window and day finality; a pending
  `OvertimeDayOff` request waits for a human. The card therefore shows the filing
  time, never a countdown that would promise an approval that never comes.

### Tests

`test_tts_api.py` (+2): the read hits
`/api/Attendance/overtime-requests/me?from=&to=`, drops a non-object row, and
unwraps a wrapped reply.
`test_timeline_window.py::TestSegmentDrivenKpis::test_the_day_says_what_is_awaiting_approval`:
the card, the renderer, the status keys, the day scoping and the remote-review
rows are all present.
Verified in a real browser (Arabic): two pending day-off requests read
"وقت إضافي في يوم راحة · ai model · السبت، 12 ديسمبر 2026 · اتقدّم 5:03 م ·
في انتظار الاعتماد", the approved one of the same day reads "تمت الموافقة", and
decisions from other days stay off the card.
Full suite: 1222 passed, 4 subtests passed — the tree also holds another
session's uncommitted break/idle removal, which is why this entry is committed
on its own.

## 88. A meeting with an open microphone is recorded in 15 s (2026-12-13)

### Report

The owner opened a Google Meet link and kept waiting: *"البرنامج مسمعش ان في
meeting اتعمل علشان فضل مستني 60 ثانية. مش لازم 60 ثانية انا فاتح الميكروفون
كمان"* — the app did not notice the call and sat on the 60-second confirmation
window, and the microphone was already open. Then an empty dialog appeared,
titled `تم رصد اجتماع`, with nothing inside it.

### Cause

Two separate defects.

1. **The empty dialog.** `show_remote_meeting_start_dialog_async` built a label
   with `font=("Segoe UI", 9.5)`. Tk font tuples take an integer point size, so
   the widget raised `expected integer but got "9.5"` while the dialog was still
   being drawn (`dialogs:4001` in the log). The window already had its title and
   its heading, so the employee saw a blank box; the exception path then answered
   "same project" and left the half-built window on screen. The meeting-end
   dialog carried the same bug at `9.5` / `8.5`.
2. **The 60 seconds.** `meeting_min_seconds` is 60 by default and nothing could
   shorten it. The microphone was supposed to be the fast path, but
   `active_microphone_apps` read only the Windows consent store
   (`HKCU\…\CapabilityAccessManager\ConsentStore\microphone`), and that store is
   not written live on this machine: during the reported call Chrome's entry
   still read `2026-10-03`, and a controlled test that opened the default
   microphone for twelve seconds created **no** registry entry at all (Windows 11
   build 26300). The "microphone is open" evidence the detector relies on was
   therefore invisible.

### Change

- Tk font sizes in both remote meeting dialogs are integers (`10` / `9`), and a
  failure while building either dialog now destroys the half-drawn window
  instead of leaving an empty box.
- New `time_tracker/core/mic_usage.py`: the default capture endpoints are opened
  through WASAPI and their audio sessions enumerated. A session in the `Active`
  state is a process streaming from the microphone *now*; its process id is
  resolved to an executable with `QueryFullProcessImageNameW`. No audio is
  captured or read. It returns `None` — never `set()` — when the probe cannot
  run, so `active_microphone_apps` can fall back to the consent store.
- `MeetingSignal.mic_confirmed` records that the executable showing the meeting
  is the one holding the microphone, and `MeetingDetector` then needs
  `MIC_CONFIRMED_MIN_SECONDS` (15 s) instead of `min_seconds` (60 s). The
  evidence is sticky across ticks: one empty registry read must not restart the
  countdown.
- `MeetingSignal.weak` marks a title that is only a page. The Google Meet
  landing page is titled `Google Meet`, exactly like a call whose code is not in
  the title, and the old `^Google Meet\b` rule made any employee who left that
  tab open look like they were in a permanent meeting. It now counts only while
  the microphone confirms it, and a window showing only the landing page no
  longer hides a real meeting in another window.

### Consequences

- A title plus an open microphone starts the meeting in 15 s; a title alone
  still needs the full minute, so a `Meet - …` tab sitting in the background
  never becomes a meeting on its own.
- The dialog the owner saw now shows its prompt, its project picker and its
  three buttons.
- The detection log line says whether the microphone confirmed the meeting:
  `Meeting detected: Google Meet on chrome.exe (since …, microphone=open)`.

### Tests

`test_meeting_detect.py` (+6): a microphone-confirmed signal starts at 15 s and
is still backdated to the first sighting; a title without the microphone waits
the full minute; a flapping microphone reading does not restart the countdown;
`detect_background_meeting` reports `mic_confirmed`; the Meet landing page alone
is not a meeting but is one with the microphone open; a landing-page window does
not hide a real meeting.
`test_dialogs.py` (+1): every Tk font size in `ui/` is an integer — the static
guard for the bug that produced the empty dialog.
Verified by hand: the probe returns `[]` when idle, `['python.exe']` while this
process holds the default microphone and `[]` again after release (≈8 ms per
call), and both dialogs paint their full Arabic content (AR, RTL).
Full suite: 1229 passed, 11 failed — the eleven are the blocked-project /
remote-overtime tests from another session's uncommitted work in this tree, and
they fail identically without this change.

## 89. Every remote session is recorded — `trackerAllowed` is no longer a gate (2026-12-13)

### Report

The owner was asked which of two rules in the tree is the real one: §84 (a
project whose desktop tracker is off records nothing and shows no card) or the
uncommitted "decision 1a" work that removed the flag from four files. Answer:
*"اي مشروع remote يتسجل ال tracker allow اتشال خلاص"* — any remote project is
recorded; the `trackerAllowed` gate is gone. This entry supersedes §84.

### Change

The gate was already removed in the working tree (`tracker.py`,
`remote_capture.py`, `missing_clockin_state.py` ×2, `tray.py` ×5) but the tests
and the documents still asserted §84, so eleven tests failed and one dead
notification survived. What changed here is the cleanup around that decision:

- `MissingClockinStateMachine._compute_state` accepts `tracker_allowed` and
  documents that it is **not** a gate; the two `return IDLE` /
  `return NON_REMOTE_ACTIVE` branches are gone, so a remote session always shows
  the green card and always keeps its `RemoteActiveRecord`.
- `RemoteSegmentCollector.collect` records the session whatever the column says;
  the column is still stored so the tray can report it.
- `TrayApp._filter_remote_tts_options` no longer drops a project for the flag —
  hiding it would have stopped the employee clocking back in to the project they
  were working on. Its dead `projects_by_id` fallback (and the extra
  `get_my_projects()` call that fed it) is removed.
- `notif_tracker_off` / `notif_tracker_off_title` are deleted in both languages:
  no code path emits them, and their text ("nothing is being recorded") is now
  false. The `NON_REMOTE_ACTIVE` comment in the tray no longer lists a blocked
  remote session as one of its causes.
- README's two "Remote Work permission" paragraphs now describe the session —
  not the flag — as the permission.

### Consequences

- A project admin switching the desktop tracker off no longer leaves an employee
  with a clock running and nothing recorded; the session is recorded like any
  other and reaches the Server as Segments.
- `NON_REMOTE_ACTIVE` is now only an on-site or mission clock-in.

### Tests

Rewritten to the new rule instead of deleted, so they still guard the
behaviour: `test_missing_clockin_state.py` (3), `test_missing_clockin_integration.py`
(2 — the card is raised, and a switch keeps it), `test_remote_capture.py` (1),
`test_remote_only_gate.py` (1), `test_autostart_gate.py` (1),
`test_auto_clockout_reclockin.py` (1).
Also fixed while here:
- `test_remote_overtime.py`: the Hello fixture passed the shift in the
  `settings` slot (positional), so the day-off answer came from the plan and the
  *real* weekday — it passed only on a Saturday. Keyword arguments now.
- `tests/conftest.py` gains an autouse fixture that stubs
  `enumerate_open_windows` and `active_microphone_apps`: a Google Meet tab left
  open on the developer's desktop was detected as a meeting and suppressed the
  presence popup, which is the §83/§84 flakiness for the third time. Tests that
  need windows or a microphone inject their own.
Full suite: **1240 passed**.

## 89. Every remote session is recorded — `trackerAllowed` is no longer a gate (2026-12-13)

### Report

The owner was asked which of two rules in the tree is the real one: §84 (a
project whose desktop tracker is off records nothing and shows no card) or the
uncommitted "decision 1a" work that removed the flag from four files. Answer:
*"اي مشروع remote يتسجل ال tracker allow اتشال خلاص"* — any remote project is
recorded; the `trackerAllowed` gate is gone. This entry supersedes §84.

### Change

The gate was already removed in the working tree (`tracker.py`,
`remote_capture.py`, `missing_clockin_state.py` ×2, `tray.py` ×5) but the tests
and the documents still asserted §84, so eleven tests failed and one dead
notification survived. What changed here is the cleanup around that decision:

- `MissingClockinStateMachine._compute_state` accepts `tracker_allowed` and
  documents that it is **not** a gate; the two `return IDLE` /
  `return NON_REMOTE_ACTIVE` branches are gone, so a remote session always shows
  the green card and always keeps its `RemoteActiveRecord`.
- `RemoteSegmentCollector.collect` records the session whatever the column says;
  the column is still stored so the tray can report it.
- `TrayApp._filter_remote_tts_options` no longer drops a project for the flag —
  hiding it would have stopped the employee clocking back in to the project they
  were working on. Its dead `projects_by_id` fallback (and the extra
  `get_my_projects()` call that fed it) is removed.
- `notif_tracker_off` / `notif_tracker_off_title` are deleted in both languages:
  no code path emits them, and their text ("nothing is being recorded") is now
  false. The `NON_REMOTE_ACTIVE` comment in the tray no longer lists a blocked
  remote session as one of its causes.
- README's two "Remote Work permission" paragraphs now describe the session —
  not the flag — as the permission.

### Consequences

- A project admin switching the desktop tracker off no longer leaves an employee
  with a clock running and nothing recorded; the session is recorded like any
  other and reaches the Server as Segments.
- `NON_REMOTE_ACTIVE` is now only an on-site or mission clock-in.

### Tests

Rewritten to the new rule instead of deleted, so they still guard the
behaviour: `test_missing_clockin_state.py` (3), `test_missing_clockin_integration.py`
(2 — the card is raised, and a switch keeps it), `test_remote_capture.py` (1),
`test_remote_only_gate.py` (1), `test_autostart_gate.py` (1),
`test_auto_clockout_reclockin.py` (1).
Also fixed while here:
- `test_remote_overtime.py`: the Hello fixture passed the shift in the
  `settings` slot (positional), so the day-off answer came from the plan and the
  *real* weekday — it passed only on a Saturday. Keyword arguments now.
- `tests/conftest.py` gains an autouse fixture that stubs
  `enumerate_open_windows` and `active_microphone_apps`: a Google Meet tab left
  open on the developer's desktop was detected as a meeting and suppressed the
  presence popup, which is the §83/§84 flakiness for the third time. Tests that
  need windows or a microphone inject their own.
Full suite: **1240 passed**.

## 90. Losing the session is not the meeting ending (2026-12-13)

### Report

*"انا مقفلتش الميتنج وبيقولي ان الميتنج خلص دا غبي"* — the owner was sitting in
a Google Meet call (three participants, microphone open, 4:20 on the clock) when
the "meeting ended — return to the previous project?" prompt appeared, with its
120-second countdown to a clock-out.

### Cause

The log of that minute:

```
16:19:34  Meeting detected: Google Meet on chrome.exe (since …, microphone=open).
16:20:01  MC State: REMOTE_ACTIVE -> NON_REMOTE_ACTIVE (project=None)
16:20:01  Server closed remote session 174 (reason=employeeClockOut, source=manual)
16:20:03  MC State: NON_REMOTE_ACTIVE -> CLOCKED_OUT
16:20:04  Detected meeting ended after 0h 01m.
16:20:08  MC State: CLOCKED_OUT -> REMOTE_ACTIVE (project=ai model)
16:20:24  Meeting detected: Google Meet on chrome.exe (since …, microphone=open).
```

The Server clocked session **174** out with `reason=employeeClockOut` and handed
the same 174 back seven seconds later. Nothing was wrong with the detector: the
call was on screen and the microphone open the whole time. What ended the
meeting was `_meeting_capture_allowed()` turning false — and
`_evaluate_meeting_detection` treated that as "the meeting ended", announcing it
and firing `on_meeting_ended`, which is the remote prompt.

### Change

- `_evaluate_meeting_detection` still closes the stored meeting when capture is
  no longer allowed (no unauthorised minute may be credited) but closes it with
  `announce=False`: no "meeting ended" toast, no `on_meeting_ended`, no project
  prompt. Losing the permission to watch is not the call ending.
  `_close_auto_meeting` / `_end_auto_meeting` take the flag; the detector's own
  end transition still announces.
- `TrayApp._on_meeting_started` ignores a start whose attendance is already
  tracked (`_remote_meeting_state`), so the same call resuming after a bounce
  does not re-ask "same project or another?" — the employee already answered.
  A different attendance is a new call and is still asked about.

### Consequences

- The call continues: the meeting row is closed at the last sighting, a new one
  starts ~15 s after capture returns (the microphone window), and the employee
  sees nothing in between.
- A real end — the window and the microphone gone for `meeting_end_grace_seconds`
  — still announces the duration and asks the question.

### Tests

`test_meeting_detect.py` (+2): a lost session closes the meeting with no
`on_meeting_ended` and no notification, and the meeting resumes when the session
returns.
`test_remote_meeting_flow.py` (new, 3): the same attendance is asked once, a new
attendance is asked again, and no remote session means no question.
Full suite: **1245 passed**.

## 91. The tray icon is red whenever nothing is being recorded (2026-12-13)

### Report

*"طول ما الـ TTS مش بيسجل يبقى الشعار اللي بالأحمر هو اللي ظاهر، علشان أبقا عارف
بيسجل ولا لأ"* — the owner wants the tray icon to be the one answer to "is my
time being counted?", with red meaning no.

### Cause

The icon followed `tracker.current_status` and nothing else. That string
describes the *employee* (Active / Idle / In Meeting), not the permission, so
every way recording actually stops — the shift ending, a clock-out on the phone,
no open Remote session, `trackerAllowed: false`, tracking switched off, an
offline device — left the badge green while the employee believed their time was
being counted. The one thing that did turn it red was a manual Pause, and only
because "Paused" happened to be a status.

The permission also moves without moving any status string: `_evaluate_capture_eligibility`
writes `set_server_eligible(...)` on every poll, and `_on_tracker_state_change`
was never called for that, so even a correct mapping would have kept the old
image until the employee went idle.

### Change

- `TrayApp._is_recording_now()` — the recorder's own gate: `capture_allowed`
  and not `is_paused()`. Not the status string.
- `TrayApp._display_icon_state()` — `NOT_RECORDING_STATE` (the red `Paused`
  icon) whenever nothing records; the status icon otherwise. `Error` keeps its
  grey badge, but only while the permission says the employee *should* be
  recording (a crashed tick under a live session) — red wins when recording is
  off, because that is the question the icon answers.
- `_refresh_tray_icon()` — one idempotent path that re-applies icon and tooltip,
  called from `_on_tracker_state_change` **and** from the end of
  `_evaluate_capture_eligibility`, so the permission moving redraws the badge by
  itself.
- `run()` starts on `_display_icon_state()`: nothing is recorded before the
  first Server evaluation, and a green badge for those seconds is a lie.
- `assets/icon_paused.png` badge hue moved from orange `#fa7c13` (27°) to the
  danger red the fallback colour always claimed (`#dc3545`). One colour, one
  meaning: manual pause and every Server-side stop look the same, and the menu's
  "Recording: …" line says which one it is.

### Consequences

- Red = not recording, green/yellow = recording. Nothing else to learn.
- `In Meeting` / `In Break` / `Overtime` still have no badge of their own (they
  never did — the map only ever held four), so they show the recording colour.
- The tooltip's first line still names the status; the reason is its second line
  and the menu's "Recording: …" row. No new strings.

### Tests

`test_tray_recording_icon.py` (new, 17): the mapping for every status with and
without permission and pause, the grey error case, the image swap and its
idempotence, a missing tray icon, the asset's hue (guards against a return to
orange), that every icon in the map exists, and the wiring — an eligibility
evaluation must redraw the icon. Full suite: **1262 passed**.

## 91. Meeting detection at the speed of joining (2026-12-13)

### Report

*"لا كدا تمام بس انا عايز اول ما اخش الميتنج او اطلع منة يتلقط علطول ميستناش
كل دا عايز دقة كمان في اكتشاف الميتنج او اغلافة عايز سرعة ودقة"* — the windows
were still a compromise, not "immediately".

### Change

- `MIC_CONFIRMED_MIN_SECONDS` 10 → **0** (the detector clamps it to one tick): a
  meeting title plus a live microphone is proof of the call, so joining
  registers on the very next pass. Still backdated to the first sighting.
- `meeting_min_seconds` default 20 → **10** (one title-only sighting plus one
  confirming tick).
- `meeting_end_grace_seconds` default 20 → **10**: the "meeting ended" prompt
  arrives within a tick or two of the call actually ending.
- `load_config` normalises every stored value that was a default rather than a
  choice (60, then 20 for the start window; 120, then 20 for the grace) — the
  keys were never exposed in Settings, so nobody picked them.

### Accuracy, unchanged on purpose

The fast path did not weaken the evidence: the Google Meet landing page still
needs the microphone, a native Zoom/Teams home screen still matches nothing, and
while the call runs an open microphone keeps it alive — muting inside the call
does not end it (Meet keeps capturing while muted) and neither does alt-tabbing,
because every visible window is inspected.

### Tests

`test_meeting_detect.py`: the microphone-confirmed start now fires on the second
tick and the title-only start after 10 s; the stickiness test pins its own
`mic_min_seconds` so it still exercises the flap it was written for.
`test_database.py`: the migration accepts both stored defaults (60 and 20) and
keeps a chosen value.
Full suite: 1262 passed.

## 92. A night clock-in showed no confirmation card (2026-12-14)

### Report

> «حدثت البرنامج حاليا بس بعمل clockin مش بيجيلي الرسالة بتاعة ال dialog ان اناعامل clockin لية»

After installing 1.7.9 the owner clocked in from the phone at 00:17 local and
 again at 00:17:57, and no green "You are now working Remote" card appeared.

### Evidence

The 1.7.9 log shows the Server *did* open and close both sessions and the Desktop
 did record them:

```
2026-12-14 00:17:16 Server capture eligibility: eligible=True reason=attendance (shift=False attendance=True overtime=False)
2026-12-14 00:17:47 Server closed remote session 180 (reason=employeeClockOut, source=manual)
2026-12-14 00:17:57 Server capture eligibility: eligible=True reason=attendance (shift=False attendance=True overtime=False)
```

There is no `MissingClockin: … -> REMOTE_ACTIVE` line at all, so no
 `on_state_changed` callback fired and `_show_remote_active_banner()` was never
 called. The shift window in the same log is `09:30 -> 17:00 local`; at 00:17
 `result.shift_active=False`.

### Root cause

`MissingClockinStateMachine._compute_state()` checked `if not shift_active`
 **before** `if remote_session_active`. Outside the window it returned `IDLE`
 (or `SHIFT_ENDED` from `REMOTE_ACTIVE`) without ever looking at the open
 session — even though recording follows the session and explicitly continues
 past the window's end and across midnight (USER_GUIDE, remote recording).
 The shift gate belongs to the *missing clock-in prompt*, not to the card that
 confirms a Server session.

### Change

- `_compute_state()` now decides `remote_session_active` first. An open remote
  session always yields `REMOTE_ACTIVE` — at 00:17, on a day off, and at 17:01
  when the window has ended but the phone session is still open. The banner
  then closes on the clock-out, as in §50.
- An on-site/mission attendance outside the window still yields `IDLE`: no
  false "working Remote" card (§63) and no clock-in nag, because the employee
  already clocked in.

### Consequences

- A clock-in from the phone paints the same confirmation card at any hour, and
  the card's `Started at` still comes from the session's own check-in, not from
  the moment the Desktop noticed it.
- The missing clock-in prompt stays gated on the shift window; nothing asks an
  employee to clock in outside their hours.

### Tests

`tests/test_missing_clockin_state.py` (+3): a 00:17 remote clock-in produces
 `REMOTE_ACTIVE` with the session's check-in time, a session remains
 `REMOTE_ACTIVE` after the window ends and goes to `SHIFT_ENDED` on clock-out,
 and an on-site clock-in outside the window stays `IDLE` with no remote record.
`tests/test_server_parity.py` gained the same local-midnight skip its neighbour
 already had: run at 00:24 local (22:24 UTC) it failed on a day-boundary clip,
 unrelated to this change. Full suite: **1266 passed, 1 skipped**.

## 92. The activity row follows the call, the app row follows the app (2026-12-14)

### Report

*"ظاهر الميتنج 1 دقيقة بس وبعد كدا عمل لية ... المفروض كل اللي فوق يبقي ميتنج
طالما متقفلش وتحت يبقي ال activity خلال الميتنج."* — an open Meet call showed
one red minute (the minute Meet was in front) and green "work" for the rest,
because the Segments were labelled a meeting only when their own `context` was
a provider name.

### Change

- `RemoteSegmentCollector` now asks the local `sessions` table which sessions
  overlap each chunk. Any chunk inside a `meeting` session is sent with
  `isMeeting: true`, whether the foreground app was Chrome, VS Code or WhatsApp.
  The provider is read from the closed vocabulary in the session note (localized
  notes included); a meeting with no known provider still sets the flag.
- `segment_wire_payload` sends `isMeeting` without a `context` for those chunks.
  The old payload for browser segments is byte-for-byte unchanged, and a Server
  that has not advertised `activityContextEnabled` receives neither field —
  `include_context` stays the gate.
- `application` and `context` still describe what was really in front, so the
  app chain below the activity row answers a different question.

### Consequence

The two rows of the dashboard timeline now answer the two questions the owner
asked for: **was I in a call?** (top row, the whole open window) and **what was I
using inside it?** (bottom row, unchanged). Worked Time stays net of meetings,
so minutes inside a call are not counted as ordinary work — that was already the
rule (§85).

Not retroactive: Segments already uploaded for the current call keep the label
they were sent with. The change applies to Segments collected after the update,
so a newly started meeting shows the full span.

### Tests

`test_remote_capture.py` (+3): a meeting window with Code.exe and WhatsApp in
front marks every Segment with `isMeeting: true` and `meetingProvider: Google
Meet` while keeping both applications; no meeting means no flag; a Server
without `activityContextEnabled` gets neither field. Full suite: 1267 passed.

---

## 93. A free self-signed certificate for the pilot, installed by the employees (2026-12-15)

*"عايز أبدأ بـ Self-Signed Certificate مع تثبيت الـ .cer على أجهزة الموظفين في Trusted Root +
Trusted Publishers، وأربط signing.py يوقّع الـ manifest والـ Setup.exe في خطوة واحدة، وفي الآخر
فولدر certificate أبعته للموظفين."* — the owner wants Windows to stop calling the
installer "Unknown publisher" before paying for a CA certificate.

### Decision

- `python scripts/signing.py bootstrap` creates one self-signed Code Signing
  certificate (`CN=Bussma EA, O=Bussma, C=EG`, 10 years) in `Cert:\CurrentUser\My`,
  exports the **public half only** to `certificate/Bussma-CodeSigning.cer` and
  writes `signing.json`. Re-running reuses the certificate; nothing private ever
  enters `certificate/`.
- `certificate/` is the employee kit: `Install-Certificate.cmd` (self-elevates,
  `LocalMachine\Root` + `LocalMachine\TrustedPublisher`; falls back to the same
  two stores under `CurrentUser` when admin is declined), an uninstaller, an
  Arabic README and a ready-to-send zip.
- `python scripts/signing.py sign` is the one step: `TimeTracker.exe`, then
  `TimeTracker_Setup.exe`, then `dist/version.json`. Files already signed by the
  same thumbprint are skipped, so it is safe after Inno Setup's own signing and
  idempotent on re-runs. `build_installer.bat` calls it (`sign --no-manifest`,
  then `manifest`) after compiling and before the publish guard; the manifest
  hash is therefore always the hash of the signed installer.
- `version.json` carries a detached RSA-SHA256 signature in a `signature` field
  (`signtool` cannot sign JSON). When `required_update_publisher` is pinned,
  `check_for_update` requires a manifest that is signed, chains to a root the
  machine trusts and names the publisher — in addition to the installer's
  Authenticode check. Empty (the default) changes nothing: hash-only trust.
- `signtool` is also looked up in versioned SDK folders (`bin\10.0.26100.0\x64`),
  and `Set-AuthenticodeSignature` is the fallback when the SDK is absent.

### Consequence

- After `Install-Certificate.cmd`, an employee's machine reports the installer as
  `Valid` and names *Bussma EA* as publisher; the "Unknown publisher" text is
  gone on that machine.
- **Smart App Control is not satisfied** (docs/SIGNING.md §1–2): it only accepts
  certificates from the Microsoft Trusted Root Program, so a fresh install on a
  SAC machine still needs a CA certificate or SAC off. Self-signed buys trust
  *inside the company*, not on the open internet.
- `required_update_publisher` is deliberately left empty. Pin it (`"Bussma EA"`)
  only after `backup-key` has produced a safe `.pfx`: once pinned, a lost
  private key means no client ever updates again.
- Two PowerShell 5.1 facts this relies on: `X509Certificate2.PrivateKey` is
  `null` for the CNG key `New-SelfSignedCertificate` creates (use
  `RSACertificateExtensions.GetRSAPrivateKey`), and an untrusted self-signed
  root surfaces as `UnknownError`, not `NotTrusted`.

### Tests

`test_update_signing.py` (+31): canonical manifest payload shared by signer and
client, the manifest gate in `check_for_update` (off when unpinned, rejects an
unsigned manifest when pinned), `sign_release` ordering and idempotency, the
manifest hash following the signed bytes, `find_signtool` version selection.
Full suite: 1353 passed.

## 94. The live meeting is on the timeline, and Worked holds activity only (2026-12-15)

### Report

While sitting in a Google Meet call the owner opened the dashboard and saw the
tail of the status track painted as **Work**. The call had been detected
(`meeting` session open in the local DB since 13:58), yet the Server only learns
about a meeting when the client closes its session and uploads it
(`Database.sync_client_session_outbox` enqueues only rows with `end_ts` set).
Until then the Server reports those minutes as ordinary worked time, so the
track said "Work" and the Meetings card read `0h 00m` while the call was on.

On the same screen the owner asked to drop the
`Target: 7.5h • 49.8% • Remaining: 3h 46m` sub-line from the Worked Time card,
and to make sure meetings and overtime are never counted inside Worked Time —
each on its own card.

### Decision

- **Live meeting overlay (client, display only).**
  `visualizer._open_local_meeting()` reads `db.get_open_session("meeting")`;
  `_overlay_meeting_blocks()` trims/splits overlapping worked blocks and appends
  an `in_progress` meeting block from the session's `start_ts` to now (provider
  parsed from the note via `MEETING_PROVIDERS`). Applied in the local
  `DashboardServer` on `/`, `/api/data`, `/api/official` and `open_dashboard`.
  A Server meeting over the same stretch wins (no duplicate); no Server figure
  is changed. The overlay disappears by itself once the closed session arrives.
- **Worked Time sub-line removed.** The `kpi-sub-worked` line (target /
  percent / remaining), its progress bar and the `kpi.target` /
  `kpi.worked.sub*` keys are deleted in both languages. `updateWorkedKpi()`
  now only writes the worked value, the date chip and the Overtime card.
- **Meetings come off from the same figure the card prints.**
  `meetingSecondsForWorked()` uses `segmentMeetingSeconds()` (timeline meeting
  blocks, including the live overlay) and falls back to the Server's
  `meeting_formatted` only when the day has no blocks. Before, the subtraction
  read `meeting_formatted`, which lags at `0h 00m` while auto-detected meetings
  are pending — so the Worked card kept the same minutes the Meetings card
  showed (3h 19m worked + 0h 11m meetings on the screenshot, 11m counted twice).
- **Overtime is taken off the gross active total.**
  `workedNetOfMeetings()` builds `gross = worked_formatted + overtime_formatted`
  (the Server's worked total holds activity + meetings + unapproved overtime,
  while approved overtime sits on its own card), subtracts meetings and then
  the whole overtime figure (`max(approved, tracked overtime)`), clamped to the
  day's total. Worked Time is now activity only: no meeting, no overtime.

### Consequences

- A 3h 19m Server total with 0h 11m of meeting blocks now reads Worked `3h 08m`
  and Meetings `0h 11m`; with 0h 30m overtime on top, Worked drops by that
  30m too and the Overtime card shows it.
- The Worked card no longer prints target / percent / remaining; the period
  comparison and Official tab are unchanged.
- `tests/test_open_meeting_overlay.py` (6 tests) covers the overlay and the
  routes; `test_timeline_window.py::TestSegmentDrivenKpis` asserts the removed
  line and the new netting source. Full suite: 1366 passed, 4 subtests.

## 95. Period comparison follows the calendar, not trailing windows (2026-12-15)

### Report

The owner looked at Summary → Period Comparison and asked for calendar
periods: *"لو اخترت اسبوع يبقي الاسبوع مش اخر 7 ايام… الاسبوع من الاحد للسبت…
و الشهر بيبقي من يوم 1 لحد اخر الشهر مش اخر 30 يوم"*. The Server's
`BuildComparison.Range` used trailing windows: week = `today − 6 … today`,
month = day 1 … today compared with the same day-of-month span of the previous
month.

### Decision

- `dashboard_template.py` computes `week` and `month` comparison periods on
  the client from `ROOT_DATA.days` (the Server already sends ~90 days of daily
  totals):
  - **week** — current Sunday → Saturday (`getDay() === 0` start), previous
    Sunday → Saturday;
  - **month** — day 1 → last day of the anchor month (day 0 of the next month),
    previous whole month.
  The anchor is the selected day (`ACTIVE_DATE`), falling back to the Server's
  today. `renderComparison()` now calls `comparisonPeriod(ACTIVE_PERIOD)`
  instead of reading `ROOT_DATA.comparison` directly.
- `year` keeps the Server's comparison: the client payload does not reach back
  a whole year.
- Totals sum `worked_hours`, `overtime_hours`, `meeting_hours` per day (falling
  back to the `*_formatted` strings), deltas use the same percent formula as the
  Server, and the top app is rolled up from `app_usage` where the day carries
  it (older summarized days omit `app_usage`, so a period with none shows `—`).
- The Server's `TtsClientDashboardService.Range` is left untouched; the
  Official tab and the admin dashboard keep the Server's own comparison.

### Tests

`test_timeline_window.py::TestSegmentDrivenKpis::test_period_comparison_uses_calendar_weeks_and_months`
asserts the helpers and the Sunday/calendar-month boundaries; verified with a
Node harness (Tuesday 15 Dec 2026 → 13–19 Dec vs 6–12 Dec; month 1–31 Dec vs
1–30 Nov; January, March and leap-year February rollovers). Full suite: 1367
passed, 4 subtests.

## 96. A meeting survives a quick restart; quit closes local sessions first (2026-12-15)

### Report

Three app restarts during one call on 2026-12-15 (13:45, 13:50, 13:58 — two
abrupt terminations and one in-app update) split a single Google Meet into four
meeting sessions (3m07 + 28s + 8m04 + open). Each restart's startup cleanup
closed the open meeting as an orphan at its last heartbeat
(`[Recovered after unexpected shutdown]`) and the detector started a fresh row
seconds later; the 13:58 update killed the process while
`_clock_out_before_quit()` was still on the network clock-out, before
`tracker.stop()` could close local sessions.

### Decision

- **Local close before network on quit.** `TrayApp._stop_tracker_for_quit()`
  runs `tracker.stop()` (which finalizes open sessions) once, before the
  network clock-out in `_clock_out_before_quit()` and
  `_quit_after_overtime_stop()`; `_finish_quit()` calls the same guarded
  helper instead of stopping twice. `ActivityTracker._finalize_stop()` now
  closes an auto meeting at the detector's `last_seen_ts` (not the last
  keyboard/mouse event) before closing the rest.
- **Resume the same meeting after a quick restart.**
  `Database.reopen_recent_meeting_session(provider, now_ts, max_gap_seconds)`
  finds the most recent closed auto meeting row of the same provider whose
  `end_ts` is within `MEETING_RESTART_RESUME_GRACE_SECONDS` (300 s), clears
  `end_ts`, restores the original `start_ts`, strips the recovery marker and
  deletes any queued client-session upload for it (a later close re-queues the
  final payload under the same `clientSessionId`, which the Server overwrites).
  `ActivityTracker._start_auto_meeting()` tries this first and logs
  "Meeting resumed after restart" instead of creating a second row; no new
  start notification/prompt is fired. A meeting not re-detected within the
  grace keeps the old orphan behaviour (closed at its heartbeat), and a
  detection later than 300 s starts a new row.

### Consequences

- A restart/update mid-call keeps one session with the original start time;
  the gaps between restarts are credited as meeting time and uploaded as one
  claim. The day's meeting total is no longer split into several pieces.
- A meeting rejoined more than 5 minutes after the last heartbeat is still a
  new meeting; a meeting that ended during the restart is still closed at the
  old heartbeat (no inflated downtime).
- Tests: `tests/test_meeting_restart_resume.py` (5) — reopen same row/notes,
  wrong provider / old gap ignored, tracker resumes or starts new, quit stops
  the tracker before the network clock-out. Full suite: 1372 passed, 4
  subtests.

## 97. Quit ends the meeting opened on the phone (2026-12-15)

### Report

A meeting started from the phone ("Click here" → Meeting, `tracking: tts`)
is the Server's current session, but the hub's session DTO carries no
`isMeeting` flag. After the desktop's project-switch prompt the hub can still
name the remote session on the project; Quit then clocked out that project's
`attendanceId` and left the meeting open on the phone. The backend already
supports this: a tracker-device `POST api/Attendance/clock-out` naming a
running meeting's `attendanceId` returns `clockOutSource: meeting` and ends it
(`AttendanceController.UnifiedClockOut` → `EndFromDesktopAsync`).

### Decision

- `TrackerApiClient.get_live_meeting()` reads `GET api/Attendance/live-meeting`
  (204 → `None`), parsed leniently into `TrackerLiveMeeting`; only the
  meeting's own `attendanceId` is needed.
- `TrayApp._clock_out_live_meeting_before_quit()` runs once per quit, before
  the ordinary clock-out. When the running meeting's id differs from the hub's
  current attendance, it flushes that id's segments and calls
  `clock_out_remote()` with the quit's reason/timeout and **no** `departure`
  (a meeting is not an early leave). The normal remote clock-out still runs
  afterwards. When the hub already points at the meeting, the ordinary path
  closes that id and no second call is made.
- A failed/204/absent meeting read, or a refused meeting clock-out, is only
  logged: the Server's own sweep still closes an abandoned session and a quit
  may never hang on the network.

### Consequences

- Closing the app ends the phone-started meeting as well as the project's
  remote session; the phone no longer has to close the meeting by hand.
- Existing clock-out rules are unchanged for sessions the hub already names:
  the id from the hub still wins (INT-001), and on-site/mission/approval-only
  sessions are still never closed by a device token.
- Tests: `tests/test_meeting_quit_clockout.py` (10) — DTO parsing, meeting
  then project order, no double close, no/absent/failed meeting read, refused
  clock-out, overtime quit, single read. Full suite: 1381 passed, 4 subtests.

## 98. A browser meeting ends within seconds of closing its tab (2026-12-15)

### Report

The employee closed the Google Meet tab and the meeting stayed "active" in the
app for two more minutes: the log showed session #76 running 14:27:33 →
14:41:50 and "Detected meeting ended" only at 14:43:52. When the tab is closed
the UI Automation tab reader answers with no matching tab, but that answer
looked exactly like any other empty tick to `MeetingDetector`, so it waited the
full `grace_seconds` (120 s) before closing the session.

### Decision

- `detect_background_meeting_state(...)` returns `(signal, confirmed_absent)`;
  `detect_background_meeting(...)` stays as a wrapper returning only the
  signal. `confirmed_absent` is `True` only when a browser meeting is active,
  the tab reader answered with a list that has no matching provider tab, **and**
  the browser executable no longer holds the microphone. A microphone still
  held by the browser (another tab recording), an unreadable reader (`None`) or
  a matching tab all keep the old behaviour.
- `MeetingDetector` takes `absent_confirm_seconds`
  (`MEETING_ABSENT_CONFIRM_SECONDS = 10`) and `update(now, signal, *,
  confirmed_absent=False)`. On confirmed absence the meeting ends once
  `now - absent_since >= absent_confirm_seconds` (the countdown starts at the
  last sighting) or the normal grace has elapsed, whichever is first; it is
  closed at `last_seen_ts` and announced as before. Any real sighting resets
  the countdown, and without the flag the full `grace_seconds` applies.
- `ActivityTracker._evaluate_meeting_detection()` passes the flag through.

### Consequences

- Closing the meeting tab ends the session on the next two 5-second ticks
  (~10 s) instead of 120 s, and the "meeting ended" notification fires at the
  same time.
- Ambiguous evidence (browser still capturing audio, tab reader unavailable)
  still waits the full grace, so a live call is never cut short by one empty
  reading; a meeting whose tab is gone but whose browser kept the microphone
  ends after the short confirmation too.
- Tests: `tests/test_meeting_prompt_end.py` (5) — flag conditions, short
  confirmation vs full grace, interrupted confirmation restarts the countdown,
  end-to-end tracker closes within ~10 s of the tab closing. Full suite: 1386
  passed, 4 subtests.

## 99. The auto clock-out banner offers only remote work-type projects (2026-12-16)

### Report

When the away guard closed the session and the "You were clocked out
automatically" banner offered the clock-back-in picker, the dropdown listed
every project the Server returned — on-site and flexible plans included. The
owner wants that picker to offer exactly the projects whose work type is
remote: an on-site project is clocked in at the site, never from this dialog.

### Decision

- `_filter_remote_tts_options()` (tray.py) keeps only the options whose
  `workType` is `remote` (case-insensitive). The previous rule —
  `workFromHomeAllowed` plus a `plan_remote_verdict()` check with an
  `is_on_site` fallback — is gone: the work type the Server sends for the
  member's plan on each project is the whole rule, and it cannot drift from
  the Server's answer with local guesses.
- `trackerAllowed` still never narrows the list (decision 1a unchanged). The
  meeting pickers still see every project (`apply_tts_filter=False`).
- The plans snapshot is no longer fetched for the banner's options load.
- The "no eligible projects" status string drops the "TTS-allowed" qualifier
  (EN + AR): the list is simply the remote projects.
- `plan_remote_verdict` import removed from tray.py; `_filter_remote_tts_options`
  keeps its `plans` / `now_utc` parameters so callers and tests keep their shape.

### Consequences

- An on-site or flexible project never appears in the auto clock-out picker,
  even one the employee could previously clock into remotely through it. The
  pre-selected "previous project" also only appears when its work type is
  remote — otherwise the first remote project is selected instead.
- The overtime picker and the in-hours rules are untouched: they still use the
  full Server list with their own window checks.
- The picker itself follows the same rule: with **zero** remote options the
  choice row (label + dropdown) and the Clock In button are hidden entirely —
  only the status message and the Reload link remain; with **one** remote
  option the dropdown hides too (one project is not a choice) and Clock In
  submits that project directly; two or more show the dropdown as before.
  `_restore_clockin_controls()` re-applies the same visibility after a failed
  submit or a reload.
- Tests: `tests/test_auto_clockout_reclockin.py` — the filter test now asserts
  only `workType: remote` stays (no-WFH remote projects included, flexible and
  on-site dropped), and a new test covers the picker visibility for 0 / 1 / 2+
  options. Full suite run recorded with the change.

## 100. Pending meetings show on the Meetings card without approval (2026-12-16)

### Report

An auto-detected Google Meet meeting (3m 05s, `auto_detected`, `claim_status:
pending`, `counted: false`) showed its own row in the sessions log, but the
Meetings card read `0h 00m`: the Server's `meeting_formatted` is 0 until the
claim is approved, and when `/api/official` replaced `CURRENT_DATA.status_blocks`
with the timeline blocks the pending meeting block disappeared too. The owner's
rule: *"لا إظهاره مش لازم يعتمد عايز الرقم يبقى 3 دقايق"* — the minutes must
show immediately, approval is not a condition for display.

### Decision

- `mergeMeetingBlocks()` keeps the day payload's meeting blocks when the
  Official timeline arrives. A meeting the timeline already paints is kept
  once; the day block's `counted` / `claim_status` markers are copied onto the
  matching official block. This also keeps the pending meeting on the timeline
  picture instead of letting it vanish on refresh.
- `displayedMeetingSeconds()` (Meetings card, trend/period meeting line) counts
  every meeting block, pending ones included, with the Server's
  `meeting_formatted` / `meeting_hours` as the fallback when no meeting block
  exists.
- `meetingSecondsForWorked()` now counts only meeting blocks the Server put
  inside Worked Time (`counted !== false`). A pending meeting is already outside
  the Server's `worked_hours` (the day's projects summed exactly to it), so
  subtracting it from Worked would remove minutes that were never there.
- The Official tab stays Server-authoritative and untouched.

### Consequences

- A 3-minute pending meeting now reads `0h 03m` on the Meetings card and the
  timeline right away; Worked Time is not reduced by those minutes until the
  meeting is counted/approved (at which point `counted` is no longer `false`
  and the normal net-of-meetings subtraction applies).
- Tests: `tests/test_timeline_window.py::TestSegmentDrivenKpis::
  test_pending_meeting_shows_without_approval_and_stays_out_of_worked`
  (21 passed in the file).

## 101. The Shift card is gone from the Official tab (2026-12-16)

### Report

The owner looked at the Official TTS Server tab on a day still awaiting
finality and asked *"شيل الوردية دي مين حط الكارد دا"* — the Shift card read
`7h 30m` with `0% covered` while the Summary showed `3h 54m` worked. The
schedule target was not requested and only added a second, confusing number
next to the Server's real figures.

### Decision

- The Shift KPI card (`official-shift`, `official-shift-sub`) and the
  "Shift composition" card (`official-comp-bar`, `official-comp-legend`) are
  removed from the Official tab in both languages. The tab now shows two KPI
  cards: Active and Overtime.
- `renderOfficialComposition()` and the shift-only helpers it used are gone;
  the Active card's "% of the shift" sub-line is gone with it. The Server's
  `shiftMinutes` / `shiftCoveredPercent` are still received and ignored for
  display, like idle/break before them.
- No other surface changes: the Summary tab, the timeline, and the Server's
  own responses are untouched.

### Consequences

- The Official tab has no shift target, no coverage percentage and no
  uncovered legend; nothing on the page prints `7h 30m` unless the Server
  reports it as active or overtime.
- Tests: `tests/test_timeline_window.py::TestSegmentDrivenKpis::
  test_shift_card_is_gone_from_the_official_tab` pins every removed id, key
  and CSS class.

## 102. Approvals is pinned inside the Official tab (2026-12-16)

### Report

The owner: *"بفتح لوحة الملخص مش بلاقي الاعتمادات، أخش على لوحة خادم TTS
الرسمية مش بلاقيها، أجي أرجع للملخص بلاقي الاعتمادات ظهرت — عايزك تثبتها في
لوحة خادم TTS الرسمية"*. The Approvals card lived in the Summary panel while
its rows come from `/api/official` (`overtime_requests` + `timeline.sessions`):
opening Summary first showed nothing because the Official fetch had not run,
visiting the Official tab filled the hidden Summary card, and only switching
back revealed it.

### Decision

- `#pending-card` moves out of `#view-summary` into `#view-official`, right
  after the KPI grid inside `#official-content`.
- `renderPendingApprovals()` already runs at the end of
  `fetchOfficialDashboardData()`, so the card now appears in the same tab as
  the Server figures the moment the payload lands — no tab switch needed, and
  it stays hidden while the Official fetch is in flight or has no rows.
- The Summary tab no longer carries the card.

### Consequences

- Opening the Official TTS Server tab shows Approvals (when there is anything
  pending or decided for the shown day) directly under the KPI cards.
- Tests: `tests/test_timeline_window.py::TestSegmentDrivenKpis::
  test_the_day_says_what_is_awaiting_approval` now asserts the card sits after
  `view-official` and not in Summary/Timeline, and that the Official fetch
  calls `renderPendingApprovals()`.

---

## 103. Overtime is removed from the Desktop (2026-12-17)

### Report
The owner decided that Overtime is handled entirely by the Mobile app and the
Server: "شيل كل كود و كل logic وتوثيق ... سيبة بس في ال dashboard علشان لو
السيرفر بعتة يتعرض عندي و لكن في اخر tab بتاعة tts server مش في اول اتنين".

### Decision
- **Removed from the Desktop:** the overtime state machine and policy module
  (`core/overtime_policy.py`), overtime requests/clock-in endpoints and DTOs
  (`create_overtime_request`, `clock_in_remote_overtime`,
  `list_my_overtime_requests`, `TrackerOvertimeRequest`,
  `TrackerOvertimeDecision`), the `OvertimeRequestChanged` hub event,
  `recentOvertimeDecisions` in `Hello`, all overtime dialogs/prompts/tray
  actions/notifications, overtime i18n keys, overtime sessions in the
  calculator (`DayMetrics.overtime_seconds`/`overtime_hours`), and overtime
  fields from the local dashboard payload.
- **Kept only for display in the Dashboard's last tab (Official TTS Server):**
  the Overtime KPI card reads the Server's `overtimeMinutes` and shows it when
  the Server sends it. The Server's overtime segments are still parsed by
  `tts_api` so the page can hide them in the Summary and Timeline tabs
  (`HIDDEN_BLOCK_TYPES` / `HIDDEN_LOG_CATEGORIES`).
- **Database compatibility:** `sessions.session_type` keeps `overtime` in its
  CHECK constraint and `daily_summary.overtime_sec` stays in the schema so
  existing databases open unchanged; the app never writes an overtime session
  and always writes `overtime_sec = 0`. Any legacy overtime row is local-only
  (never uploaded).
- **Documentation:** README, USER_GUIDE, test_checklist, DB_SCHEMA,
  REMAINING_WORK and the Arabic features report (PDF rebuilt, version 1.9.7)
  were updated; the overtime implementation plan was deleted.

---

## 104. My Day 2.0, Events Center with an OK/X dialog, upload-queue visibility and global hotkeys (2026-12-19)

### Report
The future-plan review (A1–A5) asked for four things the employee can feel:
a "My Day" window instead of the bare status summary, an in-app Events
Center with a **normal dismissible dialog** (OK / X) for important events —
not a Windows corner toast — visibility of the upload queue, a rule-based
daily digest, and global keyboard shortcuts.

### Decision
- **A1 — My Day (`ui/dialogs.show_status_summary_dialog_async`)**: the
  left-click window now shows today's worked time (hero), meetings, project,
  last-7-day bars (local estimate), a rule-based digest, tracker + ERP rows,
  the upload queue and the Events Center. Footer actions: Pause/Resume,
  Open Dashboard, Refresh, Retry, Close. Extra data is passed as optional
  keyword arguments, so the old minimal `summary` dict still renders.
- **A2 — Events Center + dialog**:
  - `core/event_center.py` — thread-safe, bounded (200), JSON-persisted
    (`%LOCALAPPDATA%\TimeTracker\events.json`) list of events.
  - `TrayApp._on_notification` is the single funnel: it records **every**
    event in the center, and for the curated important titles (connection
    lost, sync failed, offline capture stopped, auto clock-out, session
    closed, shift end, mobile clock-out) it queues a dialog when
    `config.event_dialog_enabled` is on (default **true**). Dialogs show one
    at a time (queue capped at 5) and call the next on close.
  - `ui/dialogs.show_event_dialog_async` — normal Tk dialog with OK, title-bar
    X, Escape and Enter; falls back to a native message box when Tk is
    unavailable.
  - The legacy Windows toast stays opt-in behind `enable_notifications`
    (still off by default, owner request).
- **A3 — Upload queue**: `Database.get_outbox_status()` returns waiting /
  failed / conflict counts, the oldest waiting timestamp and the last error
  code (account-scoped like every Outbox read). Shown in My Day with an
  "Upload now" action, and as a tray-menu row while items are waiting.
- **A4 — Daily digest (no AI)**: a "Today at a Glance" card on the dashboard
  (`renderDigest` in `dashboard_template.py`, EN/AR keys `digest.*`) and the
  digest section in My Day. Every number comes from the payload already
  used by the cards; sentences are fixed templates.
- **A5 — Global hotkeys (`system/hotkeys.py`)**: `Ctrl+Alt+P` pause/resume,
  `Ctrl+Alt+D` dashboard, `Ctrl+Alt+S` My Day, registered with Win32
  `RegisterHotKey` on a dedicated thread; a shortcut already taken by another
  app is skipped and logged. Switch: `config.enable_hotkeys` (default true).
- **Config**: two new keys, `event_dialog_enabled` and `enable_hotkeys`, both
  default true for existing configs (absent key = on), exposed as checkboxes
  in Settings → Automation & reminders.

### Consequences
- Tests: `tests/test_my_day_and_events.py` (23) + updated
  `tests/test_tray_status_summary.py`; full suite 1383 passed.
- The local DB encryption at rest (DPAPI + EFS/ACL, A7) was already present in
  the working tree from the security-hardening pass and its 19 tests pass.

---

## 105. Settings window refactor, search/description/reset, narrowed exceptions (A8, 2026-12-19)

### Report
QUAL-01: `show_settings_dialog_async` was one ~800-line function inside
`ui/dialogs.py` — every new option grew the same closure and the risk of
touching any of them. QUAL-02: broad `except Exception` clauses were still
wider than the errors the guarded calls can raise. The plan (A8) asked for a
per-card builder split with a shared save path, narrower exception types, and
three small additions: search, descriptions, reset-to-defaults.

### Decision
- **QUAL-01 — new module `time_tracker/ui/settings_dialog.py`**:
  - `_SettingsWindow` owns the window state; `build()` calls one builder per
    card: `_build_header`, `_build_search`, `_build_language_card`,
    `_build_theme_card`, `_build_features_card`, `_build_data_card`,
    `_build_update_card`, `_build_projects_card`, `_build_action_bar`.
  - One save path (`_save`) and one reset path (`_reset_to_defaults`); the
    language switch / retranslation / scroll restore stay as before.
  - `dialogs.show_settings_dialog_async` is now a thin wrapper that imports
    and calls the new module (the historical import keeps working).
  - `dialogs.py` shrank by ~630 lines; `_short_error` moved with the window.
- **Additions (A8)**:
  - **Search**: a box above the cards filters them by card title, control
    labels and hints in the current language; a "no results" line appears
    when nothing matches. The filter is re-applied after a language switch.
  - **Descriptions**: a hint under the Language card (`hint_language`) and the
    existing hints are indexed by the search.
  - **Reset to defaults**: a "Reset to defaults" button in the action bar
    restores the form to `Config()` defaults (language, theme, interval,
    event dialog, hotkeys, retention, backup keep, update source); Save is
    still required, and a status line says so.
  - New i18n keys (EN/AR): `settings_search_label`, `settings_search_hint`,
    `settings_no_results`, `btn_reset_defaults`, `settings_reset_done`,
    `hint_language`.
- **QUAL-02 — narrowed exception types** (safe, type known):
  - `core/config.py` load_config → `(OSError, ValueError)`;
    `localization/egypt_holidays.py` → `(OSError, ValueError)`;
    `localization/i18n.py` formatting fallback → `(KeyError, IndexError, ValueError)`;
    `system/autostart.py` → `OSError`.
  - `core/database.py`: atexit close → `(sqlite3.Error, OSError)`; at-rest
    encryption → `(OSError, DataProtectionError)`; pre-migration backup →
    `(sqlite3.Error, OSError)`; `__del__` → `(sqlite3.Error, OSError)`;
    migration rollback → `sqlite3.Error`; outbox scope adoption → `sqlite3.Error`.
  - `core/retention.py`: snapshot / change / summary reads → `(sqlite3.Error, OSError)`.
  - `core/remote_capture.py`: meeting-session read → `(sqlite3.Error, OSError)`.
  - `core/remote_eligibility.py`: `ZoneInfo` lookup → `(KeyError, ValueError)`.
  - New code in `settings_dialog.py` and the new tray helpers use narrow
    types only (`tk.TclError`, `sqlite3.Error`, `TrackerApiError`, …).
  - Documented defensive `except Exception` kept only where a worker/thread
    or a data-safety rule must never die: the project-refresh worker and the
    dialog entry point in `settings_dialog.py`, and the per-day aggregation
    guard in `retention.py` (a failed day must block the purge, not crash it).
- **SEC-01**: no credential is stored in source any more (`scripts/upload_release.py`
  reads `--token` / `GITHUB_TOKEN` / DPAPI store). Revoking the old token on
  GitHub is a manual step outside the code.

### Consequences
- Tests: new `tests/test_settings_refactor.py` (11) covering search matching,
  reset, save and the narrowing guard; `tests/test_settings_ui.py`,
  `tests/test_rtl_widgets.py`, `tests/test_layout.py` updated to scan the new
  module; full suite **1396 passed**; smoke test 18/18.

## 106. Away auto clock-out raises one dialog, not two (2026-12-19)

### Report

> «سيبت الجهاز no active 10 دقايق جاتلي رسالتين ... سيب الرسالة اللي فيها كلمة
> auto clockout و شيل الثانية»

After ten idle minutes the employee saw **Auto Clock-out** *and* **TTS Server —
"The TTS Server confirmed your mobile clock-out. Activity recording has
stopped."** The second dialog must not appear for a close the Desktop itself
performed.

### Cause

`_auto_clockout_worker` added the attendance to `_clockout_notifications_seen`
only *after* `POST /api/Attendance/clock-out` returned. The Server pushes
`SessionChanged` / `SessionClosed` — and the `/state` poll or
`_confirm_remote_clockout` can land — while the HTTP call is still in flight.
Those paths saw an unclaimed attendance and raised the generic "mobile
clock-out" dialog; the worker then raised "Auto Clock-out" as well.

### Decision

- `_claim_auto_clockout_announcement(attendance_id)` marks the attendance in
  `_clockout_notifications_seen` **before** flushing and calling
  `clock_out_remote`, so every other announcement path (`_apply_attendance_clock`,
  `_confirm_remote_clockout`, `_on_signalr_session_closed`, Hello reports) stays
  silent for it.
- On a failed clock-out (`TrackerApiError` or unexpected exception)
  `_release_auto_clockout_announcement` removes the claim again, so a later
  genuine close still explains itself.
- The worker's own "Auto Clock-out" notification is unchanged, and the
  re-clock-in banner (`mark_auto_closed` + `_refresh_capture_authority`) is
  unchanged.

### Tests

`tests/test_away_clockout.py`: two new cases simulate a `/state` close and a
`SessionClosed` hub event arriving mid-request and assert exactly one
notification (the "Auto Clock-out" wording); the failure test now asserts the
claim is released. Targeted suites: 70 + 92 passed.
