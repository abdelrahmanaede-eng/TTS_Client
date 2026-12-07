# الباقي من مراجعة الكود

آخر تحديث: 2026-12-07 — الحالة دي هي المرجع الوحيد للشغل المتبقي في الكود.
التقرير الكامل (كل الملاحظات + طلبات السيرفر تيم): `Bussma_EA/CODE_REVIEW_2026-12-06.md`.
السجل الكامل للي اتعمل موجود في `timetracker/DECISIONS.md` (أقسام 31–33).

---

## ⚠️ مطلوب منك (برّه الكود)
- **SEC-01 — Revoke توكن GitHub:** التوكن القديم اتشال من `scripts/upload_release.py`،
  بس لسه لازم تعمل Revoke/rotation في GitHub وتراجع سجل النشاط.
  أي تأخير هنا يقلّل من قيمة باقي الإصلاحات الأمنية.

---

## مفتوح في الكود (مرتب حسب الحجم)

### 1. QUAL-01 — دالة الإعدادات العملاقة — 🔴 كبير
- **المكان:** `timetracker/time_tracker/ui/dialogs.py` — `show_settings_dialog_async()` (~830 سطر).
- **المطلوب:** تقسيمها إلى builder لكل تبويب + save/apply مشترك، من غير تغيير السلوك.

### 2. QUAL-02 (الباقي) — استثناءات مبتلعة — 🟢 صغير
- **اتعمل:** الـ 56 `except Exception: pass` بقوا `logger.debug(..., exc_info=True)` في كل الملفات
  (dialogs 40 · tray 5 · banner 2 · tracker 1 · updater 1)، والـ 7 اللي في `logging_setup.py`
  اتسابوا زي ما هما لأن أي لوج جوه الـ logging handler بيعمل recursion.
- **الباقي:** تضييق **نوع** الاستثناء (مش بس تسجيله) في الأماكن اللي نوعه معروف،
  وده تحسين تدريجي مش بلوكر.

---

## اتقفل في جولة 2026-12-07 (P3)
- **PERF-02:** اتصال SQLite واحد متخزّن لكل قاعدة بدل اتصال لكل عملية، والـ `sleep` بقى برّه الـ lock.
  **12.5ms → 0.01ms لكل عملية؛ الاختبارات 224 ثانية → 48؛ smoke test 108 → 7.6 ثانية.**
  التفاصيل في `DECISIONS.md` §52، والاختبارات في `tests/test_database_connection.py` (9).
- **QUAL-02:** 49 `except Exception: pass` بقوا بيسجلوا في اللوج (debug + traceback).
- **نظافة:** 7 imports/متغيرات ميتة اتشالوا + 6 imports ميتة في `scripts/` → `pyflakes` صفر نتائج.
- **git:** `test_output.txt` و`tests_out.txt` اتشالوا من الـ index واتضافوا لـ `.gitignore`.
- **أمان:** مقارنة توكن الداشبورد بقت `hmac.compare_digest`.

## اتقفل في جولة 2026-12-06 (للعلم فقط)
- **زر Diagnostics Bundle** كان بيرمي `NameError` (import ناقص) — اتصلح + `tests/test_tray_wiring.py`.
- **رابط التحديث التلقائي** كان بيبني التاج `v1_5_4` بدل `v1.5.4` → 404. بقى منقّط + اختبارين.
- **الداشبورد** كان بيحسب اليوم بمنطقتين زمنيتين. الكلاينت بقى ما يبعتش `timeZoneId` إلا لو مطلوب، و"اليوم" بييجي من السيرفر.
- **أحداث السيرفر الجديدة:** `SessionClosed` + `lastClosedSession` + `recentOvertimeDecisions` بقوا مقروءين ومستهلكين (Toast بالسبب + إشعار قرار الأوفرتايم، بمنع تكرار بعد restart).
- **سيرفر الداشبورد المحلي** بقى `ThreadingTCPServer` (طلب تقيل ما بيحجزش الصفحة).
- **إيقاع رفع الـ Outbox** بقى 60 ثانية بدل 30.
- **`clock_out_remote()`** ما بقاش يبعت `departure: "leavingEarly"` للأوفرتايم — بقى باراميتر اختياري.
- **رسالة "المشروع مؤرشف"** بقت بتقول اسم المشروع (`{project}` في EN وAR).
- **التوثيق:** README (الإصدار + عدد الاختبارات + وصف `reporting/`) وترقيم `DECISIONS.md` اتظبطوا.

## اتقفل في جولة 2026-11-30 (للعلم فقط)
- **SEC-07 (الباقي):** التوكن اتحذف من سجل المتصفح (history.replaceState) ومن سجلات
  الخادم (redaction في `log_message`) ومن ملف الداشبورد على القرص.
- **PERF-06:** أعمدة `day` / `change_day` محسوبة ومُفهرسة + backfill للقواعد القديمة،
  و`get_recorded_dates` / `get_last_data_change_by_day` ما بيعملوش full scan بعد كده.
  رقم الـ schema بقى 6.
- اختبارات جديدة: `tests/test_perf06_sec07.py` (4).
- **تحسين الداشبورد:** الـ Timeline بقى يعرض نطاق العمل الفعلي (09:00–18:00 مثلًا)
  بدل 24 ساعة ثابتة، مع ruler ديناميكي — `tests/test_timeline_window.py` (4).
- **إصلاح Refresh:** زرار التحديث/F5 بقى شغال عبر Strict cookie + sessionStorage (التوكن مش في
  السجل ولا في ملف الداشبورد)، وفشل التحديث بقى بيظهر رسالة بدل ما يعمل reload لصفحة 401.
- **RTL:** مؤشرات الـ Checkbox/Radio بقت على اليمين في العربي (ttk layout + factory موحّد)،
  وترجمة قائمة التراَ بقت بتمرّ عبر `bidi_text`. سهم القوائم الفرعية في قائمة Windows الأصلية
  مش قابل للعكس من Python (حدّ المنصّة). `tests/test_rtl_widgets.py` (6).
- **الاختبارات الكاملة:** `python -m pytest tests -q` → آخر نتيجة مرجعية حديثة **784 passed** (2026-12-06).
- **Attendance boundary / targets / data UI (2026-11-30):** التسجيل مربوط بـ clock-in الفعلي؛ الشيفت أو الأوفرتايم وحدهما لا يسمحان بالتسجيل. Pause متاح فقط أثناء clock-in والتسجيل، وclock-out يلغي حالة الإيقاف. أزيلت أهداف daily/weekly/monthly المحلية وحسابات target/remaining، وأزيل خيار «Open Data Folder» من القائمة. اختبارات الانحدار في `tests/test_attendance_boundaries.py` بالإضافة إلى التحديثات في الاختبارات القائمة.
- **Auto Clock-out بعد 5 دقائق غياب (2026-12-07):** `core/away_clockout.py` بيقرر إن الشيفت
  بقى بعيد بدرجة كافية (idle أو قفل الشاشة — القفل بيتقاس من لحظة القفل، مش من أرضية الـ30 دقيقة)،
  و`TrayApp` بيقفل الـ attendance عبر نفس endpoint الموبايل (`clock-out` + `departure=break`).
  الحالة `CLOCKED_OUT` بقت تفرّق بين خروج الموظف بنفسه وخروج تلقائي: التلقائي بيرجّع
  بانر «اتسجّل خروجك تلقائيًا — اعمل Clock-in من الموبايل» بدل ما يسكت.
  القفل الكامل للبرنامج/الجهاز يفضل مسؤولية السيرفر (FR-08) — الديسكتوب بيعرض التنبيه عند الرجوع.
  `tests/test_away_clockout.py` (21) + `TestAutomaticClose` (10). الإجمالي: **831 passed**.
