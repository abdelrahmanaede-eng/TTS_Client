"""Compile the app package to native extension modules before packaging.

Release builds must not ship readable Python bytecode for ``time_tracker``:
PyInstaller alone only packs ``.pyc`` files that free tools (pyinstxtractor +
pycdc) turn back into source in minutes. This step compiles every module of
the package to a native ``.pyd`` (Cython -> C -> MSVC), so the shipped build
contains machine code instead of bytecode.

Output (``build_protected/``):

    main.py                       thin entry point (7 lines, copied as-is)
    time_tracker/**/*.pyd         compiled modules (no .py logic left behind)
    time_tracker/**/__init__.py   tiny package markers (kept as source)
    hidden_imports.json           import list for PyInstaller (see the spec)

The existing PyInstaller spec picks this folder up when ``TT_PROTECTED=1`` is
set (build_installer.bat sets it). Running PyInstaller directly without that
variable keeps the old development build from the source tree.

Usage:
    python scripts/compile_protected.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "time_tracker"
SRC_PKG = ROOT / PACKAGE
OUT = ROOT / "build_protected"
#: Scratch area: C sources + setup script + object files. Lives under build/
#: so the normal build folder carries it and PyInstaller --clean disposes it;
#: none of it ever reaches build_protected/ or the installer.
SCRATCH = ROOT / "build" / "protected_compile"

#: Modules that stay plain Python in the protected tree. ``command_decorator``
#: returns a wrapper function; Cython turns that nested function into a built-in
#: method that does not bind ``self`` when used as a class decorator.
PLAIN_MODULES = ("time_tracker/core/command_decorator.py",)

#: Cython directives: keep plain Python semantics (annotations stay hints, no
#: C-typed surprises) while compiling every function body to native code.
CYTHON_DIRECTIVES = {
    "language_level": "3",
    "annotation_typing": False,
    "embedsignature": False,
    "binding": False,
}


def _fail(message: str) -> int:
    print(f"[ERROR] {message}", file=sys.stderr)
    return 1


def _augment_msvc_env(env: dict[str, str]) -> None:
    """Add the Windows SDK include/lib/bin dirs when they are not on the env.

    setuptools finds cl.exe through the registry, but the Windows SDK paths
    come from the same lookup and are missing on machines where the SDK was
    installed standalone (or where registry queries are restricted). Prepending
    the newest installed SDK keeps the compile working there too; on a normal
    machine the paths are already present and this is a no-op.
    """
    if os.name != "nt":
        return
    kits = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10"
    include_root = kits / "Include"
    if not include_root.is_dir():
        return
    versions = []
    for entry in include_root.iterdir():
        if (entry / "ucrt").is_dir() and (entry / "um").is_dir() and (entry / "shared").is_dir():
            versions.append(entry.name)
    if not versions:
        return
    version = sorted(versions)[-1]
    inc_parts = [
        str(include_root / version / part)
        for part in ("ucrt", "shared", "um", "winrt", "cppwinrt")
        if (include_root / version / part).is_dir()
    ]
    lib_parts = [
        str(kits / "Lib" / version / part / "x64")
        for part in ("ucrt", "um")
        if (kits / "Lib" / version / part / "x64").is_dir()
    ]
    bin_dir = kits / "bin" / version / "x64"
    existing_inc = env.get("INCLUDE", "")
    if inc_parts and inc_parts[0].lower() not in existing_inc.lower():
        env["INCLUDE"] = os.pathsep.join(inc_parts + ([existing_inc] if existing_inc else []))
    existing_lib = env.get("LIB", "")
    if lib_parts and lib_parts[0].lower() not in existing_lib.lower():
        env["LIB"] = os.pathsep.join(lib_parts + ([existing_lib] if existing_lib else []))
    if bin_dir.is_dir() and str(bin_dir).lower() not in env.get("PATH", "").lower():
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    return ".".join(rel.parts)


def _is_plain_source(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    return rel in PLAIN_MODULES


def _prepare_sources() -> tuple[list[str], list[Path]]:
    """Copy the package into the scratch dir and return its module list."""
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    (SCRATCH / PACKAGE).mkdir(parents=True)

    modules: list[str] = []
    inits: list[Path] = []
    for src in sorted(SRC_PKG.rglob("*.py")):
        if "__pycache__" in src.parts:
            continue
        rel = src.relative_to(ROOT)
        dst = SCRATCH / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if src.name == "__init__.py":
            inits.append(rel)
        elif not _is_plain_source(src):
            modules.append(_module_name(src))
    return modules, inits


def _write_setup(modules: list[str]) -> Path:
    setup_path = SCRATCH / "setup_protected.py"
    ext_lines = "\n".join(
        f'    Extension("{name}", ["{name.replace(".", "/")}.py"]),' for name in modules
    )
    setup_path.write_text(
        "from setuptools import Extension, setup\n"
        "from Cython.Build import cythonize\n"
        "\n"
        "exts = [\n"
        f"{ext_lines}\n"
        "]\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    setup(\n"
        '        name="timetracker-protected",\n'
        "        ext_modules=cythonize(\n"
        "            exts,\n"
        "            nthreads=8,\n"
        f"            compiler_directives={CYTHON_DIRECTIVES!r},\n"
        '            build_dir="cython_c",\n'
        "            quiet=True,\n"
        "        ),\n"
        "    )\n",
        encoding="utf-8",
    )
    return setup_path


def _collect_hidden_imports(modules: list[str]) -> list[str]:
    """Every module PyInstaller must bundle for the compiled package.

    A native .pyd carries no bytecode, so PyInstaller's import scanner sees
    nothing inside it. Walking the original sources gives the full list of
    static imports (package modules + third-party dependencies); names that
    do not resolve to a real module are dropped so the build stays quiet.
    """
    import ast
    import importlib.util

    candidates: set[str] = set(modules)
    for src in sorted(SRC_PKG.rglob("*.py")):
        if "__pycache__" in src.parts:
            continue
        try:
            tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    candidates.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    continue
                candidates.add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        candidates.add(f"{node.module}.{alias.name}")

    # Running this file as a script puts scripts/ on sys.path, not the repo
    # root: without it every time_tracker.* name looks unresolvable and the
    # compiled modules would be left out of the PyInstaller bundle.
    root_str = str(ROOT)
    added = root_str not in sys.path
    if added:
        sys.path.insert(0, root_str)
    try:
        resolved: list[str] = []
        for name in sorted(candidates):
            if name in modules:
                resolved.append(name)
                continue
            try:
                spec = importlib.util.find_spec(name)
            except Exception:
                spec = None
            if spec is not None:
                resolved.append(name)
    finally:
        if added:
            try:
                sys.path.remove(root_str)
            except ValueError:
                pass
    return resolved


def _copy_shell_files(inits: list[Path]) -> None:
    """Put main.py, the __init__.py markers and plain modules into the output."""
    shutil.copy2(ROOT / "main.py", OUT / "main.py")
    plain = [Path(rel) for rel in PLAIN_MODULES if (ROOT / rel).is_file()]
    for rel in list(inits) + plain:
        dst = OUT / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)


def main() -> int:
    try:
        import Cython  # noqa: F401
    except Exception:
        return _fail(
            "Cython is required to compile the protected build. "
            f"Install it with: {Path(sys.executable).name} -m pip install cython"
        )

    started = time.monotonic()
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    modules, inits = _prepare_sources()
    if not modules:
        return _fail("No modules found to compile under time_tracker/.")

    print(f"[protect] Compiling {len(modules)} modules to native .pyd with Cython ...", flush=True)
    setup_path = _write_setup(modules)

    env = dict(os.environ)
    _augment_msvc_env(env)
    jobs = str(min(8, os.cpu_count() or 4))
    cmd = [
        sys.executable,
        str(setup_path),
        "build_ext",
        "--build-lib",
        str(OUT),
        "--build-temp",
        str(SCRATCH / "temp"),
        "--parallel",
        jobs,
    ]
    result = subprocess.run(cmd, cwd=str(SCRATCH), env=env, text=True, capture_output=True)
    if result.returncode != 0:
        tail = "\n".join((result.stdout + "\n" + result.stderr).splitlines()[-30:])
        return _fail(f"Cython/MSVC compilation failed:\n{tail}")

    ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".pyd"
    missing = [
        name for name in modules if not (OUT / (name.replace(".", "/") + ext_suffix)).is_file()
    ]
    if missing:
        return _fail("Compiled extension missing for: " + ", ".join(missing))

    _copy_shell_files(inits)
    hidden = _collect_hidden_imports(modules)
    (OUT / "hidden_imports.json").write_text(json.dumps(hidden, indent=2), encoding="utf-8")

    pyd_count = len(list(OUT.rglob("*.pyd")))
    allowed_py = {"main.py", "__init__.py", *[Path(rel).name for rel in PLAIN_MODULES]}
    py_left = [
        p.relative_to(OUT).as_posix()
        for p in OUT.rglob("*.py")
        if p.name not in allowed_py
    ]
    if py_left:
        return _fail("Source files left in the protected tree: " + ", ".join(py_left[:5]))

    elapsed = time.monotonic() - started
    total_bytes = sum(p.stat().st_size for p in OUT.rglob("*.pyd"))
    # Drop the scratch tree (copied sources, C files, objects): it is only
    # needed while compiling and never part of the shipped build.
    shutil.rmtree(SCRATCH, ignore_errors=True)

    print(
        f"[protect] OK: {pyd_count} native modules ({total_bytes / 1024 / 1024:.1f} MB), "
        f"{len(hidden)} hidden imports, in {elapsed:.0f}s -> {OUT}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
