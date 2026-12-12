# TimeTracker Quality & Acceptance Test Checklist

This checklist covers the current TTS Server-controlled Desktop client. The
Server is authoritative for attendance, shifts, official work totals, projects,
and work targets. The client records only inside a fresh active attendance
(clock-in) session and owns no local targets.

Run the automated suite:

```cmd
cd timetracker
python -m compileall -q time_tracker tests scripts
python -m pytest tests -q
```

Latest verified result: **1180 passed** (2026-12-12).

---

## Acceptance Criteria Matrix

| # | Acceptance Criterion | Automated Coverage | Status |
|---|---|---|---|
| **1** | Capture requires an active Server attendance, not just a shift or overtime request | `test_attendance_boundaries.py::test_shift_eligibility_alone_cannot_authorize_capture`, `test_overtime_eligibility_alone_cannot_authorize_capture`, `test_evaluate_capture_policy_requires_attendance` | **PASS** |
| **2** | No clock-in means no recording and a zero Today Total | `test_attendance_boundaries.py::test_no_clock_in_means_no_recording_even_when_eligible`, `test_tracking_clock.py::test_no_clock_in_keeps_the_today_total_at_zero` | **PASS** |
| **3** | Clock-out stops recording immediately and finalizes the local total | `test_attendance_boundaries.py::test_clock_out_stops_recording_immediately`, `test_tracking_clock.py::test_clock_out_stops_presence_and_keeps_the_finalized_total` | **PASS** |
| **4** | Pause is unavailable before clock-in, after clock-out, or when not recording | `test_audit_fixes.py::TestPauseFlag` (`test_pause_is_unavailable_without_clock_in`, `test_pause_is_unavailable_when_not_recording`), `test_attendance_boundaries.py::test_pause_menu_is_disabled_before_clock_in` | **PASS** |
| **5** | Pause works during valid attendance; Resume requires the same active attendance | `test_audit_fixes.py::TestPauseFlag::test_pause_creates_flagged_session`, `test_resume_is_available_during_active_attendance`; `test_attendance_boundaries.py::test_pause_menu_is_enabled_while_recording_in_attendance` | **PASS** |
| **6** | Clock-out clears Pause/Resume and closes only the pause session | `test_audit_fixes.py::TestPauseFlag::test_clock_out_invalidates_pause_state` | **PASS** |
| **7** | Startup/recovery cannot bypass attendance or revive a persisted pause | `test_attendance_boundaries.py::test_recovery_cannot_revive_pause_or_capture_without_attendance` | **PASS** |
| **8** | Tray Today Total is 0 before clock-in and reflects only attendance-bound capture afterwards | `test_tracking_clock.py::test_no_clock_in_keeps_the_today_total_at_zero`, `test_clock_in_shows_the_authoritative_today_total`, `test_tray_summary_reads_the_gated_total` | **PASS** |
| **9** | No client daily/weekly/monthly target, progress, or remaining-hours calculation | `test_attendance_boundaries.py::test_no_client_work_targets_or_calculations`, `test_tracking_clock.py::test_client_does_not_duplicate_server_daily_and_weekly_summaries`; calculator/retention tests updated | **PASS** |
| **10** | "Open Data Folder" and its callback are absent; diagnostics/log access and the database remain | `test_attendance_boundaries.py::test_open_data_folder_is_not_exposed_in_the_ui` | **PASS** |
| **11** | No client-side Excel/CSV/PDF report generation, and no Target/Progress/Remaining KPI in the tray, the dashboard or any output | `test_attendance_boundaries.py::test_no_client_work_targets_or_calculations`, `test_retired_features.py::test_retired_local_workflow_methods_are_not_exposed`, `test_improvements.py::TestProposal2DashboardServerAndApi` | **PASS** |
| **12** | Live Server and official target figures are not invented locally | `test_tracking_clock.py` clock gating; `test_autostart_gate.py` policy tests | **PASS** |
| **13** | Overtime is refused while any session is open, and inside the project's working hours | `test_overtime_policy.py` (window, day off, night shift, unknown plan, option split), `test_tray_overtime.py::test_start_is_refused_while_a_session_is_already_open`, `test_picker_skips_a_project_that_is_inside_its_working_hours`, `test_submit_refuses_when_the_working_day_started_meanwhile` | **PASS** |

---

## Manual Scenarios

### A. Before clock-in
1. Sign in and reach the tray.
2. Confirm Today Total is `0h 00m`.
3. Confirm **Pause Tracking...** is disabled.
4. Generate input for a few minutes.
5. Confirm the local database has no new activity for this period and the total stays 0.

### A2. Missing Clock-in prompt: hide, come back, opt out
1. Open TTS inside shift hours without clocking in. Confirm the warning banner appears.
2. Press **✕** (or Escape). Confirm the banner closes and does *not* return on the next
   Server poll, and the log shows `MissingClockin: Banner dismissed`.
3. Restart TTS inside the same shift. Confirm the banner stays hidden.
4. Clock in on the mobile app. Confirm the green **"You are now working Remote"** banner
   replaces the prompt and the dismissal is cleared (`missing_clockin_dismissed.json` gone).
5. While a shift is running with no clock-in, confirm the tray menu offers
   **Clock-in — check again**. It must appear after **✕** and after
   **I don't want to record work**.
6. Choose it with no clock-in: the banner returns with "Clock-in not found yet".
7. Choose it after clocking in on the phone: the banner turns green and recording starts.
8. Choose **I don't want to record work** → confirm the banner closes, nothing is recorded,
   and the tray entry from step 5 is still there.

### A3. The work-day window is the one that contains now
1. On a plan that crosses midnight (the field account is 21:30-17:00 Cairo), open TTS at
   16:00 without clocking in. Confirm the banner appears, and that the log shows
   `Shift window: <yesterday> 21:30 -> <today> 17:00 local (plans=1, remote_only=True,
   hello_shift_date=…)` — the window that began **yesterday**, not tonight's.
2. At 18:00 (the real gap between 17:00 and 21:30) confirm no banner appears, and the
   log shows the upcoming window instead.
3. Confirm `Shift window: none (plans=…, remote_only=…, hello_shift_date=…)` appears
   only when no window can be resolved, and that the line names which input was
   missing. That line is the only evidence a silent banner leaves behind.

### B. Clocked in
1. Clock in through ERP/Mobile until the Server reports active attendance.
2. Confirm the tray total starts incrementing from local captured activity.
3. Confirm **Pause Tracking...** is enabled while recording.

### B2. On-site clock-in must stay quiet
1. Clock in on the mobile app for a project whose attendance plan is **on site**
   (`on_site`, not remote).
2. Confirm **no** green "You are now working Remote" banner appears — not on the
   clock-in, not after a restart, and not after pressing **Clock-in — check again**.
3. Confirm the tray menu says recording is off (no open Remote session) and that
   nothing is captured locally, while the Server still counts the time.
4. Confirm the log shows `MC: NON_REMOTE_ACTIVE — open attendance <id> is not a
   remote session` and never `MC: REMOTE_ACTIVE started` for that attendance.
5. Clock in remotely afterwards. Confirm the green banner appears, with the
   project name and a **Duration** that matches the session (not `00:00:00`).

### B3. Overtime is only for the hours outside the project's schedule
1. Clock in on the mobile on a project whose plan runs, say, 13:00-17:00 and open the tray menu.
   Confirm **Start Remote Overtime** shows the clocked-in message
   ("You are clocked in on … Clock out first") and that no project picker opens.
2. Clock out. At 15:00 (inside 13:00-17:00) press **Start Remote Overtime**. Confirm the dialog
   says *"This is working time: {project} (13:00-17:00)"* and no picker opens.
3. With two projects — one inside its hours, one outside — confirm the picker offers **only** the
   one outside, and the log lists the skipped project
   (`Overtime picker: 1 project(s) inside their working hours now: …`).
4. Repeat at 12:30 and at 18:00 (outside the window). Confirm the picker opens and the request is
   filed normally.
5. Open the picker at 12:58 and submit at 13:05. Confirm the submit is refused with the same
   working-hours message and that no `POST overtime-requests` was sent (log + Server audit).
6. On a day off (no working window), confirm the picker opens at any hour.

### C. Pause and Resume
1. Choose **Pause Tracking...** and a duration.
2. Confirm activity stops and the icon shows Paused.
3. Confirm the menu now offers **Resume Tracking**.
4. Resume and confirm recording continues inside the same attendance.
5. Clock out while paused and confirm the pause is gone, Resume is unavailable, and no new events are recorded.

### D. Clock-out
1. Clock out while recording.
2. Confirm recording stops immediately and the finalized local total remains visible for the attendance session.
3. Confirm Pause/Resume are unavailable and no popup appears afterwards.
4. While the shift window is still open, confirm the green **"You are now working Remote"** banner
   closes at the clock-out (its duration must stop with it), the log shows
   `MC State: REMOTE_ACTIVE -> NON_REMOTE_ACTIVE -> CLOCKED_OUT` (two lines: the open
   attendance is first seen as a non-remote one, then as closed — one step for the user,
   and no banner appears in between), and no "you opened TTS without clocking in" banner
   replaces it.
5. Clock in again later in the same shift and confirm the banner returns and time is recorded.

### D2. Automatic clock-out after ten minutes away
1. Clock in on the mobile and confirm the tray shows the green Remote Active banner.2. Leave the keyboard and mouse untouched. Confirm the icon turns **Idle** at the Server's
   idle threshold (3 min by default), and that nothing is closed yet.
3. At **ten minutes** confirm the log shows `AwayClockOut: closing attendance <id> after ~600s away`,
   then `AwayClockOut: attendance <id> closed after 600s away` — **not** `clock-out rejected`.
   The notification **"Auto Clock-out"** appears with the "no activity for 10 minutes" wording,
   the green banner closes, and the local total stops. Nothing is closed at five minutes any more
   (it was ten minutes instead of five since 2026-12-09).
   If the log says `clock-out rejected (http_error)`, read the message: it names the refused field
   (a bare "One or more validation errors occurred." means the client is not reporting them).
4. Return to the machine. Confirm the warning banner says **"You were clocked out automatically"**
   (not "you opened TTS without clocking in") and asks for a clock-in from the mobile.
5. Clock in again on the mobile, press **I clocked in — Retry**, and confirm the green banner
   returns and recording resumes.
6. Press **Win+L** and wait. Confirm the countdown starts at the *lock*, not from the 30-minute
   idle floor: the session closes ten minutes after the lock, not immediately.
7. Come back before ten minutes and confirm nothing was closed (the timer resets on any input).
8. While clocked in, quit TTS (or shut the machine down) and reopen it after five minutes.
   Confirm that if the Server closed the session (`autoClockOut`) the prompt is shown on return,
   and that a *manual* clock-out on the phone (or the Server's end-of-day close) stays silent.
9. Stop the Server (or block the network) while clocked in and away. Confirm the client logs the
   failure, shows **"Auto Clock-out"** with the "could not clock you out" wording once, keeps the
   session open, and retries no more than once a minute.
10. Join a Teams/Zoom call and leave the keyboard alone for twelve minutes. Confirm nothing is closed
   (the tracker reports an open meeting session), and that the ten minutes start again after the
   call ends.

### D3. Quit closes the session
1. Clock in on the mobile and confirm the green banner.
2. **Quit** TTS from the tray menu. Confirm the log shows
   `Quit: closing attendance <id> before exit.` then `Quit: attendance <id> closed`, and that the
   mobile shows the session **closed at the quit time** (not five minutes later).
3. Reopen TTS. Confirm the warning banner says **"You were clocked out when TTS closed"** — not the
   "no activity for 10 minutes" wording, and not "you opened TTS without clocking in".
4. Clock in again on the mobile and confirm recording resumes.
5. Quit while the Server is unreachable (block the network). Confirm the app still exits within a
   few seconds, the log shows `Quit: clock-out failed (…)`, and the session is closed by the Server
   later.
6. Start **overtime**, then Quit and accept the "stop overtime and quit?" prompt. Confirm the log
   shows `Quit: closing attendance <id> before exit.` (with the quit reason, not "Stopped overtime
   from TTS Desktop"), the app exits promptly even with the network blocked, and the next start
   explains the close with "You were clocked out when TTS closed".

### E. Targets and raw-data access
1. Open Settings and confirm there is no Daily/Weekly/Monthly target field.
2. Open the tray menu and confirm there is no `Open Data Folder` item.
3. Confirm `Open Log Folder` and `Create Diagnostics Bundle...` still work.
4. Confirm the tray summary and the dashboard show no Target, Progress, or Remaining figure.
5. Confirm the client produces no Excel/CSV/PDF report of its own — official exports come from the Server.

### F. Active-presence cadence (Server ceiling, desktop override)
1. Sign in and clock in. Confirm the "Are you still working?" prompt appears after
   `presenceCheckMinutes` minutes of *no input* — not after the local
   `active_check_interval_min` value. The log line
   `Presence check: every N min (organization=…, desktop override=follow, …)` confirms it.
2. Ask the Server admin to change `presenceCheckMinutes` for this employee, then change *any*
   setting so a `SettingsChanged` event arrives. Confirm the next prompt follows the new interval
   without restarting the client.
3. Open **Settings**, set the check interval to `1`, save, and stay away from the keyboard for
   one minute. Confirm the prompt arrives after ~1 min, and that the log now says
   `every 1 min (organization=3, ceiling=3, desktop choice=1, …)`.
4. Confirm the field refuses a value above the Server's (`presenceCheckMinutes`) and below `1`:
   with the Server at 3, the spinbox offers 1, 2 and 3 only.
5. Set `presenceCheckMinutes` to `0` and trigger `SettingsChanged`. Confirm the field now offers
   1–3, the hint says the default applies, and the prompt still arrives (a Server 0 is "not
   configured", not "off"). Turning the prompt off stays the local "Presence check" checkbox.
6. Disconnect from the Server so no settings arrive, restart the client and confirm the local
   fallback (`active_check_interval_min`, default 3) drives the prompt again.

### G. Second instance
1. While TimeTracker is running, start `TimeTracker.exe` again.
2. Confirm the second instance shows the single-instance message and exits without affecting the first.

---

## Historical performance note

Earlier versions measured startup, RAM, CPU, and report generation on then-current
hardware. Those numbers describe historical builds only and are not a verification
of the current source. Re-run `python scripts/benchmark.py` and
`python scripts/smoke_test.py` on the target machine before quoting performance
or packaging results.
