"""Internationalization (i18n) module for BUSSMA_TTS.

Supports full English (en) and Arabic (ar) localization for:
- System Tray menu items and live status tooltips
- Dialogs (Settings, Overtime prompt, Past meeting, Pause, Note prompt, About)
- Notifications (End of day, Stretch alert, Meeting reminders)
- Visual dashboard language preference
"""

from __future__ import annotations

from typing import Any

TRANSLATIONS: dict[str, dict[str, str]] = {
    "en": {
        # App identity
        "app_title": "BUSSMA_TTS — Time Tracking System",
        "app_short": "BUSSMA_TTS",
        "app_tagline": "by Bussma • www.bussma.com",

        # Tray statuses
        "status_active": "Active",
        "status_idle": "Idle",
        "status_in_meeting": "In Meeting",
        "status_in_break": "In Break",
        "status_paused": "Paused",
        "status_overtime": "Overtime",
        "status_error": "Error",
        "status_not_recording": "Not Recording",

        # Tooltip
        "tooltip_format": "BUSSMA_TTS — {status} | Worked {worked}",

        # Tray Menu Labels
        "menu_today_worked": "Today: {worked} worked",
        # ``&&``, not ``&``: pystray hands this text to a native Win32 menu, where
        # a single ``&`` marks the next character as the accelerator and eats it.
        # "Today & totals" therefore showed as "Today _totals" (bug F1, E2E
        # 2026-12-11) — the space had become the underlined accelerator. Only the
        # menu strings need this; a Tk label keeps a bare ``&``.
        "menu_summary_group": "Today && totals",
        "menu_meetings": "Meetings (included in Worked): {time}",
        "menu_overtime": "Overtime: {time}",
        "menu_top_app": "Top App: {app}",
        "menu_current_app": "Now: {app}",

        # Tray Actions
        "action_start_meeting": "Start Meeting",
        "action_end_meeting": "End Meeting",
        "action_start_overtime": "Start Overtime",
        "action_end_overtime": "End Overtime",
        "action_add_past_meeting": "Add Past Meeting...",
        "action_pause_tracking": "Pause Tracking...",
        "action_resume_tracking": "Resume Tracking",
        "action_dashboard": "📊 Visual Dashboard",
        "action_export_report": "Export Report",
        "action_export_pdf_report": "📄 Export Official Monthly Timesheet (PDF)",
        "export_this_week": "This Week",
        "export_custom": "Custom Date Range...",
        "export_30days": "Last 30 Days",
        "custom_pdf_export_title": "Export Official Timesheet (PDF)",
        "custom_pdf_export_btn": "Export PDF Report",
        "action_open_logs": "Open Log Folder",
        "action_diagnostics": "Create Diagnostics Bundle...",
        "action_settings": "Settings",
        "action_about": "About",
        "action_logout": "Log out",
        "action_quit": "Quit",
        "logout_confirm_title": "Log out of BUSSMA ERP",
        "logout_confirm_message": "Log out this device and close TimeTracker?",
        "logout_failed": "Could not log out from the ERP server. Check the connection and try again. You are still signed in.",
        "logout_local_cleanup_failed": "The server signed this device out, but the saved local profile could not be removed. The app will close; sign in again next time.",

        # Notifications
        "notif_meeting_started": "Meeting started. Input tracking paused for meetings.",
        "notif_meeting_ended": "Meeting ended — {duration}.",
        "meeting_note_auto": "Meeting · {provider} on {app}",
        "notif_meeting_auto_started": "Meeting detected: {meeting}. It is being recorded as a meeting.",
        "notif_meeting_auto_ended": "Meeting ended — {duration}.",
        "remote_meeting_start_title": "Meeting Detected",
        "remote_meeting_start_prompt": "Is this meeting for the current project ({project}) or another project?",
        "remote_meeting_same_project": "Same project",
        "remote_meeting_other_project": "Another project",
        "remote_meeting_pick_project": "Choose the remote project for this meeting:",
        "remote_meeting_not_in_list": "None of these (do not record)",
        "remote_meeting_confirm": "Confirm",
        "remote_meeting_back": "Back",
        "remote_meeting_end_title": "Meeting Ended",
        "remote_meeting_end_prompt_switched": "The meeting has ended. Return to {prev}, continue on {curr}, or clock out?",
        "remote_meeting_end_prompt_same": "The meeting has ended. Continue working on {curr} or clock out?",
        "remote_meeting_end_prompt_unlisted": "The meeting has ended. Which remote project will you continue working on?",
        "remote_meeting_end_pick_project": "Choose the project to continue on:",
        "remote_meeting_return_prev": "Return to {prev}",
        "remote_meeting_keep_curr": "Continue on {curr}",
        "remote_meeting_clock_out": "Clock out",
        "remote_meeting_timeout_note": "Auto clock-out in {seconds}s if no response.",
        "notif_meeting_reminder": "Meeting has been running for {duration}. Is it still active?",
        "notif_stretch": "You have been active for 2 hours straight! Take a 2-minute stretch.",
        "notif_remote_clockout": "The TTS Server confirmed your mobile clock-out. Activity recording has stopped.",
        "notif_remote_clockout_title": "TTS Server",
        "notif_auto_clockout": "The TTS Server ended your session automatically because the connection was lost. Activity recording has stopped and your data is saved locally.",
        "notif_auto_clockout_title": "Auto Clock-out",
        "notif_auto_clockout_away": "No activity on this device for {minutes} minutes, so TTS clocked you out automatically. What you worked is saved. Clock in again from the mobile app when you are back.",
        "notif_auto_clockout_failed": "TTS could not clock you out automatically (the Server did not confirm). You are still clocked in, and it will try again.",
        "notif_session_closed_title": "Session ended",
        "notif_session_closed_missed": "The TTS Server closed your session at the end of the day because no clock-out was recorded. Activity recording has stopped and your data is saved locally.",
        "notif_session_closed_project_switch": "You switched project, so the TTS Server closed the previous session. Activity recording has stopped and your data is saved locally.",
        "notif_session_closed_admin": "An administrator closed your session on the TTS Server. Activity recording has stopped and your data is saved locally.",
        "notif_missing_clockin": "You opened TTS during your shift without clocking in. Please clock in on the mobile app.",
        "notif_missing_clockin_title": "Missing Clock-in",
        "notif_remote_active": "You are now working Remote on project: {project}.",
        "notif_remote_active_title": "Remote Work Active",
        # A remote session on a day with no scheduled shift is booked by the
        # Server as remote overtime, never as an ordinary clock-in. The Desktop
        # says what the Server will book, and never promises a clock-in prompt.
        "notif_remote_overtime_active": "You are working Remote Overtime on project: {project}. There is no scheduled shift today, so the Server books this time as overtime.",
        "notif_remote_overtime_active_title": "Remote Overtime Active",
        "notif_remote_overtime_clockout": "Your Remote Overtime on {project} was saved and uploaded. There is no scheduled shift today, so the Server books this time as overtime — a normal clock-in does not apply.",
        "notif_remote_overtime_clockout_title": "Remote Overtime Saved",
        "notif_connection_lost": "Connection to TTS Server lost. Activity is saved locally and will sync when reconnected.",
        "notif_connection_lost_title": "TTS Connection Lost",
        "notif_offline_capture_stopped": "No connection to the TTS Server for {minutes} minutes — activity recording has stopped. What was recorded is saved on this device and uploads when the connection returns.",
        "notif_offline_capture_stopped_title": "Recording Stopped",
        "notif_outside_shift": "You are currently outside your scheduled shift. Activity is not counted automatically.",
        "notif_outside_shift_title": "Outside Shift",
        "notif_shift_end": "Your work time is over. Activity recording has stopped — what you worked is saved.",
        "notif_shift_end_still_recording": "Your work time is over, but activity recording is still running. Clock out from the mobile app when you finish.",
        "notif_shift_end_title": "Work time is over",
        "notif_overtime_active": "Overtime request ({request_id}) is active for clock-in.",
        "notif_overtime_active_title": "Overtime Status",
        "notif_overtime_approved": "Your overtime request ({request_id}) was approved.",
        "notif_overtime_approved_title": "Overtime Approved",
        "notif_overtime_rejected": "Your overtime request ({request_id}) was rejected.",
        "notif_overtime_rejected_title": "Overtime Rejected",
        "notif_sync_failed": "Activity data could not be uploaded to the server. Data is saved locally and will retry automatically.",
        "notif_sync_failed_title": "TTS Sync Failed",
        "erp_retry_sync": "Retry Sync Now",
        "notif_export_success": "Report exported: {filename}",
        "notif_pdf_export_success": "Official PDF Timesheet exported: {filename}",
        "smart_meeting_title": "Smart Meeting Detection",
        "smart_meeting_prompt": "Meeting app detected ({app}). Would you like to start a meeting session?",
        "smart_meeting_start": "Start Meeting",
        "smart_meeting_ignore": "Ignore",
        "notif_export_fail": "Export failed: {error}",
        "notif_settings_saved": "Settings saved and applied successfully!",
        "notif_dashboard_opened": "Visual Dashboard opened in browser.",
        "notif_diagnostics_saved": "Diagnostics bundle saved: {filename}",
        "notif_diagnostics_failed": "Diagnostics bundle failed: {error}",
        "notif_open_logs_failed": "Could not open the log folder: {path}",
        "notif_pause_started": "Tracking paused for {duration}",
        "notif_pause_resumed": "Tracking resumed",
        "notif_pause_break_open": "End the current pause before starting a new one.",
        "notif_meeting_ended_note": "Meeting ended — {duration} ({note})",
        "notif_past_meeting_added": "Past meeting added: {start} - {end}",
        "notif_documents_sync": "Heads-up: your Documents folder is synced to OneDrive, so exported reports leave this PC through that sync.",
        "pause_duration_minutes": "{minutes} min",
        "pause_duration_manual": "until resumed",

        # Overtime Dialog
        "ot_dialog_title": "BUSSMA_TTS — Working Hours Notice",
        "ot_outside_hours": "You are outside official working hours.",
        "ot_work_ended": "Official working hours have ended.",
        "ot_prompt_record": "Do you want to record this time as Overtime?",
        "ot_yes": "Yes, Record Overtime",
        "ot_no": "No",
        "ot_reason_label": "Reason (optional):",
        "ot_reason_project": "Project Work",
        "ot_reason_emergency": "Urgent Emergency",
        "ot_reason_compensation": "Work Compensation",

        # Meeting Note Dialog
        "note_dialog_title": "Meeting Ended",
        "note_dialog_prompt": "Meeting ended ({duration}).\nEnter an optional note or client name:",
        "note_save": "Save Note",
        "note_skip": "Skip",

        # Past Meeting Dialog
        "past_dialog_title": "Add Past Meeting (Retroactive)",
        "past_label_date": "Date (YYYY-MM-DD):",
        "past_label_start": "Start Time (HH:MM):",
        "past_label_end": "End Time (HH:MM):",
        "past_label_note": "Meeting Description / Client:",
        "past_btn_add": "Add Meeting",
        "past_btn_cancel": "Cancel",
        "past_err_time": "End time must be strictly after start time.",
        "past_err_format": "Invalid date or time format (YYYY-MM-DD and HH:MM).",
        "past_err_date_range": "Date must be on or after 1970-01-02 and not in the future.",

        # Pause Dialog
        "pause_dialog_title": "Pause Tracking",
        "pause_prompt": "Pause automatic time tracking for personal use:\n(Tracking will automatically resume after the selected duration)",
        "pause_btn_confirm": "Confirm Pause (OK)",
        "pause_btn_cancel": "Cancel",
        "pause_min_15": "15 Minutes",
        "pause_min_30": "30 Minutes",
        "pause_min_60": "1 Hour",
        "pause_min_manual": "Until Manually Resumed",

        # Settings Dialog
        "settings_title": "BUSSMA_TTS — Settings & Preferences",
        "tab_general": "General",
        "tab_features": "Automation & Reminders",
        "settings_lang_label": "Interface Language / لغة الواجهة:",
        "settings_lang_en": "English",
        "settings_lang_ar": "العربية (Arabic)",
        "server_schedule_note": "Official shifts and holidays are supplied by the TTS Server and are read-only in Desktop settings.",
        "export_csv_menu": "Export CSV Timesheet...",
        "sec_export": "CSV Export",
        "export_csv_hint": "Exports daily summary, sessions log, app usage and projects as separate UTF-8 CSV files (Excel-ready).",
        "export_csv_now": "Export CSV (this month)",
        "export_csv_success": "CSV files exported: {count}",
        "export_csv_fail": "CSV export failed: {error}",
        "csv_excel_safe": "Excel-safe time text (keeps '1h 31m' literal; disable for other tools)",
        "tab_projects": "Projects",
        "projects_readonly_desc": "Only the projects whose desktop tracker is enabled are listed — that is the flag that decides whether this computer records. They are created and managed in the ERP / Employee Portal; this list is read-only.",
        "projects_source_hint": "Source: TTS Server (/api/Attendance/clock-in/options + /api/projects/by-employee).",
        "projects_empty": "No project has the desktop tracker enabled right now. Ask HR to enable it on your project.",
        "projects_tracker_off": "The server answered, but the desktop tracker is switched off on: {projects}. A project admin enables it in the ERP (project settings → desktop tracker).",
        "projects_no_remote": "Every project the server offers is worked on site: {projects}. Recording is not affected — it follows the tracker-allowed flag on the session.",
        "projects_refreshing": "Refreshing projects from the server…",
        "projects_synced": "Up to date — {count} project(s).",
        "projects_offline": "Server unavailable; showing the last known list.",
        "btn_refresh_projects": "Refresh from server",
        "chk_show_archived": "Show archived",
        "project_archived_tag": "(archived)",
        "project_legacy_tag": "(legacy local)",
        "menu_current_project": "Local report project: {project}",
        "menu_project_none": "None",
        "menu_local_project": "Local report project",
        "erp_status_menu": "BUSSMA ERP status",
        "erp_connection_status": "Connection: {status}",
        "erp_employee": "Employee: {employee}",
        "erp_session": "Server session: {session}",
        "erp_project": "Server project: {project}",
        "erp_tracking_access": "Tracker allowed: {allowed}",
        "erp_recording": "Recording: {state}",
        "erp_recording_ok": "on",
        "erp_last_sync": "Last sync: {time}",
        "erp_last_sync_never": "not yet",
        "reason_no_session": "no open Remote session",
        "reason_tracking_off": "activity tracking is off for your account",
        "reason_project_blocked": "this project does not allow the tracker",
        "reason_offline": "the Server is unreachable",
        "erp_value_unavailable": "Unavailable",
        "erp_allowed_yes": "Yes",
        "erp_allowed_no": "No",
        "erp_status_loading": "Loading server data...",
        "erp_status_connected": "Connected; live updates active",
        "erp_status_connecting": "Connecting to live updates...",
        "erp_status_disconnected": "Live updates disconnected; local tracking continues",
        "erp_status_offline": "Server unavailable; local tracking continues",
        "erp_status_error": "Server data unavailable",
        "erp_status_relogin": "Sign in again to restore server access",
        "erp_status_no_session": "No active session; clock in on the mobile app",
        # Hello.shiftReason (contract §9.1): why the Server sent no shift at all.
        "erp_shift_reason": "Shift: {reason}",
        "shift_reason_no_active_project": "no active project to clock in on",
        "shift_reason_no_schedule": "no working hours or attendance plan",
        "shift_reason_unavailable": "schedule could not be read — retry",
        "erp_status_active_session": "Active",
        "erp_status_inactive_session": "No active session",
        "erp_retry": "Retry server connection/session",
        "status_summary_title": "Current Status Summary",
        "status_summary_subtitle": "Live tracker & BUSSMA ERP overview",
        "status_summary_tracker_section": "Tracker",
        "status_summary_erp_section": "BUSSMA ERP",
        "status_summary_lbl_tracker_state": "Tracker state",
        "status_summary_lbl_today_worked": "Worked today",
        "status_summary_lbl_current_app": "Current app",
        "status_summary_lbl_top_app": "Top app",
        "status_summary_lbl_employee": "Employee",
        "status_summary_lbl_connection": "Connection",
        "status_summary_lbl_session": "Server session",
        "status_summary_lbl_project": "Server project",
        "status_summary_lbl_tracking_access": "Tracker allowed",
        "status_summary_lbl_recording": "Recording",
        "status_summary_lbl_last_sync": "Last sync",
        "status_summary_lbl_shift_reason": "Shift",
        "status_summary_btn_dashboard": "Open Dashboard",
        "status_summary_btn_retry": "Retry Connection",
        "feat_retention": "Aggregate and purge raw activity older than the retention window",
        "lbl_retention_days": "Retention (days, 0 = keep forever):",
        "retention_hint": "Old days are summarized into daily_summary before raw events are purged, so reports keep their totals.",
        "lbl_update_source": "Update source (GitHub URL or local folder):",
        "update_source_hint": "GitHub repository URL, local folder, or network share containing version.json.",
        "update_dialog_title": "Update Available",
        "update_available_msg": "A newer version ({version}) is available. Do you want to download and install it now?",
        "update_notes_label": "Release notes:",
        "update_btn_install": "Update Now",
        "update_btn_later": "Later",
        "update_verify_fail": "The installer checksum could not be verified. Update aborted.",
        "update_launch_fail": "Could not start the installer. Please install it manually.",
        "update_rejected": "Update rejected: {reason}",
        "action_check_update": "Check for Updates",
        "update_checking": "Checking for updates...",
        "update_up_to_date": "You are using the latest version ({version}).",
        "update_download_title": "Downloading Update",
        "update_downloading": "Downloading TimeTracker v{version}...",
        "update_download_complete": "Download complete. Starting installer...",
        "update_download_failed": "Failed to download update or checksum verification failed.",
        "btn_cancel": "Cancel",
        "btn_close": "Close",
        "btn_ok": "OK",
        "update_check_title": "Check for Updates",
        "update_up_to_date_msg": "You are already using the latest version ({version}).\n\nNo new updates are available at this time.",
        "update_check_fail_msg": "Unable to check for updates.\n\nPlease check your internet connection or update source path and try again.",
        "feat_autostart": "Launch BUSSMA_TTS at Windows startup (Autostart)",
        "feat_meeting_remind": "Reminder alert if meeting exceeds 2 hours",
        "feat_stretch": "Health stretch reminder after 2 hours continuous activity",
        "feat_auto_export": "Automatic weekly Excel report export on weekends",
        "feat_auto_backup": "Automatic weekly database backup in Documents folder",
        "feat_app_tracking": "Track active foreground application names (e.g. Excel, Chrome)",
        "feat_window_context": "Show the browser tab you were on (e.g. Chrome · YouTube) — the site name is sent to the Server, not the title or URL",
        "feat_meeting_detect": "Detect meetings automatically (Zoom, Teams, Meet) and record them as meetings",
        "feat_active_check": "Presence check ('Are you active?' popup)",
        "lbl_active_check_interval": "Check interval:",
        "hint_active_check_server": "Your organization credits up to {minutes} min per confirmation, so the interval can be 1 to {minutes} minutes.",
        "hint_active_check_default": "Your organization has not set a value, so the default of {minutes} minutes applies.",
        "unit_minutes": "min",
        "active_dialog_title": "BUSSMA_TTS — Activity Check",
        "active_dialog_prompt": "Are you still active?",
        "active_dialog_sub": "Click the button or interact with keyboard/mouse to confirm.",
        "active_btn_confirm": "I'm active",
        "btn_save_settings": "Save Settings",
        "btn_cancel": "Cancel",
        "lbl_backup_keep": "Backups to keep:",
        "export_folder_success": "CSV files exported to {folder}: {count}",

        # Consent Dialog
        "consent_title": "BUSSMA_TTS — Privacy & Monitoring Transparency",
        "consent_header": "Transparency & Privacy Notice",
        "consent_sub": "BUSSMA_TTS is designed with employee privacy and trust as top priorities.",
        "consent_tracked_title": "✔ What is monitored:",
        "consent_tracked_body": "• Active and idle time, using the Windows idle timer, only while the Server allows tracking.\n• The name of the program in front (for example chrome.exe), if app tracking is on.\n• In a browser, the title of the page you are on — for example the name of the video, the document or the ticket — so the timeline shows what you were working on. It is cut at 80 characters. The Server receives it only if your company turns this on.\n• The Server deletes these titles after 90 days; your totals are kept.\n• Your session and project come from the Server; the Desktop does not choose or change them.",
        "consent_never_tracked_title": "✖ What is NEVER stored or sent:",
        "consent_never_tracked_body": "• NO keystrokes or typed text.\n• NO screenshots or screen recording.\n• NO web addresses or browser history.\n• NO page contents — only the title line.\n• NO window titles of other programs; the browser page title is the one exception above.\n• NO file contents or clipboard.\n• To start the app, you sign in to ERP. Your company code, email and password are sent over HTTPS only to sign in; the password is never saved. An encrypted device token is kept for this Windows account. If the Server turns tracking off or the project does not allow it, the Desktop does not collect or send that activity.",
        "consent_agree_btn": "I Understand & Accept",
        "consent_exit_btn": "Exit Application",

        # ERP login
        "tracker_login_title": "Sign in to BUSSMA ERP",
        "tracker_login_notice": "Sign in to continue. Your password is never saved.",
        "tracker_login_tenant": "Company tenant code (X-Tenant):",
        "tracker_login_email": "ERP email:",
        "tracker_login_password": "ERP password:",
        "tracker_login_required": "Enter the tenant, email, and password to continue.",
        "tracker_login_server_url": "Server URL (HTTPS):",
        "tracker_login_server_url_show": "▸ Server URL",
        "tracker_login_server_url_hide": "▾ Server URL",
        "tracker_login_server_url_required": "Enter the server URL.",
        "tracker_login_server_url_invalid": "Enter a valid HTTPS server URL, for example https://apiv2.bussma.com.",
        "tracker_login_submit": "Sign in",
        "tracker_login_exit": "Exit application",
        "tracker_login_server_unavailable": "Could not reach the ERP server. Check your internet connection and server URL, then try again.",
        "tracker_login_secure_storage_error": "The device token could not be saved securely for this Windows account. The application cannot start without a secure sign-in.",
        "tracker_login_required_again": "Your saved sign-in is no longer valid. Sign in again; your password may have changed or device access may have been revoked.",
        "tracker_login_invalid_credentials": "The ERP email or password is incorrect.",
        "tracker_login_inactive_employee": "This employee account is inactive and cannot sign in.",
        "tracker_login_locked_out": "This employee account is temporarily locked. Try again later.",
        "tracker_login_device_invalid": "This device could not be registered. Please try again or contact your administrator.",
        "tracker_login_tenant_required": "Enter your company tenant code.",
        "tracker_login_tenant_not_found": "That company tenant was not found. Check the tenant code and try again.",
        "tracker_login_password_change_required": "This account still uses its temporary password. Change it in the BUSSMA phone app first, then sign in here.",

        # About Dialog
        "about_title": "About BUSSMA_TTS — Time Tracking System",
        "about_company_title": "BUSSMA_TTS",
        "about_company_sub": "Time Tracking System v{version} • by Bussma",
        "about_btn_close": "Close",
    },
    "ar": {
        # App identity
        "app_title": "BUSSMA_TTS — نظام تتبع ساعات العمل",
        "app_short": "BUSSMA_TTS",
        "app_tagline": "من شركة بصمة • www.bussma.com",

        # Tray statuses
        "status_active": "نشط",
        "status_idle": "خامل",
        "status_in_meeting": "في اجتماع",
        "status_in_break": "في استراحة",
        "status_paused": "موقوف مؤقتاً",
        "status_overtime": "وقت إضافي",
        "status_error": "خطأ",
        "status_not_recording": "لا يُسجَّل",

        # Tooltip
        "tooltip_format": "BUSSMA_TTS — {status} | تم عمل {worked}",

        # Tray Menu Labels
        "menu_today_worked": "اليوم: {worked} عمل",
        "menu_summary_group": "اليوم والإجماليات",
        "menu_meetings": "الاجتماعات (ضمن ساعات العمل): {time}",
        "menu_overtime": "وقت إضافي: {time}",
        "menu_top_app": "أكثر برنامج: {app}",
        "menu_current_app": "الآن: {app}",

        # Tray Actions
        "action_start_meeting": "بدء اجتماع",
        "action_end_meeting": "إنهاء الاجتماع",
        "action_start_overtime": "بدء وقت إضافي",
        "action_end_overtime": "إنهاء الوقت الإضافي",
        "action_add_past_meeting": "إضافة اجتماع سابق بأثر رجعي...",
        "action_pause_tracking": "إيقاف مؤقت للتتبع...",
        "action_resume_tracking": "استئناف التتبع",
        "action_dashboard": "📊 لوحة البيانات المرئية (Dashboard)",
        "action_export_report": "تصدير التقرير",
        "action_export_pdf_report": "📄 تصدير كشف شهري رسمي (PDF)",
        "export_this_week": "هذا الأسبوع",
        "export_custom": "تحديد فترة زمنية مخصصة...",
        "export_30days": "آخر 30 يوماً",
        "custom_pdf_export_title": "تصدير كشف رسمي (PDF)",
        "custom_pdf_export_btn": "تصدير تقرير PDF",
        "action_open_logs": "فتح مجلد السجلات",
        "action_diagnostics": "إنشاء تقرير تشخيصي...",
        "action_settings": "الإعدادات والتحكم",
        "action_about": "حول البرنامج",
        "action_logout": "تسجيل الخروج",
        "action_quit": "خروج",
        "logout_confirm_title": "تسجيل الخروج من BUSSMA ERP",
        "logout_confirm_message": "تسجيل الخروج من هذا الجهاز وإغلاق البرنامج؟",
        "logout_failed": "تعذّر تسجيل الخروج من خادم ERP. تحقق من الاتصال وحاول مرة أخرى. ما زال الحساب مسجلاً.",
        "logout_local_cleanup_failed": "تم تسجيل خروج الجهاز من الخادم، لكن تعذّر حذف بيانات الدخول المحفوظة محلياً. سيُغلق البرنامج؛ سجّل الدخول مجدداً عند تشغيله.",

        # Notifications
        "notif_meeting_started": "تم بدء الاجتماع. تتبع الإدخال موقوف لصالح الاجتماع.",
        "notif_meeting_ended": "انتهى الاجتماع — المدة: {duration}.",
        "meeting_note_auto": "اجتماع · {provider} على {app}",
        "notif_meeting_auto_started": "تم رصد اجتماع: {meeting}. يتم تسجيله كاجتماع.",
        "notif_meeting_auto_ended": "انتهى الاجتماع — المدة: {duration}.",
        "remote_meeting_start_title": "تم رصد اجتماع",
        "remote_meeting_start_prompt": "الميتينج ده في نفس المشروع الحالي ({project}) ولا مشروع تاني؟",
        "remote_meeting_same_project": "نفس المشروع الحالي",
        "remote_meeting_other_project": "مشروع تاني",
        "remote_meeting_pick_project": "اختر المشروع الريموت الخاص بالميتينج:",
        "remote_meeting_not_in_list": "مش فيهم (بدون تسجيل)",
        "remote_meeting_confirm": "تأكيد",
        "remote_meeting_back": "رجوع",
        "remote_meeting_end_title": "انتهى الاجتماع",
        "remote_meeting_end_prompt_switched": "الميتينج خلص — هترجع تكمل شغل على {prev}، ولا هتكمل على {curr}، ولا هتقفل؟",
        "remote_meeting_end_prompt_same": "الميتينج خلص — هتكمل شغل على المشروع الحالي ({curr}) ولا هتقفل؟",
        "remote_meeting_end_prompt_unlisted": "الميتينج خلص — هتكمل شغل في أنهي مشروع ريموت؟",
        "remote_meeting_end_pick_project": "اختر المشروع اللي عايز تكمل عليه:",
        "remote_meeting_return_prev": "الرجوع إلى {prev}",
        "remote_meeting_keep_curr": "الاستمرار على {curr}",
        "remote_meeting_clock_out": "إغلاق (Clock-out)",
        "remote_meeting_timeout_note": "سيتم تسجيل الخروج تلقائياً خلال {seconds} ثانية عند عدم الرد.",
        "notif_meeting_reminder": "الاجتماع مستمر منذ {duration}. هل ما زال قائماً؟",
        "notif_stretch": "لقد عملت لمدة ساعتين متواصلتين! خذ دقيقتين راحة وتمدد.",
        "notif_remote_clockout": "أكد خادم TTS تسجيل خروجك من الهاتف. تم إيقاف تسجيل النشاط.",
        "notif_remote_clockout_title": "خادم TTS",
        "notif_auto_clockout": "أنهى خادم TTS جلستك تلقائياً بسبب انقطاع الاتصال. تم إيقاف تسجيل النشاط، وبياناتك محفوظة محلياً.",
        "notif_auto_clockout_title": "تسجيل خروج تلقائي",
        "notif_auto_clockout_away": "مفيش نشاط على الجهاز من {minutes} دقائق، فتم تسجيل خروجك تلقائيًا. اللي اشتغلته محفوظ. اعمل Clock-in تاني من الموبايل أول ما ترجع.",
        "notif_auto_clockout_failed": "تعذّر على TTS إنه يسجّل خروجك تلقائيًا (السيرفر مردّش). لسه مسجّل دخول، وهيحاول تاني.",
        "notif_session_closed_title": "انتهت الجلسة",
        "notif_session_closed_missed": "أغلق خادم TTS جلستك في نهاية اليوم لعدم تسجيل خروج. تم إيقاف تسجيل النشاط، وبياناتك محفوظة محلياً.",
        "notif_session_closed_project_switch": "قمت بتغيير المشروع، فأنهى خادم TTS الجلسة السابقة. تم إيقاف تسجيل النشاط، وبياناتك محفوظة محلياً.",
        "notif_session_closed_admin": "أغلق أحد المسؤولين جلستك على خادم TTS. تم إيقاف تسجيل النشاط، وبياناتك محفوظة محلياً.",
        "notif_missing_clockin": "لقد فتحت برنامج TTS أثناء الشيفت بدون تسجيل حضور. يُرجى عمل Clock-in من تطبيق الهاتف.",
        "notif_missing_clockin_title": "تنبيه عدم تسجيل الحضور",
        "notif_remote_active": "أنت الآن تعمل Remote على مشروع: {project}.",
        "notif_remote_active_title": "العمل عن بُعد نشط",
        "notif_remote_overtime_active": "أنت تعمل Remote Overtime على مشروع: {project}. مفيش شيفت مجدول النهاردة، فالسيرفر هيحسب الوقت ده وقت إضافي (overtime).",
        "notif_remote_overtime_active_title": "الوقت الإضافي عن بُعد نشط",
        "notif_remote_overtime_clockout": "اتحفظ واترفع الـ Remote Overtime بتاعك على {project}. مفيش شيفت مجدول النهاردة، فالسيرفر هيحسب الوقت ده وقت إضافي (overtime) — والـ Clock-in العادي مش بيطبيق هنا.",
        "notif_remote_overtime_clockout_title": "اتحفظ الوقت الإضافي عن بُعد",
        "notif_connection_lost": "انقطع الاتصال بخادم TTS. يتم حفظ النشاط محلياً وسيتم مزامنته عند عودة الاتصال.",
        "notif_connection_lost_title": "انقطاع الاتصال بالخادم",
        "notif_offline_capture_stopped": "مفيش اتصال بخادم TTS من {minutes} دقائق — تم إيقاف تسجيل النشاط. اللي اتسجّل محفوظ على الجهاز وهيرتفع أول ما الاتصال يرجع.",
        "notif_offline_capture_stopped_title": "توقف التسجيل",
        "notif_outside_shift": "أنت حالياً خارج ساعات الشيفت المحددة. لا يتم احتساب الوقت تلقائياً.",
        "notif_outside_shift_title": "خارج ساعات الشيفت",
        "notif_shift_end": "انتهى وقت العمل النهاردة. تم إيقاف تسجيل النشاط — اللي اشتغلت عليه محفوظ.",
        "notif_shift_end_still_recording": "انتهى وقت العمل النهاردة، لكن تسجيل النشاط لسه شغال. اعمل Clock-out من الموبايل لما تخلص.",
        "notif_shift_end_title": "انتهى وقت العمل",
        "notif_overtime_active": "طلب الوقت الإضافي ({request_id}) متاح/معتمد لتسجيل الحضور.",
        "notif_overtime_active_title": "حالة الوقت الإضافي",
        "notif_overtime_approved": "تم اعتماد طلب الوقت الإضافي ({request_id}).",
        "notif_overtime_approved_title": "اعتماد وقت إضافي",
        "notif_overtime_rejected": "تم رفض طلب الوقت الإضافي ({request_id}).",
        "notif_overtime_rejected_title": "رفض وقت إضافي",
        "notif_sync_failed": "تعذّر رفع بيانات النشاط إلى الخادم. البيانات محفوظة محلياً وسيُعاد المحاولة تلقائياً.",
        "notif_sync_failed_title": "فشل مزامنة TTS",
        "erp_retry_sync": "إعادة المزامنة الآن",
        "notif_export_success": "تم تصدير التقرير: {filename}",
        "notif_pdf_export_success": "تم تصدير كشف PDF الرسمي بنجاح: {filename}",
        "smart_meeting_title": "رصد اجتماع ذكي",
        "smart_meeting_prompt": "تم رصد تطبيق اجتماعات ({app}). هل ترغب في بدء جلسة اجتماع؟",
        "smart_meeting_start": "بدء الاجتماع",
        "smart_meeting_ignore": "تجاهل",
        "notif_export_fail": "فشل التصدير: {error}",
        "notif_settings_saved": "تم حفظ الإعدادات وتطبيقها بنجاح!",
        "notif_dashboard_opened": "تم فتح لوحة البيانات في المتصفح.",
        "notif_diagnostics_saved": "تم حفظ التقرير التشخيصي: {filename}",
        "notif_diagnostics_failed": "فشل إنشاء التقرير التشخيصي: {error}",
        "notif_open_logs_failed": "تعذر فتح مجلد السجلات: {path}",
        "notif_pause_started": "تم إيقاف التتبع مؤقتاً لمدة {duration}",
        "notif_pause_resumed": "تم استئناف التتبع",
        "notif_pause_break_open": "أنهِ الإيقاف المؤقت الحالي قبل بدء إيقاف جديد.",
        "notif_meeting_ended_note": "انتهى الاجتماع — {duration} ({note})",
        "notif_past_meeting_added": "تمت إضافة اجتماع سابق: {start} - {end}",
        "notif_documents_sync": "تنبيه: مجلد Documents متزامن مع OneDrive، لذا قد تخرج التقارير المصدّرة من الجهاز عبر المزامنة.",
        "pause_duration_minutes": "{minutes} دقيقة",
        "pause_duration_manual": "حتى الاستئناف اليدوي",

        # Overtime Dialog
        "ot_dialog_title": "BUSSMA_TTS — تنبيه ساعات العمل",
        "ot_outside_hours": "أنت تعمل خارج ساعات العمل الرسمية.",
        "ot_work_ended": "انتهت ساعات العمل الرسمية لهذا اليوم.",
        "ot_prompt_record": "هل ترغب في تسجيل هذا الوقت كوقت إضافي (Overtime)؟",
        "ot_yes": "نعم، سجّل كوقت إضافي",
        "ot_no": "لا",
        "ot_reason_label": "سبب العمل الإضافي (اختياري):",
        "ot_reason_project": "إنجاز مشروع",
        "ot_reason_emergency": "حالة طارئة",
        "ot_reason_compensation": "تعويض ساعات",

        # Meeting Note Dialog
        "note_dialog_title": "انتهى الاجتماع",
        "note_dialog_prompt": "انتهى الاجتماع ({duration}).\nاكتب ملاحظة أو اسم العميل (اختياري):",
        "note_save": "حفظ الملاحظة",
        "note_skip": "تخطي",

        # Past Meeting Dialog
        "past_dialog_title": "إضافة اجتماع سابق بأثر رجعي",
        "past_label_date": "التاريخ (YYYY-MM-DD):",
        "past_label_start": "وقت البدء (HH:MM):",
        "past_label_end": "وقت الانتهاء (HH:MM):",
        "past_label_note": "وصف الاجتماع / اسم العميل:",
        "past_btn_add": "إضافة الاجتماع",
        "past_btn_cancel": "إلغاء",
        "past_err_time": "يجب أن يكون وقت الانتهاء بعد وقت البدء.",
        "past_err_format": "صيغة التاريخ أو الوقت غير صحيحة (YYYY-MM-DD و HH:MM).",
        "past_err_date_range": "يجب أن يكون التاريخ بعد 1970-01-02 وغير مستقبلي.",

        # Pause Dialog
        "pause_dialog_title": "إيقاف التتبع مؤقتاً",
        "pause_prompt": "إيقاف التتبع للاستخدام الشخصي:\n(سيستأنف التتبع تلقائياً بعد انقضاء المدة المحددة)",
        "pause_btn_confirm": "تأكيد الإيقاف (موافق)",
        "pause_btn_cancel": "إلغاء",
        "pause_min_15": "15 دقيقة",
        "pause_min_30": "30 دقيقة",
        "pause_min_60": "ساعة واحدة",
        "pause_min_manual": "حتى الاستئناف اليدوي",

        # Settings Dialog
        "settings_title": "BUSSMA_TTS — الإعدادات والتحكم",
        "tab_general": "عام",
        "tab_features": "التنبيهات والأتمتة",
        "settings_lang_label": "Interface Language / لغة الواجهة:",
        "settings_lang_en": "English",
        "settings_lang_ar": "العربية (Arabic)",
        "server_schedule_note": "يرسل خادم TTS مواعيد الدوام والإجازات الرسمية، وهي للعرض فقط ولا تُعدّل من إعدادات Desktop.",
        "export_csv_menu": "تصدير كملف CSV...",
        "sec_export": "تصدير CSV",
        "export_csv_hint": "يتم تصدير ملخص الأيام وسجل الفترات واستخدام البرامج والمشاريع كملفات CSV منفصلة بترميز UTF-8 (جاهزة للإكسل).",
        "export_csv_now": "تصدير CSV (هذا الشهر)",
        "export_csv_success": "تم تصدير ملفات CSV: {count}",
        "export_csv_fail": "فشل تصدير CSV: {error}",
        "csv_excel_safe": "نصوص وقت آمنة للإكسل (تُبقي '1h 31m' كما هي؛ عطّلها للـ tools الأخرى)",
        "tab_projects": "المشاريع",
        "projects_readonly_desc": "القائمة بتعرض المشاريع اللي تسجيل الديسكتوب مفعّل عليها بس — ده الفلاج اللي بيحدد إذا كان الجهاز بيسجّل ولا لأ. المشاريع تُنشأ وتُدار من الـ ERP / بوابة الموظف — والقائمة للعرض فقط.",
        "projects_source_hint": "المصدر: خادم TTS ‏(/api/Attendance/clock-in/options + /api/projects/by-employee).",
        "projects_empty": "مفيش مشروع تسجيل الديسكتوب مفعّل عليه دلوقتي. اطلب من الـ HR يفعّله على مشروعك.",
        "projects_tracker_off": "الخادم رد فعلًا، بس تسجيل الديسكتوب متوقف على: {projects}. مدير المشروع بيفعّله من الـ ERP (إعدادات المشروع ← desktop tracker).",
        "projects_no_remote": "كل المشاريع اللي الخادم بيعرضها شغلها من الموقع: {projects}. التسجيل مش متأثر — بيمشي على فلاج trackerAllowed اللي جاي مع الجلسة.",
        "projects_refreshing": "جارٍ تحديث المشاريع من الخادم…",
        "projects_synced": "محدّث — {count} مشروع.",
        "projects_offline": "الخادم غير متاح؛ يتم عرض آخر قائمة معروفة.",
        "btn_refresh_projects": "تحديث من الخادم",
        "chk_show_archived": "إظهار المؤرشفة",
        "project_archived_tag": "(مؤرشف)",
        "project_legacy_tag": "(محلي قديم)",
        "menu_current_project": "مشروع التقارير المحلي: {project}",
        "menu_project_none": "بدون",
        "menu_local_project": "وسم المشروع المحلي للتقارير",
        "erp_status_menu": "حالة BUSSMA ERP",
        "erp_connection_status": "الاتصال: {status}",
        "erp_employee": "الموظف: {employee}",
        "erp_session": "جلسة الخادم: {session}",
        "erp_project": "مشروع الخادم: {project}",
        "erp_tracking_access": "السماح بالتتبع: {allowed}",
        "erp_recording": "التسجيل: {state}",
        "erp_recording_ok": "شغال",
        "erp_last_sync": "آخر مزامنة: {time}",
        "erp_last_sync_never": "لم تحدث بعد",
        "reason_no_session": "لا توجد جلسة عمل عن بُعد مفتوحة",
        "reason_tracking_off": "تتبع النشاط متوقف لحسابك",
        "reason_project_blocked": "هذا المشروع لا يسمح بالتتبع",
        "reason_offline": "تعذّر الوصول إلى الخادم",
        "erp_value_unavailable": "غير متاح",
        "erp_allowed_yes": "نعم",
        "erp_allowed_no": "لا",
        "erp_status_loading": "جارٍ تحميل بيانات الخادم...",
        "erp_status_connected": "متصل؛ التحديثات المباشرة تعمل",
        "erp_status_connecting": "جارٍ الاتصال بالتحديثات المباشرة...",
        "erp_status_disconnected": "انقطع الاتصال المباشر؛ يستمر التتبع المحلي",
        "erp_status_offline": "الخادم غير متاح؛ يستمر التتبع المحلي",
        "erp_status_error": "بيانات الخادم غير متاحة",
        "erp_status_relogin": "سجّل الدخول مجدداً لاستعادة الاتصال بالخادم",
        "erp_status_no_session": "لا توجد جلسة نشطة؛ سجّل الحضور من تطبيق الهاتف",
        # Hello.shiftReason (contract §9.1): why the Server sent no shift at all.
        "erp_shift_reason": "الشيفت: {reason}",
        "shift_reason_no_active_project": "لا يوجد مشروع نشط لتسجيل الحضور عليه",
        "shift_reason_no_schedule": "لا توجد ساعات عمل أو خطة حضور",
        "shift_reason_unavailable": "تعذّر قراءة الجدول — أعد المحاولة",
        "erp_status_active_session": "نشطة",
        "erp_status_inactive_session": "لا توجد جلسة نشطة",
        "erp_retry": "إعادة الاتصال بالخادم والجلسة",
        "status_summary_title": "ملخص الحالة الحالية",
        "status_summary_subtitle": "ملخص حالة التراكر و BUSSMA ERP",
        "status_summary_tracker_section": "التراكر",
        "status_summary_erp_section": "BUSSMA ERP",
        "status_summary_lbl_tracker_state": "حالة التراكر",
        "status_summary_lbl_today_worked": "ساعات العمل اليوم",
        "status_summary_lbl_current_app": "التطبيق الحالي",
        "status_summary_lbl_top_app": "أكثر برنامج",
        "status_summary_lbl_employee": "الموظف",
        "status_summary_lbl_connection": "الاتصال",
        "status_summary_lbl_session": "جلسة الخادم",
        "status_summary_lbl_project": "مشروع الخادم",
        "status_summary_lbl_tracking_access": "السماح بالتتبع",
        "status_summary_lbl_recording": "التسجيل",
        "status_summary_lbl_last_sync": "آخر مزامنة",
        "status_summary_lbl_shift_reason": "الشيفت",
        "status_summary_btn_dashboard": "فتح لوحة البيانات",
        "status_summary_btn_retry": "إعادة الاتصال",
        "feat_retention": "تجميع وحذف بيانات النشاط الأقدم من فترة الاحتفاظ",
        "lbl_retention_days": "مدة الاحتفاظ (أيام، 0 = الاحتفاظ دائماً):",
        "retention_hint": "يتم تلخيص الأيام القديمة في daily_summary قبل حذف الأحداث الخام، لتبقى إجماليات التقارير كما هي.",
        "lbl_update_source": "مصدر التحديث (رابط GitHub أو مجلد محلي):",
        "update_source_hint": "رابط مستودع GitHub أو مجلد محلي أو مشاركة شبكة تحتوي على version.json.",
        "update_dialog_title": "تحديث متاح",
        "update_available_msg": "يوجد إصدار أحدث ({version}) متاح. هل تريد تنزيله وتثبيته الآن؟",
        "update_notes_label": "ملاحظات الإصدار:",
        "update_btn_install": "تحديث الآن",
        "update_btn_later": "لاحقاً",
        "update_verify_fail": "تعذر التحقق من بصمة (SHA-256) ملف التثبيت. تم إلغاء التحديث.",
        "update_launch_fail": "تعذر تشغيل ملف التثبيت. يرجى تثبيته يدوياً.",
        "update_rejected": "تم رفض التحديث: {reason}",
        "action_check_update": "التحقق من وجود تحديثات",
        "update_checking": "جاري التحقق من وجود تحديثات...",
        "update_up_to_date": "أنت تستخدم أحدث إصدار بالفعل ({version}).",
        "update_download_title": "تحميل التحديث",
        "update_downloading": "جاري تحميل تحديث TimeTracker v{version}...",
        "update_download_complete": "اكتمل التحميل بنجاح. جاري بدء التثبيت...",
        "update_download_failed": "فشل تحميل التحديث أو فشل التحقق من سلامة الملف.",
        "btn_cancel": "إلغاء",
        "btn_close": "إغلاق",
        "btn_ok": "حسناً",
        "update_check_title": "التحقق من التحديثات",
        "update_up_to_date_msg": "أنت تستخدم أحدث إصدار بالفعل ({version}).\n\nلا توجد تحديثات جديدة متاحة في الوقت الحالي.",
        "update_check_fail_msg": "تعذر التحقق من وجود تحديثات.\n\nيرجى التأكد من اتصال الإنترنت أو مسار مصدر التحديث والمحاولة مرة أخرى.",
        "feat_autostart": "تشغيل البرنامج تلقائياً مع بدء تشغيل ويندوز (Autostart)",
        "feat_meeting_remind": "تنبيه تذكيري إذا استمر الاجتماع أكثر من ساعتين",
        "feat_stretch": "تنبيه صحي لأخذ استراحة وتمدد بعد ساعتين عمل متواصل",
        "feat_auto_export": "تصدير تقرير Excel تلقائياً نهاية كل أسبوع",
        "feat_auto_backup": "أخذ نسخة احتياطية من قاعدة البيانات أسبوعياً في Documents",
        "feat_app_tracking": "تتبع أسماء التطبيقات النشطة في المقدمة (مثل Excel، Chrome)",
        "feat_window_context": "إظهار تبويب المتصفح (مثل Chrome · YouTube) — يُرسل اسم الموقع للسيرفر، وليس العنوان أو الرابط",
        "feat_meeting_detect": "رصد الاجتماعات تلقائياً (Zoom، Teams، Meet) وتسجيلها كاجتماعات",
        "feat_active_check": "التحقق الدوري من النشاط والوجود ('هل ما زلت تعمل؟')",
        "lbl_active_check_interval": "فترة التحقق:",
        "hint_active_check_server": "الجهة المسؤولة تحتسب حتى {minutes} دقايق لكل تأكيد، فالفترة تقدر تكون من 1 لـ {minutes} دقيقة.",
        "hint_active_check_default": "الجهة المسؤولة ماحددتش قيمة، فبيتطبق الافتراضي {minutes} دقايق.",
        "unit_minutes": "دقيقة",
        "active_dialog_title": "BUSSMA_TTS — التحقق من النشاط",
        "active_dialog_prompt": "هل ما زلت تعمل بنشاط؟",
        "active_dialog_sub": "اضغط على الزر أو حرك الفأرة / اضغط أي مفتاح لتأكيد تواجدك.",
        "active_btn_confirm": "أنا متواجد ونشط",
        "btn_save_settings": "حفظ الإعدادات",
        "btn_cancel": "إلغاء",
        "lbl_backup_keep": "عدد النسخ الاحتياطية المحفوظة:",
        "export_folder_success": "تم تصدير ملفات CSV إلى {folder}: {count}",

        # Consent Dialog
        "consent_title": "BUSSMA_TTS — إشعار الشفافية والخصوصية",
        "consent_header": "إشعار الخصوصية والشفافية التامة",
        "consent_sub": "تم تصميم نظام BUSSMA_TTS ليعمل بمبدأ احترام خصوصية وكرامة الموظف في المقام الأول.",
        "consent_tracked_title": "✔ ما يتم تسجيله بدقة:",
        "consent_tracked_body": "• فترات النشاط والخمول عبر عداد Windows، فقط عندما يسمح الخادم بالتتبع.\n• اسم البرنامج النشط (مثل chrome.exe)، إذا كان تتبع التطبيقات مفعّلاً.\n• في المتصفح، عنوان الصفحة التي تفتحها — مثل اسم الفيديو أو الملف أو التذكرة — ليُظهر السجل ما كنت تعمل عليه، ويُقتطع عند 80 حرفاً. لا يصل إلى الخادم إلا إذا فعّلت شركتك ذلك.\n• يحذف الخادم هذه العناوين بعد 90 يوماً، وتبقى إجماليات وقتك محفوظة.\n• تأتي الجلسة والمشروع من الخادم؛ لا يختارهما تطبيق سطح المكتب ولا يغيّرهما.",
        "consent_never_tracked_title": "✖ ما لا يتم تخزينه أو إرساله مطلقاً:",
        "consent_never_tracked_body": "• لا تسجيل لضغطات المفاتيح أو ما تكتبه.\n• لا لقطات شاشة ولا تسجيل للشاشة.\n• لا عناوين مواقع ولا سجل تصفح.\n• لا محتوى للصفحات؛ يُسجَّل عنوان الصفحة فقط.\n• لا عناوين نوافذ للبرامج الأخرى؛ عنوان صفحة المتصفح هو الاستثناء الوحيد أعلاه.\n• لا محتوى ملفات ولا محتوى الحافظة.\n• يلزم تسجيل الدخول إلى ERP. يُرسل رمز الشركة والبريد وكلمة المرور عبر HTTPS لتسجيل الدخول فقط، ولا تُحفظ كلمة المرور. يُحفظ رمز جهاز مشفّر لحساب Windows الحالي. إذا أوقف الخادم التتبع أو لم يسمح به المشروع، لا يجمع تطبيق سطح المكتب هذا النشاط ولا يرسله.",
        "consent_agree_btn": "أوافق وبدء التشغيل",
        "consent_exit_btn": "خروج من البرنامج",

        # ERP login
        "tracker_login_title": "تسجيل الدخول إلى BUSSMA ERP",
        "tracker_login_notice": "سجّل الدخول للمتابعة. كلمة المرور لا تُحفظ.",
        "tracker_login_tenant": "كود الشركة (X-Tenant):",
        "tracker_login_email": "البريد الإلكتروني في ERP:",
        "tracker_login_password": "كلمة مرور ERP:",
        "tracker_login_required": "أدخل كود الشركة والبريد وكلمة المرور للمتابعة.",
        "tracker_login_server_url": "رابط السيرفر (HTTPS):",
        "tracker_login_server_url_show": "▸ رابط السيرفر",
        "tracker_login_server_url_hide": "▾ رابط السيرفر",
        "tracker_login_server_url_required": "أدخل رابط السيرفر.",
        "tracker_login_server_url_invalid": "أدخل رابط HTTPS صحيحاً، مثل https://apiv2.bussma.com.",
        "tracker_login_submit": "تسجيل الدخول",
        "tracker_login_exit": "إغلاق البرنامج",
        "tracker_login_server_unavailable": "تعذّر الاتصال بخادم ERP. تحقق من الإنترنت ورابط السيرفر ثم حاول مرة أخرى.",
        "tracker_login_secure_storage_error": "تعذّر حفظ رمز الجهاز بشكل آمن لحساب Windows هذا. لا يمكن بدء البرنامج دون تسجيل دخول آمن.",
        "tracker_login_required_again": "بيانات الدخول المحفوظة لم تعد صالحة. سجّل الدخول مجدداً؛ ربما تغيّرت كلمة المرور أو أُلغي السماح لهذا الجهاز.",
        "tracker_login_invalid_credentials": "البريد الإلكتروني أو كلمة مرور ERP غير صحيحة.",
        "tracker_login_inactive_employee": "حساب الموظف غير نشط ولا يمكنه تسجيل الدخول.",
        "tracker_login_locked_out": "حساب الموظف مقفل مؤقتاً. حاول مرة أخرى لاحقاً.",
        "tracker_login_device_invalid": "تعذّر تسجيل هذا الجهاز. حاول مرة أخرى أو تواصل مع المسؤول.",
        "tracker_login_password_change_required": "هذا الحساب ما زال يستخدم كلمة المرور المؤقتة. غيّرها أولاً من تطبيق BUSSMA على الهاتف ثم سجّل الدخول هنا.",
        "tracker_login_tenant_required": "أدخل كود الشركة.",
        "tracker_login_tenant_not_found": "لم يتم العثور على الشركة بهذا الكود. راجع الكود وحاول مرة أخرى.",

        # About Dialog
        "about_title": "حول BUSSMA_TTS — نظام تتبع ساعات العمل",
        "about_company_title": "BUSSMA_TTS",
        "about_company_sub": "نظام تتبع ساعات العمل v{version} • من شركة بصمة",
        "about_btn_close": "إغلاق",
    },
}


# ---------------------------------------------------------------------------
# v1.3.2 additions (kept in one block so EN and AR stay symmetric)
# ---------------------------------------------------------------------------
TRANSLATIONS["en"].update({
    "notif_meeting_overtime_accepted": "Meeting overtime accepted — the meeting counts as Overtime.",
    "notif_meeting_overtime_declined": "Meeting recorded as Meeting only (not Worked or Overtime).",
    "past_label_as_overtime": "Count as overtime",
    "past_label_reason": "Overtime reason",
    "lbl_overtime_timeout": "Overtime prompt timeout (seconds)",
    "dash_unclassified": "Unclassified meeting",
})
TRANSLATIONS["ar"].update({
    "notif_meeting_overtime_accepted": "تم قبول الوقت الإضافي للاجتماع — يُحسب الاجتماع كوقت إضافي.",
    "notif_meeting_overtime_declined": "تم تسجيل الاجتماع كاجتماع فقط (ليس عملًا ولا وقتًا إضافيًا).",
    "past_label_as_overtime": "احتساب كوقت إضافي",
    "past_label_reason": "سبب الوقت الإضافي",
    "lbl_overtime_timeout": "مهلة تذكير الوقت الإضافي (بالثواني)",
    "dash_unclassified": "اجتماع غير مصنّف",
})


# v1.3.2: single-language headers (the old strings mixed English and Arabic).
TRANSLATIONS["en"].update({
    "sec_language": "Language",
    "sec_update": "Update",
    "settings_lang_label": "Interface Language:",
})
TRANSLATIONS["ar"].update({
    "sec_language": "اللغة",
    "sec_update": "التحديث",
    "settings_lang_label": "لغة الواجهة:",
})


# FR-01.3 / Desktop Remote Overtime flow (Start / Stop / Auto clock-out).
TRANSLATIONS["en"].update({
    "action_stop_overtime": "Stop Overtime ({project})",
    "remote_ot_dialog_title": "Start Remote Overtime",
    "remote_ot_project_label": "Allowed project:",
    "remote_ot_reason_label": "Reason (required):",
    "remote_ot_no_projects": "No projects are available for remote work.",
    "remote_ot_resume": "Continue the existing overtime request #{id} (do not create a new one)",
    "remote_ot_start": "Start Overtime",
    "remote_ot_cancel": "Cancel",
    "remote_ot_loading": "Loading allowed projects...",
    "remote_ot_submitting": "Creating the overtime request and clocking in...",
    "remote_ot_reason_required": "Enter a reason before starting overtime.",
    "remote_ot_project_required": "Select a project before starting overtime.",
    "remote_ot_project_change_blocked": (
        "You cannot change the project while an overtime session is active; stop overtime first."
    ),
    "overtime.project_switch_blocked": (
        "You cannot switch to another project while a session is active. "
        "Clock out of {project} first, then clock in again on the other project."
    ),
    "notif_project_switch_blocked_title": "Project change blocked",
    "remote_ot_started": "Remote overtime started on {project}. Activity tracking is active.",
    "remote_ot_stopped": "Overtime stopped and clocked out. Your activity was uploaded.",
    "remote_ot_not_signed_in": "Sign in to the ERP server before starting overtime.",
    "remote_ot_error_title": "Overtime Error",
    "remote_ot_success_title": "Remote Overtime",
    "remote_ot_quit_title": "Active Overtime Session",
    "remote_ot_quit_message": (
        "An overtime session is still active. Stop it and clock out before quitting?"
    ),
    "overtime.outside_window": (
        "The overtime request is outside the allowed before/after shift window."
    ),
    "overtime.not_available_title": "Overtime Not Available",
    "overtime.clocked_in_blocked": (
        'You are clocked in on "{project}". Clock out first — an overtime request '
        "starts a new session, and only one session can be open at a time."
    ),
    "overtime.working_hours_blocked": (
        "This is working time: {projects}. Overtime is for the hours outside a "
        "project's schedule, so clock in normally for the shift instead of "
        "requesting overtime."
    ),
    "overtime.shift_window_blocked": (
        "No project is close enough to its shift: {projects}. Overtime can be "
        "requested from {before} hours before a shift starts until it starts, "
        "and from its end until {after} hours after it."
    ),
    "overtime.no_shift": "There is no scheduled shift for today, so overtime cannot be started.",
    "overtime.conflicting_attendance": (
        "Another attendance session is already open. Close it before starting overtime."
    ),
    "overtime.work_type_mismatch": (
        "This project is on-site only and does not support remote overtime from the desktop."
    ),
    "overtime.no_project_available": (
        "The server is not offering any project for a remote overtime request right now."
    ),
    "overtime.reason_required": "A reason is required to start overtime.",
    "overtime.in_progress": "An overtime request is already being sent. Please wait.",
    "overtime.clock_in_blocked": "The server blocked clock-in on this overtime request.",
    "overtime.project_closed": (
        'The project "{project}" is archived and no longer accepts attendance. '
        "Pick another project, or ask your manager to reactivate it."
    ),
    "overtime.generic": "The server rejected the overtime request ({code}): {message}",
    "overtime.network_error": "The ERP server is unavailable. Your local data is safe; please try again.",
})
TRANSLATIONS["ar"].update({
    "action_stop_overtime": "إيقاف الوقت الإضافي ({project})",
    "remote_ot_dialog_title": "بدء وقت إضافي عن بُعد",
    "remote_ot_project_label": "المشروع المسموح:",
    "remote_ot_reason_label": "السبب (إجباري):",
    "remote_ot_no_projects": "لا توجد مشاريع متاحة للعمل عن بُعد.",
    "remote_ot_resume": "استكمال طلب الوقت الإضافي الحالي #{id} (بدون إنشاء طلب جديد)",
    "remote_ot_start": "بدء الوقت الإضافي",
    "remote_ot_cancel": "إلغاء",
    "remote_ot_loading": "جارٍ تحميل المشاريع المسموحة...",
    "remote_ot_submitting": "جارٍ إنشاء طلب الوقت الإضافي وتسجيل الحضور...",
    "remote_ot_reason_required": "أدخل سببًا قبل بدء الوقت الإضافي.",
    "remote_ot_project_required": "اختر مشروعًا قبل بدء الوقت الإضافي.",
    "remote_ot_project_change_blocked": (
        "لا يمكن تغيير المشروع أثناء جلسة وقت إضافي نشطة؛ أوقف الوقت الإضافي أولًا."
    ),
    "overtime.project_switch_blocked": (
        "لا يمكن الانتقال لمشروع آخر أثناء جلسة نشطة. اعمل Clock-out من {project} أولًا، "
        "ثم اعمل Clock-in من جديد على المشروع الآخر."
    ),
    "notif_project_switch_blocked_title": "تغيير المشروع مرفوض",
    "remote_ot_started": "تم بدء الوقت الإضافي عن بُعد على مشروع {project}. التتبع نشط الآن.",
    "remote_ot_stopped": "تم إيقاف الوقت الإضافي وتسجيل الخروج. تم رفع نشاطك.",
    "remote_ot_not_signed_in": "سجّل الدخول إلى سيرفر ERP قبل بدء الوقت الإضافي.",
    "remote_ot_error_title": "خطأ في الوقت الإضافي",
    "remote_ot_success_title": "الوقت الإضافي عن بُعد",
    "remote_ot_quit_title": "جلسة وقت إضافي نشطة",
    "remote_ot_quit_message": "توجد جلسة وقت إضافي نشطة. هل تريد إيقافها وتسجيل الخروج قبل الإغلاق؟",
    "overtime.outside_window": "طلب الوقت الإضافي خارج النافذة المسموحة قبل/بعد الشيفت.",
    "overtime.not_available_title": "الوقت الإضافي غير متاح",
    "overtime.clocked_in_blocked": (
        'أنت مسجّل حضور على "{project}". سجّل الخروج أولًا — طلب الوقت الإضافي يفتح '
        "جلسة جديدة، وجلسة واحدة فقط يمكن أن تكون مفتوحة في نفس الوقت."
    ),
    "overtime.working_hours_blocked": (
        "أنت حاليًا داخل ساعات العمل الرسمية للمشاريع التالية:\n"
        "{projects}\n\n"
        "الوقت الإضافي مخصّص للساعات خارج جدول المشروع فقط، لذا سجّل حضورك "
        "العادي للشيفت بدلًا من طلب وقت إضافي."
    ),
    "overtime.shift_window_blocked": (
        "لا يمكنك بدء وقت إضافي الآن لأن الوقت الحالي خارج الفترة المسموحة لمشاريعك:\n"
        "{projects}\n\n"
        "يُسمح بطلب الوقت الإضافي قبل بداية الشيفت بـ {before} ساعة كحد أقصى، "
        "أو بعد نهايته بـ {after} ساعة كحد أقصى."
    ),
    "overtime.no_shift": "لا يوجد شيفت مجدول اليوم، لذا لا يمكن بدء وقت إضافي.",
    "overtime.conflicting_attendance": "توجد جلسة حضور مفتوحة بالفعل. أغلقها قبل بدء الوقت الإضافي.",
    "overtime.work_type_mismatch": (
        "هذا المشروع داخل المقر فقط ولا يدعم العمل الإضافي عن بُعد من التطبيق."
    ),
    "overtime.no_project_available": (
        "الخادم مش بيقدّم أي مشروع لطلب أوفر تايم عن بُعد دلوقتي."
    ),
    "overtime.reason_required": "يلزم إدخال سبب لبدء الوقت الإضافي.",
    "overtime.in_progress": "جارٍ إرسال طلب الوقت الإضافي بالفعل. يُرجى الانتظار.",
    "overtime.clock_in_blocked": "منع السيرفر تسجيل الحضور على طلب الوقت الإضافي هذا.",
    "overtime.project_closed": (
        "المشروع «{project}» مؤرشف ولم يعد يقبل تسجيل الحضور. "
        "اختر مشروعًا آخر، أو اطلب من مديرك إعادة تنشيطه."
    ),
    "overtime.generic": "رفض السيرفر طلب الوقت الإضافي ({code}): {message}",
    "overtime.network_error": "سيرفر ERP غير متاح. بياناتك المحلية آمنة؛ يُرجى المحاولة مرة أخرى.",
})


# Missing Clock-in banner + Remote Active banner (FR-04.3 & FR-05.1).
TRANSLATIONS["en"].update({
    "banner_missing_clockin_title": "You opened TTS without clocking in",
    "banner_missing_clockin_message": (
        "You are inside your shift hours, but there is no active Clock-in. "
        "Please clock in on the mobile app first so your hours are counted."
    ),
    "banner_auto_closed_title": "You were clocked out automatically",
    "banner_auto_closed_message": (
        "No activity on this device for {minutes} minutes, so your session was "
        "closed automatically. Your previous project is selected below — clock "
        "in again on it, or pick another project first."
    ),
    "banner_quit_closed_title": "You were clocked out when TTS closed",
    "banner_quit_closed_message": (
        "Closing the app ends the session it was tracking, so this one was "
        "closed. Clock in again on the mobile app to keep counting your hours."
    ),
    "banner_expected_project": "Expected project: {project}",
    "banner_previous_project": "Previous project: {project}",
    "banner_select_project": "Select project for Clock-in:",
    "banner_btn_clockin": "Clock In",
    "banner_loading_projects": "Loading eligible projects...",
    "banner_no_eligible_projects": "No remote projects are available right now.",
    "banner_clockin_in_progress": "Clocking in...",
    "banner_clockin_failed": "Could not clock in. Please try again.",
    "banner_reload_projects": "Reload projects",
    "banner_btn_retry": "I clocked in — Retry",
    "banner_btn_optout": "I don't want to record work",
    "banner_dismiss_hint": (
        "Closing this reminds you again in 30 minutes. You can also check any "
        "time from the tray icon."
    ),
    "action_clockin_check": "Clock-in — check again",
    "banner_help_link": "Why do I need to Clock-in?",
    "banner_help_title": "Clock-in Required",
    "banner_help_body": (
        "TTS Desktop only records your activity when you have an active Clock-in "
        "on the mobile app. Without a Clock-in, your hours are not counted."
    ),
    "banner_retry_checking": "Checking...",
    "banner_retry_no_clockin": "Clock-in not found yet. Make sure you clocked in on the mobile app.",
    "banner_retry_network_error": "Could not reach the server. Please try again.",
    "banner_remote_active_title": "You are now working Remote",
    "banner_remote_active_project": "Project: {project}",
    # A remote session on a no-shift day is overtime by the Server's rules;
    # never call it an ordinary Remote clock-in and never offer Clock-in here.
    "banner_remote_overtime_title": "You are working Remote Overtime",
    "banner_remote_overtime_project": "Overtime project: {project}",
    "banner_remote_overtime_message": (
        "No shift is scheduled today, so the Server books this time as remote "
        "overtime. A normal clock-in does not apply on a day off."
    ),
    "banner_remote_overtime_closed_title": "Your Remote Overtime was saved",
    "banner_remote_overtime_closed_message": (
        "No shift is scheduled today, so your work on {project} was booked as "
        "remote overtime and saved. A normal clock-in does not apply on a day off."
    ),
    "banner_remote_started_at": "Started at: {time}",
    "banner_duration": "Duration: {duration}",
    "banner_today": "Today: {duration}",
    "banner_btn_hide": "Hide",
    "optout_confirm_title": "Are you sure?",
    "optout_confirm_message": (
        "If you don't record work, the hours you work now won't be counted. "
        "You can still clock in later from the mobile app."
    ),
    "optout_confirm_yes": "Yes, I'm sure",
    "optout_confirm_back": "Go back",
})
TRANSLATIONS["ar"].update({
    "banner_missing_clockin_title": "أنت فتحت TTS بدون Clock-in",
    "banner_missing_clockin_message": (
        "أنت داخل ساعات العمل، لكن مفيش Clock-in نشط. "
        "لازم تعمل Clock-in من الموبايل الأول علشان يتم احتساب الساعات."
    ),
    "banner_auto_closed_title": "تم تسجيل خروجك تلقائيًا",
    "banner_auto_closed_message": (
        "مفيش نشاط على الجهاز من {minutes} دقائق، فتم تسجيل الخروج تلقائيًا. "
        "مشروعك السابق متحدد تحت — تقدر تعمل Clock-in عليه، أو تختار مشروع "
        "تاني الأول."
    ),
    "banner_quit_closed_title": "تم تسجيل خروجك لما قفلت TTS",
    "banner_quit_closed_message": (
        "قفل التطبيق بينهي الجلسة اللي كان بيتابعها، فاتقفلت. اعمل Clock-in "
        "تاني من الموبايل علشان ساعاتك تتحسب."
    ),
    "banner_expected_project": "المشروع المتوقع: {project}",
    "banner_previous_project": "المشروع السابق: {project}",
    "banner_select_project": "اختر المشروع للـ Clock-in:",
    "banner_btn_clockin": "تسجيل دخول (Clock-in)",
    "banner_loading_projects": "جاري تحميل المشاريع المتاحة...",
    "banner_no_eligible_projects": "مفيش مشاريع Remote متاحة دلوقتي.",
    "banner_clockin_in_progress": "جاري تسجيل الدخول...",
    "banner_clockin_failed": "تعذّر تسجيل الدخول. حاول مرة أخرى.",
    "banner_reload_projects": "تحديث المشاريع",
    "banner_btn_retry": "عملت Clock-in — إعادة المحاولة",
    "banner_btn_optout": "مش عايز أسجل الشغل",
    "banner_dismiss_hint": (
        "لو قفلت الرسالة دي هنفكّرك تاني بعد 30 دقيقة. وتقدر كمان تتحقق في أي "
        "وقت من أيقونة التطبيق في شريط المهام."
    ),
    "action_clockin_check": "Clock-in — تحقق مرة أخرى",
    "banner_help_link": "ليه محتاج Clock-in؟",
    "banner_help_title": "Clock-in مطلوب",
    "banner_help_body": (
        "TTS Desktop بيسجل نشاطك بس لما يكون فيه Clock-in نشط على الموبايل. "
        "بدون Clock-in، الساعات مش بتتحسب."
    ),
    "banner_retry_checking": "جاري التحقق...",
    "banner_retry_no_clockin": "لسه مفيش Clock-in. اتأكد إنك عملته على الموبايل.",
    "banner_retry_network_error": "تعذر الاتصال بالسيرفر. حاول تاني.",
    "banner_remote_active_title": "أنت الآن تعمل Remote",
    "banner_remote_active_project": "المشروع: {project}",
    "banner_remote_overtime_title": "أنت تعمل Remote Overtime",
    "banner_remote_overtime_project": "مشروع الوقت الإضافي: {project}",
    "banner_remote_overtime_message": (
        "مفيش شيفت مجدول النهاردة، فالسيرفر هيحسب الوقت ده وقت إضافي (remote "
        "overtime). الـ Clock-in العادي مش بيطبيق في يوم عطلة."
    ),
    "banner_remote_overtime_closed_title": "اتحفظ الـ Remote Overtime بتاعك",
    "banner_remote_overtime_closed_message": (
        "مفيش شيفت مجدول النهاردة، فشغلك على {project} اتحسب وقت إضافي (remote "
        "overtime) واتحفظ. الـ Clock-in العادي مش بيطبيق في يوم عطلة."
    ),
    "banner_remote_started_at": "بدأت من: {time}",
    "banner_duration": "المدة: {duration}",
    "banner_today": "اليوم: {duration}",
    "banner_btn_hide": "إخفاء",
    "optout_confirm_title": "متأكد؟",
    "optout_confirm_message": (
        "لو مش عايز تسجل الشغل، الساعات اللي هتشتغلها دلوقتي مش هتتحسب. "
        "هتقدر تعمل Clock-in بعدين لو غيرت رأيك."
    ),
    "optout_confirm_yes": "أيوه، متأكد",
    "optout_confirm_back": "رجوع",
})


def t(key: str, lang: str = "en", **kwargs: Any) -> str:
    """Translate a key into the target language ('en' or 'ar').

    Falls back to English if the translation is not found.
    """
    selected_lang = lang if lang in TRANSLATIONS else "en"
    text = TRANSLATIONS[selected_lang].get(key)
    if text is None:
        text = TRANSLATIONS["en"].get(key, key)

    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text

# Dashboard appearance (v1.5): the web dashboard palette is user-selectable.
TRANSLATIONS["en"].update({
    "sec_dashboard": "Dashboard appearance",
    "theme_light": "Light",
    "theme_dark": "Dark",
    "theme_warm": "Warm",
    "theme_hint": "Applies to the web dashboard. Reopen the dashboard after saving.",
    # Settings card title for retention/backup. It used to reuse the
    # "retention days" field label as the section heading, which read as a
    # duplicated prompt above the prompt.
    "sec_data": "Data & retention",
})
TRANSLATIONS["ar"].update({
    "sec_dashboard": "شكل الداشبورد",
    "theme_light": "فاتح",
    "theme_dark": "داكن",
    "theme_warm": "دافي",
    "theme_hint": "يُطبَّق على داشبورد الويب. أعد فتح الداشبورد بعد الحفظ.",
    "sec_data": "البيانات والاحتفاظ",
})
