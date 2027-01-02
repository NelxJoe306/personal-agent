# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec for bundling the headless personal-agent backend."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

REPO_ROOT = Path(SPECPATH).resolve().parent
ENTRY_SCRIPT = str(REPO_ROOT / "packaging" / "backend_entry.py")

hiddenimports = [
    "personal_agent",
    "personal_agent.cli",
    "personal_agent.herdr",
    "personal_agent.voice",
    "personal_agent.server",
    "personal_agent.server.app",
    "personal_agent.server.routes_bots",
    "personal_agent.server.routes_feeds",
    "personal_agent.server.routes_herdr",
    "personal_agent.server.routes_mcp",
    "personal_agent.server.routes_tasks",
    "personal_agent.server.routes_voice",
    "personal_agent.server.routes_workspace",
    "tzdata",
]

datas = []

for pkg in (
    "uvicorn",
    "starlette",
    "pi_python",
    "personal_agent",
    "mcp",
    "pydantic",
):
    try:
        mods = collect_submodules(pkg)
        if pkg == "personal_agent":
            mods = [m for m in mods if m != "personal_agent.tui" and not m.startswith("personal_agent.tui.")]
        hiddenimports.extend(mods)
    except Exception:
        pass

for data_pkg in (
    "tzdata",
    "certifi",
    "pypdfium2",
    "pypdfium2_raw",
    "docx",
    "pptx",
    "openpyxl",
):
    try:
        datas.extend(collect_data_files(data_pkg))
    except Exception:
        pass

# Exclude heavy/unused GUI and terminal frameworks for desktop backend bundle.
excludes = [
    "textual",
    "personal_agent.tui",
    "pytest",
    "_pytest",
    "tkinter",
    "_tkinter",
    "matplotlib",
    "scipy",
    "numpy",
]

block_cipher = None

a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[str(REPO_ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="personal-agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # Required so Electron reads stdout JSON handshake; windowsHide=true hides console.
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="personal-agent",
)
