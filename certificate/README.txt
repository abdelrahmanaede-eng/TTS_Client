تثبيت شهادة Bussma لبرنامج TimeTracker
=======================================

الخطوات (مرة واحدة فقط لكل جهاز):
-----------------------------------
1. فك ضغط الملف المضغوط في أي مكان على الجهاز.
2. اضغط مرتين على  Install-Certificate.cmd
3. لو ظهرت رسالة Windows تطلب الإذن ("Do you want to allow this app to make changes?") اضغط  Yes.
   - لو مش معاك صلاحية Administrator، الشهادة هتتثبت لحسابك فقط، وده كفاية.
4. لما تشوف الرسالة الخضراء  [OK] The Bussma certificate is installed  يبقى خلصت.
5. بعدها شغّل  TimeTracker_Setup.exe  عادي.

ملحوظات:
--------
- لو ظهر تحذير أمن من Windows أثناء التثبيت يسألك هل تثق في الشهادة دي، اضغط Yes.
- الملف ده مفيهوش أي برنامج: هو شهادة عامة فقط (المفتاح الخاص محفوظ عند شركة Bussma).
- عشان تشيل الشهادة من الجهاز: اضغط مرتين على  Uninstall-Certificate.cmd

Install the Bussma certificate for TimeTracker (English)
--------------------------------------------------------
1. Extract this zip anywhere on the PC.
2. Double-click  Install-Certificate.cmd  and click Yes if Windows asks for permission.
3. When you see the green [OK] message, run  TimeTracker_Setup.exe  as usual.
   Without administrator rights the certificate is installed for your user account only, which is fine.
   To undo: double-click  Uninstall-Certificate.cmd
