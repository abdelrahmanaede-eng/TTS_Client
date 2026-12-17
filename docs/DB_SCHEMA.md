# Database Schema — TimeTracker

قاعدة البيانات من نوع **SQLite**، ومعرّفة في `timetracker/database.py` (الثابت `SCHEMA` + دوال الـ migrations في `_init_db`).

- **ملف القاعدة:** `%LOCALAPPDATA%/TimeTracker/data.db` (افتراضياً عبر `get_app_dir() / "data.db"`).
- **إصدار الـ schema الحالي:** `15` (ثابت `SCHEMA_VERSION`)، مخزّن في جدول `schema_version`.
- **النسخ الاحتياطي:** قبل أي ترقية schema يُعمل backup تلقائي في `Documents\TimeTracker\Backups`.

> ملاحظة: لا يوجد ملف `.db` داخل مجلد المشروع؛ الـ schema أدناه هو ما ينشئه الكود عند أول تشغيل.

---

## الجداول (6 جداول)

| # | الجدول | الغرض |
|---|--------|-------|
| 1 | `schema_version` | تخزين رقم إصدار الـ schema الحالي |
| 2 | `input_events` | أحداث الإدخال (طوابع زمنية + التطبيق النشط + المشروع) |
| 3 | `sessions` | جلسات الاجتماع / الإضافي / الاستراحة |
| 4 | `settings` | الإعدادات والقيم المساندة (key/value) |
| 5 | `projects` | المشاريع |
| 6 | `daily_summary` | ملخّصات يومية مجمّعة (للاحتفاظ بالبيانات بعد حذف الأحداث القديمة) |

---

## 1. `schema_version`
| العمود | النوع | القيود |
|--------|-------|--------|
| `version` | INTEGER | NOT NULL |

> صف واحد فقط يحمل رقم الإصدار (القيمة الحالية `6`).

## 2. `input_events`
| العمود | النوع | القيود / الافتراضي |
|--------|-------|-------------------|
| `ts` | INTEGER | **PRIMARY KEY** (طابع زمني يونكس) |
| `app_name` | TEXT | NULL — اسم التطبيق النشط، الافتراضي `Unknown` عند الإدراج |
| `source` | TEXT | DEFAULT `'input'` (مثلاً `input` / `confirm`) |
| `project_id` | INTEGER | NULL — يُضاف عبر migration، مرجع منطقي إلى `projects.id` |
| `day` | TEXT | NULL — اليوم بصيغة `YYYY-MM-DD` (محسوب محلياً ومُفهرس) |
| `remote_attendance_id` | TEXT | NULL — جلسة العمل عن بُعد من الخادم |
| `remote_project_id` | TEXT | NULL — معرّف المشروع عند الخادم |
| `remote_project_name` | TEXT | NULL — اسم المشروع عند الخادم |
| `context` | TEXT | NULL — وسم قصير للسطح الأمامي (تبويب متصفح `YouTube` أو اسم مزوّد اجتماع `Google Meet`)، بحد أقصى 80 حرفاً. لا يُخزَّن عنوان نافذة لتطبيق غير متصفح |

## 3. `sessions`
| العمود | النوع | القيود / الافتراضي |
|--------|-------|-------------------|
| `id` | INTEGER | **PRIMARY KEY AUTOINCREMENT** |
| `start_ts` | INTEGER | NOT NULL |
| `end_ts` | INTEGER | NULL — جلسة مفتوحة إذا كان NULL |
| `session_type` | TEXT | NOT NULL — CHECK في: `meeting`, `break` (قيمة `overtime` باقية في قيد الـCHECK للتوافق مع قواعد البيانات القديمة فقط؛ التطبيق لم يعد ينشئ جلسات overtime) |
| `source` | TEXT | NOT NULL — CHECK في: `auto`, `tray`, `manual` |
| `note` | TEXT | NULL |
| `reason` | TEXT | NULL |
| `is_pause` | INTEGER | NOT NULL DEFAULT `0` |
| `project_id` | INTEGER | NULL — مرجع منطقي **محلي** إلى `projects.id` (لا يُستخدم لمعرفات الخادم) |
| `meeting_project_id` | INTEGER | NULL — المشروع الذي اختاره الموظف في نافذة بدء المكالمة؛ يُرسل كـ `meetingProjectId` على صفوف `meeting` فقط في `client-sessions` |
| `remote_project_id` | INTEGER | NULL — مشروع جلسة العمل عن بُعد التي غطّت بداية المكالمة؛ يُرسل كـ `remoteProjectId` (اختياري) |
| `day` | TEXT | NULL — تاريخ البداية `YYYY-MM-DD` |
| `change_day` | TEXT | NULL — تاريخ آخر تعديل/إغلاق `YYYY-MM-DD` |

## 4. `settings`
| العمود | النوع | القيود |
|--------|-------|--------|
| `key` | TEXT | **PRIMARY KEY** |
| `value` | TEXT | NOT NULL |

> يُستخدم أيضاً لحفظ عدّاد إصدار البيانات لكل يوم بالمفتاح `dayver:YYYY-MM-DD`.

## 5. `projects`
| العمود | النوع | القيود / الافتراضي |
|--------|-------|-------------------|
| `id` | INTEGER | **PRIMARY KEY AUTOINCREMENT** |
| `name` | TEXT | NOT NULL, **UNIQUE** (مع `COLLATE NOCASE`) |
| `archived` | INTEGER | NOT NULL DEFAULT `0` |
| `created_ts` | INTEGER | NULL |
| `color` | TEXT | NULL |

## 6. `daily_summary`
| العمود | النوع | القيود / الافتراضي |
|--------|-------|-------------------|
| `date` | TEXT | **PRIMARY KEY** — `YYYY-MM-DD` |
| `worked_sec` | INTEGER | NOT NULL DEFAULT `0` |
| `overtime_sec` | INTEGER | NOT NULL DEFAULT `0` — عمود قديم للتوافق فقط؛ يُكتب دائماً `0` لأن الوقت الإضافي مملوك للخادم |
| `meeting_sec` | INTEGER | NOT NULL DEFAULT `0` |
| `break_sec` | INTEGER | NOT NULL DEFAULT `0` |
| `target_sec` | INTEGER | NOT NULL DEFAULT `0` — عمود قديم للتوافق فقط؛ العميل لم يعد يحسب أو يخزّن أهدافاً (الأهداف مملوكة للخادم) ويُكتب `0` |
| `app_secs` | TEXT | NOT NULL DEFAULT `'{}'` — JSON: ثوانٍ لكل تطبيق |
| `project_secs` | TEXT | NOT NULL DEFAULT `'{}'` — JSON: ثوانٍ لكل مشروع |
| `unclassified_meeting_sec` | INTEGER | NOT NULL DEFAULT `0` (أُضيف في v4) |
| `updated_ts` | INTEGER | NULL |
| `data_version` | INTEGER | NOT NULL DEFAULT `0` (أُضيف في v4) |

---

## 7. جداول العمل عن بُعد (Remote Work)

هذه الجداول تحفظ الأدلة التي ستُرفع إلى الخادم في مسار العمل عن بُعد، وهي منفصلة عن الجداول المحلية أعلاه.

| الجدول | الغرض |
|--------|-------|
| `remote_work_sessions` | لقطة جلسة العمل عن بُعد كما يراها الخادم (`trackerAllowed`، وقت الحضور، المشروع) |
| `remote_activity_segments` | المقاطع الثابتة (Segments) التي تُرفع إلى `POST /api/Attendance/tracker/activity-segments` |
| `remote_segment_outbox` | حالة الإرسال لكل مقطع (pending / uploading / synced / failed / terminal_*) |
| `remote_event_outbox` | حالة إرسال الطوابع الزمنية الخام إلى `POST /api/Attendance/tracker/events` |
| `remote_client_session_outbox` | حالة إرسال الاستراحات المغلقة إلى `POST /api/Attendance/tracker/client-sessions` |

أعمدة `remote_activity_segments`: `segment_id` (PK)، `attendance_id`، `project_id`، `project_name`، `application`، `context` (أُضيف في v14 — نفس وسم `input_events.context`، يُرسل إلى الخادم فقط عندما يعلن دعم `activityContextEnabled`)، `start_utc`، `end_utc`، `original_start_epoch`، `original_end_epoch`، `payload_hash`، `created_at_utc`، `updated_at_utc`.

جداول الـ outbox الثلاثة (`remote_segment_outbox`، `remote_event_outbox`، `remote_client_session_outbox`) تحمل كذلك عمودَي `tenant` و`user_id` (INT-015): كل صف يُوسم بالحساب الذي أنشأه، ولا يُرسل إلا لحسابه. الصفوف القديمة التي سبقت الترقية تُنسب مرة واحدة إلى أول حساب يسجّل الدخول (مفتاح `settings.outbox_scope_adopted`).

### مفاتيح `settings` التي يقرأها العميل

| المفتاح | الغرض |
|---------|-------|
| `dayver:YYYY-MM-DD` | عدّاد إصدار بيانات اليوم |
| `client_session_id_prefix` | بادئة hex ثابتة (uuid4) تُبنى بها هوية الجلسة المرسلة: `<prefix>:<rowId>` — تمنع تصادم `clientSessionId` بين جهازين أو إعادة تثبيت (INT-020) |
| `outbox_scope_adopted` | علامة أن صفوف الـ outbox القديمة نُسبت لحساب (تُكتب مرة واحدة) |

---

## الفهارس (Indexes)

| الفهرس | الجدول | الأعمدة |
|--------|--------|---------|
| `idx_events_ts` | `input_events` | `ts` |
| `idx_events_project` | `input_events` | `project_id` |
| `idx_events_day` | `input_events` | `day` |
| `idx_sessions_start_end` | `sessions` | `start_ts, end_ts` |
| `idx_sessions_open` | `sessions` | `session_type, end_ts` |
| `idx_sessions_project` | `sessions` | `project_id` |
| `idx_sessions_day` | `sessions` | `day` |
| `idx_sessions_change_day` | `sessions` | `change_day` |
| `idx_daily_summary_date` | `daily_summary` | `date` |

> ملاحظة: `date` في `daily_summary` هو PRIMARY KEY، لكن الفهرس `idx_daily_summary_date` يُنشأ صراحةً أيضاً.

---

## العلاقات (منطقية — لا توجد FOREIGN KEY صريحة)

- `input_events.project_id` → `projects.id`
- `sessions.project_id` → `projects.id`
- `daily_summary.date` يلخّص بيانات `input_events` و`sessions` لنفس اليوم.

## ملاحظات إضافية

- العطلات (holidays) لم تعد محفوظة محلياً؛ أصبحت مملوكة للخادم (`Hello.holidays`)، ومفاتيح `holidays` القديمة تُزال من `config.json` عند التحميل.
- الـ migrations تصير داخل معاملة واحدة (`BEGIN IMMEDIATE`) وهي idempotent، وتشمل:
  - إضافة أعمدة `app_name` / `source` / `project_id` / `day` إلى `input_events`.
  - إضافة `note` / `reason` / `is_pause` / `day` / `change_day` / `project_id` / `meeting_project_id` / `remote_project_id` إلى `sessions`.
  - ترقية قيود CHECK في `sessions` (إضافة `break` و`manual`).
  - إضافة `unclassified_meeting_sec` و`data_version` إلى `daily_summary`.
- كل الأعمدة المضافة حديثاً تُراجَع عبر `PRAGMA table_info` قبل الإضافة، حتى تعمل الترقية على قواعد بيانات قديمة جداً.
