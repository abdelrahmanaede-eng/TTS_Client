# -*- mode: python ; coding: utf-8 -*-

import json
import os
import re

# Java JDKs may ship copies of Windows API-set DLLs in their bin directory.
# PyInstaller can mistake those shims for app dependencies and bundle them.
os.environ["PATH"] = os.pathsep.join(
    entry
    for entry in os.environ.get("PATH", "").split(os.pathsep)
    if not re.search(r"(?:^|[\\/])jdk-[^\\/]+[\\/]bin[\\/]?$", entry, re.IGNORECASE)
)

_spec_dir = globals().get('SPECPATH') or os.getcwd()
_local_server_hook = os.path.join(
    _spec_dir, 'time_tracker', 'system', 'server_local.py'
)

# Release builds (build_installer.bat) set TT_PROTECTED=1 after
# scripts/compile_protected.py compiled the package to native .pyd modules.
# The protected tree has no readable .py logic and no .pyc, so PyInstaller
# cannot discover imports by scanning bytecode: the module list comes from
# build_protected/hidden_imports.json instead.
_protected = os.environ.get("TT_PROTECTED") == "1"
if _protected:
    _protected_dir = os.path.join(_spec_dir, "build_protected")
    _entry = os.path.join(_protected_dir, "main.py")
    _hidden_file = os.path.join(_protected_dir, "hidden_imports.json")
    if not os.path.isfile(_entry) or not os.path.isfile(_hidden_file):
        raise SystemExit(
            "TT_PROTECTED=1 but build_protected/ is missing or incomplete; "
            "run scripts/compile_protected.py first."
        )
    with open(_hidden_file, "r", encoding="utf-8") as _fh:
        hiddenimports = list(json.load(_fh))
    pathex = [_protected_dir]
else:
    _entry = os.path.join(_spec_dir, "main.py")
    hiddenimports = []
    pathex = []

if os.path.isfile(_local_server_hook) and "time_tracker.system.server_local" not in hiddenimports:
    hiddenimports.append('time_tracker.system.server_local')

a = Analysis(
    [_entry],
    pathex=pathex,
    binaries=[],
    datas=[
        (os.path.join(_spec_dir, 'assets'), 'assets'),
        (os.path.join(_spec_dir, 'scripts', 'post_update_prompt.ps1'), 'scripts'),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'pandas', 'scipy', 'matplotlib'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TimeTracker',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # Avoid UPX-packed binaries, which can trigger heuristic antivirus alerts.
    # This does not replace Authenticode signing or guarantee Smart App Control approval.
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/app.ico'],
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='TimeTracker',
)
