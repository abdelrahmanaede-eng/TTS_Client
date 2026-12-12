# الباقي من مراجعة الكود

آخر تحديث: 2026-12-09 — الحالة دي هي المرجع الوحيد للشغل المتبقي في الكود.
التقرير الكامل (طلبات السيرفر تيم + اللي برّه الكود): `Bussma_EA/CODE_REVIEW_2026-12-06.md`.
السجل الكامل للي اتعمل موجود في `timetracker/DECISIONS.md`.

**آخر نتيجة مرجعية:** `python -m pytest tests -q` → **1098 passed / 0 failed**.

---

## ⚠️ مطلوب منك (برّه الكود)
- **SEC-01 — Revoke توكن GitHub:** التوكن القديم اتشال من `scripts/upload_release.py`،
  بس لسه لازم تعمل Revoke/rotation في GitHub وتراجع سجل النشاط.
  أي تأخير هنا يقلّل من قيمة باقي الإصلاحات الأمنية.
- **شهادة توقيع الـ installer — القرار (2026-12-07): مش هنجيب شهادة مدفوعة دلوقتي.**
  الـ pipeline جاهز بالكامل (`scripts/signing.py` + `build_installer.bat` + `upload_release.py`)،
  ومفيش environment variables مطلوبة. يعني **مفيش حاجة متعطّلة** — التحديثات شغالة بالـ hash،
  والموظفين اللي البرنامج عندهم مش متأثرين خالص.
  الأثر الوحيد: أول تنزيل على جهاز فيه **Smart App Control** بيتوقف. الحل المجاني =
  إطفاء SAC على الجهاز، أو الجهاز يكون enterprise-managed (Windows بيقفلها لوحده).
  الشهادة الذاتية **مش** بتعدّي الـ block ده. النص الجاهز للإرسال للموظفين:
  `docs/INSTALL_NOTE.md` · التفاصيل: `docs/SIGNING.md` · الفحص: `scripts/smart_app_control.ps1`.
  **متظبطش `required_update_publisher`** لحد ما الشهادة تبقى موجودة.
- **مجلد `dist_build_1203c/`:** بقايا build قديم (44 ميجا) — امسحه من الـ Explorer.
- **قرار FR-04.5:** تسجيل النشاط خارج الـ Clock-in كـ Uncounted ولا منع؟ (بيوقف بندين في الـ BRD).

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

## قرار 2026-12-09 — التسجيل على `trackerAllowed` لوحده (INT-006)

قرار صاحب الشركة. التفاصيل في `DECISIONS.md` §70.

- **اللي اتغيّر:** التسجيل بقى بيتبع `trackerAllowed` اللي جاي من السيرفر مع الجلسة،
  ومش بيتأثر بخطة اليوم. قبل كده كان في وضع «Remote فقط» البرنامج بيرفض جلسة
  `trackerAllowed = true` لو خطتك النهاردة on-site — يعني كان بيرفض جلسة السيرفر نفسه
  قَبِلها، والموظف فاكر وقته بيتحسب وهو مش بيتحسب.
- **الإشعار `notif_on_site_session` اتشال** (EN + AR) لأنه مبقاش ليه حالة.
  `notif_tracker_off` فضل زي ما هو.
- **الأوفر تايم:** قائمة المشاريع بقت بتعرض كل مشاريع السيرفر (مش بتخبي الـ on-site)،
  والحارس اللي كان بيرفض الـ on-site قبل الـ clock-in اتشال — السيرفر هو اللي بيقرر.
  رسالة القائمة الفاضية بقت `overtime.no_project_available`.
- **`remote_only_projects` اتشال بالكامل** (config + checkbox + الفلتر + `remote_only` في
  `resolve_shift_window` و`get_clock_in_options`). قائمة الإعدادات بقت بتعرض المشاريع اللي
  `trackerAllowed` مفعّل عليها بس، والأوفر تايم بيعرض كل اللي السيرفر بيقدّمه.
- **اختبارات:** 1098 passed. واتشال بلوك INT-006 المكرر مرتين في
  `tests/test_remote_only_gate.py` (نص الاختبارات كان مش بيشتغل أصلاً).

## قرار 2026-12-09 — Auto Clock-out بعد 10 دقايق غياب بدل 5

طلب من صاحب الشركة. التفاصيل في `DECISIONS.md` §68.

- **اللي اتغيّر:** `AUTO_CLOCKOUT_GRACE_SECONDS` بقى `600` بدل `300` — الجلسة بتتقفل بعد 10 دقايق
  من غير input أو بعد 10 دقائق من قفل الشاشة. سبب الإغلاق والإشعارات بتقرا الدقايق من الرقم ده.
- **Quit ما اتغيّرش:** الضغط على Quit بيقفل الجلسة فورًا، مفيش انتظار قبلها ولا بعدها.
- **مربوط بالسيرفر (INT-016):** الـ no-contact sweep بتاع السيرفر لسه 5 دقايق. طالما البرنامج شغّال
  والتسجيل شغّال، الجهاز بيكلم السيرفر كل دقيقة فالسيرفر مش بيقفل. لكن لو الجهاز نام أو النت فصل
  والبرنامج سايب الجلسة مفتوحة، السيرفر هيقفلها بعد 5 دقايق مش 10 — عشان الـ 10 تبقى كاملة
  لازم فريق السيرفر يزوّد المدة دي برضه.
- **توقف التسجيل بعد انقطاع اتصال بقى 10 دقايق برضه** (`OFFLINE_CAPTURE_CUTOFF_SECONDS = 600` بدل 300):
  لو حد شغّال والنت فصل 10 دقايق ورجع، الـ 10 دقايق بيتسجلوا وبيترفعوا للسيرفر أول ما الاتصال
  يرجع. التفاصيل في `DECISIONS.md` §69.
- **نص السيناريو لسه على السيرفر:** لو الخادم قفل الجلسة أثناء الانقطاع، البرنامج بيرفع اللي سجّله
  وبعدين بيقف. عشان الجلسة نفسها تفضل مفتوحة والـ 10 دقايق تتعدّ كلها، لازم فريق السيرفر
  يزوّد مدة الـ no-contact sweep من 5 لـ 10 دقايق.

> **تحديث 2026-12-12:** البند ده اتقفل. فريق السيرفر أكّد إن الـ no-contact sweep بقى **10 دقايق**
> من 2026-12-09 (كان 5 من 7 ديسمبر)، وإن الشرط هو **أي request** من الديسكتوب — مش نشاط متتبَّع،
> يعني جهاز سايب البرنامج شغّال وبيسأل السيرفر كل شوية مش بيتقفل أبدًا. مفيش استثناء للأوفرتايم،
> وأول إغلاق بيحصل هو اللي بيكسب (إغلاق 23:59 لسه شغّال طالما الديسكتوب بيكلم السيرفر).
> يعني نصّين الـ 10 دقايق بقوا متساويين. الكومنتات في `remote_eligibility.py` و`tts_api.py`
> و`tray.py` اتحدّثت بالرقم الجديد.

## اتقفل في جولة 2026-12-09 (تدقيق التكامل — 15 بند من فريق الـ backend)

التقرير الأصلي (18 بند) اتسلّم في `tts-client-integration-audit-2026-12-09-handoff.md`،
والسبب/الإصلاح/الاختبار لكل بند في `DECISIONS.md` §67. البنود اللي كانت **مطلوبة مننا** كلها اتقفلت:

| البند | الخطورة | اللي كان بيحصل |
|---|---|---|
| INT-001 | 🔴 Critical | Away/Quit clock-out كان بيقفل حضور **on-site** و**mission** (كان بياخد الـ attendanceId من `/state`). بقى يقفل بس جلسة الـ hub المسموح بها ومسجّلة من الجهاز ده |
| INT-005 | 🟠 High | clock-in الأوفرتايم عن بُعد كان **دايمًا** 400 (`UserId` ناقص) — بقى بيبعته |
| INT-006 | 🟠 High | الخطط المرنة (`flexibleWorkType`) واليوم الريموت في خطة on-site مكانوش بيتسجلوا خالص |
| INT-007 | 🟠 High | خطأ شبكة وقت البدء كان بيوقف البرنامج صامت، وlogin فاشل كان بيمسح `device_token` |
| INT-015 | 🟡 Medium | صفوف الـ outbox مكانتش مربوطة بالحساب: شغل A كان بيترفع كوقت B |
| INT-020 | 🟡 Medium | `clientSessionId` كان رقم الصف المحلي → جهازين بيتصادموا. بقى `<uuid4-hex>:<rowId>` |
| INT-017 | 🟡 Medium | Hello فاشل مؤقتًا كان بيطفي التسجيل لحد 10 دقايق. بقى الإطفاء لـ `reauth_required` بس |
| INT-019 | 🟡 Medium | الاجتماعات والأوفرتايم مكانوش بيترفعوا (`break` بس) — الداشبورد كان 0/0 |
| INT-018 | 🟡 Medium | حساب لازم يغيّر الباسورد كان بيدخل وبعدها 403 على كل حاجة. بقى بيقرأ `isPasswordChanged` وبيقف بالرسالة |
| INT-032 | 🟢 Low | بعد 500 استراحة متزامنة، الاستراحة 501 مكانتش بتتحط في الطابور |
| INT-033 | 🟢 Low | 403 مؤقت كان بيوقف الدفعة 24 ساعة — بقى ساعة + `clear_holds` بعد Hello/دخول ناجح |
| INT-035 | 🟢 Low | flush كان بيسجّل مقطع نهايته في المستقبل (900 ثانية) والسيرفر بيرفضه ويمسحه |
| INT-036 | 🟢 Low | شارة "final" مكانتش بتظهر — الـ normaliser كان بيقرأ camelCase ويكتب فوق snake_case |
| INT-037 | 🟢 Low | الـ hub كان بيبطّل reconnect بعد 15 ثانية. بقى 1→60 ثانية وبيكرّرها، وHello الـ HTTP بقى بيعلن نفس الإعلانات |
| INT-038 | 🟢 Low | أول 10 خطط حضور بس كانت بتتقرأ — بقى `pageSize=100` مع تتبّع `totalCount` |

- **مش شغلنا:** INT-016 و INT-034 (السيرفر) — مفيش تغيير عندنا.
- **إجابات مستحقة للسيرفر تيم:** INT-018 (اخترنا: الكلاينت يقرأ الفلاج ويقول «غيّر الباسورد من التطبيق أولاً»،
  وكود خطأ من عندهم يبقى fallback) · INT-052 (`captureTabTitles`/`title` مش مقروءين **بشكل مقصود**؛
  إحنا بنقرأ `activityContextEnabled` ونبعت `context`).
- **متعمّدش:** `settings.syncIntervalSeconds` و`Hello.canRequestModification`/`modificationDeadlineUtc` لسه مش مقروءين
  (الأول تغيير سلوك لكل الحسابات، والتاني بيخص ميزة مش موجودة عندنا).
- **اختبارات:** 1097 passed (كانوا 1060 قبل الجولة).

## اتقفل في جولة 2026-12-07 (§5 — Logic / UI / Performance)

### §5.1 Logic
- **سبب توقف التسجيل في التراَي:** `CapturePolicy.block_reason` بيرجّع سبب واحد بأولوية واضحة
  (`no_session` → `tracking_off` → `project_blocked` → `offline`)، والتراَي بيعرضه في الـ tooltip
  وفي صف `Recording:` جوه submenu الحالة، مع صف `Last sync:` (`erp_last_sync`).
- **Flush فوري عند رجوع الاتصال:** `_on_signalr_hello` بينادي `_request_remote_flush()`،
  فالـ Outbox بيتفضّى أول ما الـ hub يرجع بدل ما يستنى الإيقاع.
- **منع تكرار طلب الأوفرتايم:** 3 حرّاس (`_overtime_flow_lock` · `_overtime_dialog_opening` ·
  `_overtime_submit_in_progress`) — دبل كليك بقى بيقول "الطلب شغال" بدل ما يعمل طلبين.
- **clock-out خسر السباق مش خطأ:** السيرفر بيقفل الجلسة بعد 5 دقايق من غير contact، والـ away guard
  عندنا بيقفل بعد 10 دقايق غياب (كانوا 5 لحد 2026-12-09) — فممكن نتأخر عنه. `AlreadyClockedOut` و`NoOpenAttendance`
  بقوا **نجاح** في `clock_out_remote` بدل `TrackerApiError`، فمفيش "sync failed" لساعة اتقفلت خلاص.
  `DECISIONS.md` §59، والاختبارات في `tests/test_tts_api.py` (11).
- **باگ `succeeded`:** الـ parser كان بيقرأ `success` بس، والسيرفر بيبعت **`succeeded`** — فـ
  `succeeded: false` كان بيتقرأ `None` ويرجع `True` (نجاح كاذب صامت، أسوأ من الفشل الكاذب).
  بقى يقرأ الاتنين ويمرّرهم على `_optional_bool`، والحقل الغايب يفضل `None` مش `True`. §59.
- **الـ device claim:** الـ auto clock-out بتاع السيرفر بيشتغل بس على التوكن اللي فيه
  `tracker_device_id`، والكلاينت ما كانش بيعمل refresh غير على 401 — وتوكن طويل العمر ممكن
  ما يوصلش لـ 401 أبدًا. بقى فيه **refresh إجباري مرة واحدة لكل تنصيب**
  (`_start_device_claim_refresh` + فلاج `device_claim_refreshed_v1` بيتحفظ بعد النجاح بس).
  `DECISIONS.md` §60.
- **المنطقة الزمنية غير الصالحة:** `_zone()` بترجّع `None` لأي id مش IANA (زي
  `"Egypt Standard Time"`)، فكل نوافذ الشيفت بتتلغي والتسجيل بيقف — وده كان **صامت**. بقى
  بيتسجل **مرة لكل id مختلف** مع الإصلاح المطلوب في الرسالة. `DECISIONS.md` §61،
  واختبارين في `tests/test_tray_status_and_guards.py`.
- **اختبارات:** `tests/test_tray_status_and_guards.py` (21 + 2).

### §5.2 UI / UX
- **باليتة واحدة للداشبورد والنوافذ:** `ui/theme.py` فيه light/dark/warm مطابقة لتوكنز الداشبورد،
  و`UI` proxy بيقرأ الباليتة النشطة وقت فتح النافذة. `set_active_theme` بيتنادى من `TrayApp.__init__`
  ومن حفظ الإعدادات. الـ light بيسيب widgets الويندوز الأصلية زي ما هي.
  التفاصيل في `DECISIONS.md` §56، والاختبارات في `tests/test_ui_theme.py` (7).
- **البانر:** بقى **قابل للسحب** (النافذة borderless، فالسحب بيتم يدويًا ومحدود بشاشة الجهاز)،
  و**✕ / Escape بقى snooze 30 دقيقة** بدل إخفاء نهائي — `DECISIONS.md` §57.
  اختبارات: `tests/test_banner_hide.py` (12) + `TestSnooze` في `tests/test_missing_clockin_state.py` (5).
- **الداشبورد — طباعة:** `@media print` بيحوّل للباليتة الفاتحة، بيشيل كل الكنترولز، بيفتح الـ log،
  وبيمنع تقسيم الكروت على صفحتين + زرار "طباعة/حفظ PDF" (`action.print`).
- **الداشبورد — skeleton loader:** بدل الشاشة الفاضية وقت نداءات السيرفر التقيلة،
  و`aria-busy` على المحتوى.
- **Accessibility:** `aria-*` من 12 → **54**: `role="status"` + `aria-live` على شريط الحالة
  والبanners وحالة الـ official، `role="group"` + `aria-labelledby` على كل KPI card،
  و`role="tablist"`/`tab`/`tabpanel` مع `aria-selected` وتنقّل بالأسهم.

### §5.3 Performance
- **كاش `/api/data`:** TTL 15 ثانية + `?refresh=1` بيتخطاه، والفحص المزدوج جوه الـ fetch lock
  بيمنع إن دفعة طلبات تعمل أكتر من نداء سيرفر واحد. زرار التحديث دايمًا بيكسب.
- **`/api/official` بقى متوازي:** الـ 3 قراءات (day dashboard · timeline · 14-day trend) بقوا
  على pool واحد، فوقت الفتح بقى **أطول قراءة** بدل مجموعهم — `DECISIONS.md` §58،
  `tests/test_official_parallel.py` (2).

## اتقفل في جولة 2026-12-07 (التوقيع و Smart App Control)

- **باگ في فحص التوقيع:** `verify_authenticode` كان بيبعت مسار الملف كـ argument بعد
  `-Command`، وباورشل بتحوّلهم **نص أمر** مش `$args` — فـ `$args[0]` كان `null`، والاستعلام
  بيرجع فاضي، والفحص بيرفض. ده كان مستخبي طول ما `required_update_publisher` فاضي؛
  أول ما يتظبّط، **كل تحديث كان هيترفض** حتى الموقّع صح. المسار بقى بيمرّ في environment
  والـ command بقى ثابت. `DECISIONS.md` §62، و`tests/test_update_signing.py` (25).
- **الـ build بقى يرفض ينشر installer الـ updater هيرفضه:** `scripts/signing.py` بيحل الشهادة
  من `signing.json` أو من الـ store، `build_installer.bat` بيوقّع وبعدها بيتحقق،
  و`upload_release.py` بيعيد الفحص قبل الرفع. يعني تثبيت publisher مش ممكن يحجز الموظفين
  على نسخة قديمة. والتوقيع بقى فيه `/tr` — من غيره كل installer هيفشل يوم ما الشهادة تنتهي.
- **التوقيع بقى تلقائي:** `build_installer.bat` بينادي `signing.py resolve` لو مفيش
  `SIGN_CERT_THUMBPRINT`، فمفيش environment variables مطلوبة — شغّل الملف وخلاص.
- **`docs/SIGNING.md`:** الحاجة اللي مش ممكن هندستها: **Smart App Control بيقبل بس شهادات
  من CA جوه Microsoft Trusted Root Program**. الشهادة الذاتية بتأمّن قناة التحديث
  لكن **مش** بتعدّي الـ block. و`scripts/smart_app_control.ps1` بيقول حالة الجهاز فورًا.

## اتقفل في جولة 2026-12-07 (P3)
- **PERF-02:** اتصال SQLite واحد متخزّن لكل قاعدة بدل اتصال لكل عملية، والـ `sleep` بقى برّه الـ lock.
  **12.5ms → 0.01ms لكل عملية؛ الاختبارات 224 ثانية → 48؛ smoke test 108 → 7.6 ثانية.**
  التفاصيل في `DECISIONS.md` §55، والاختبارات في `tests/test_database_connection.py` (9).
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
- **Auto Clock-out بعد غياب (2026-12-07، والمدة بقت 10 دقايق في 2026-12-09):** `core/away_clockout.py` بيقرر إن الشيفت
  بقى بعيد بدرجة كافية (idle أو قفل الشاشة — القفل بيتقاس من لحظة القفل، مش من أرضية الـ30 دقيقة)،
  و`TrayApp` بيقفل الـ attendance عبر نفس endpoint الموبايل (`clock-out` + `departure=break`).
  الحالة `CLOCKED_OUT` بقت تفرّق بين خروج الموظف بنفسه وخروج تلقائي: التلقائي بيرجّع
  بانر «اتسجّل خروجك تلقائيًا — اعمل Clock-in من الموبايل» بدل ما يسكت.
  القفل الكامل للبرنامج/الجهاز يفضل مسؤولية السيرفر (FR-08) — الديسكتوب بيعرض التنبيه عند الرجوع.
  `tests/test_away_clockout.py` (21) + `TestAutomaticClose` (10). الإجمالي: **831 passed**.
