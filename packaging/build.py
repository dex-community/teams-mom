#!/usr/bin/env python3
"""Build a ready-to-use app: .app + .dmg on macOS, zipped .exe on Windows.

Run:  uv run python packaging/build.py
Needs: uv on PATH, PyInstaller (installed transiently by uv), macOS hdiutil for the DMG.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build" / "packaging"
DIST = ROOT / "dist"
APP_NAME = "teams_mom"


def run(cmd: list[str], cwd: Path | None = None) -> None:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], cwd=cwd or ROOT, check=True)


def tool_dir() -> Path:
    """Directory holding the real uv/uvx binaries (dereference Homebrew links)."""
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv not found on PATH.")
    uvx = shutil.which("uvx")
    if not uvx:
        raise SystemExit("uvx not found on PATH.")
    uv_dir = Path(os.path.realpath(uv)).parent
    uvx_dir = Path(os.path.realpath(uvx)).parent
    if uv_dir != uvx_dir:
        raise SystemExit(f"uv and uvx live in different directories: {uv_dir} / {uvx_dir}")
    return uv_dir


def pyinstaller() -> None:
    if BUILD.exists():
        shutil.rmtree(BUILD)
    BUILD.mkdir(parents=True)
    if not DIST.exists():
        DIST.mkdir(parents=True)
    directory = tool_dir()
    sep = ";" if os.name == "nt" else ":"
    uv_exe = "uv.exe" if os.name == "nt" else "uv"
    uvx_exe = "uvx.exe" if os.name == "nt" else "uvx"
    run(
        [
            "uv", "run", "--with", "pyinstaller", "pyinstaller",
            "--noconfirm", "--clean", "--onedir",
            "--name", APP_NAME,
            "--collect-all", "playwright",
            "--hidden-import", "docx",
            "--collect-data", "docx",
            "--add-data", f"{directory / uv_exe}{sep}tools",
            "--add-data", f"{directory / uvx_exe}{sep}tools",
            str(ROOT / "teams_app.py"),
        ],
        cwd=ROOT,
    )


def build_macos() -> None:
    app = BUILD / "teams-mom.app"
    script = ROOT / "packaging" / "macos_launcher.applescript"
    run(["osacompile", "-o", str(app), str(script)])
    resources = app / "Contents" / "Resources" / APP_NAME
    shutil.copytree(DIST / APP_NAME, resources)
    arch = platform.machine()
    stage = BUILD / "dmg_stage"
    if not stage.exists():
        stage.mkdir(parents=True)
    shutil.copytree(app, stage / "teams-mom.app")
    shutil.copy(ROOT / "README.md", stage / "LEGGIMI.md")
    dmg = DIST / f"teams-mom-macos-{arch}.dmg"
    run(["hdiutil", "create", "-volname", "teams-mom", "-srcfolder", str(stage), "-ov", "-format", "UDZO", str(dmg)])
    print(f"\nDONE: {dmg}")


def build_windows() -> None:
    folder = DIST / APP_NAME
    preamble = (
        '@echo off\r\n'
        'if not exist "%USERPROFILE%\\teams-mom" mkdir "%USERPROFILE%\\teams-mom"\r\n'
        'cd /d "%~dp0"\r\n'
    )
    (folder / "Apri interfaccia.bat").write_text(preamble + 'teams_mom.exe\r\n', encoding="utf-8")
    (folder / "Avvia watch.bat").write_text(
        preamble + 'teams_mom.exe watch >> "%USERPROFILE%\\teams-mom\\app.log" 2>&1\r\n', encoding="utf-8"
    )
    archive = DIST / "teams-mom-windows-x64"
    shutil.make_archive(str(archive), "zip", folder)
    print(f"\nDONE: {archive}.zip")


def main() -> None:
    pyinstaller()
    if sys.platform == "darwin":
        build_macos()
    elif os.name == "nt":
        build_windows()
    else:
        print(f"Built onedir bundle at {DIST / APP_NAME}; no installer recipe for {sys.platform}.")


if __name__ == "__main__":
    main()
