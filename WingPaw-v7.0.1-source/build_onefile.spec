# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 单文件发布配置（--onefile --noconsole），用于 GitHub Release 附件。

与 build.spec 的唯一区别：不产出 _internal 目录，所有二进制与前端资源打进单个 WingPaw.exe，
运行时由引导器解压到系统临时目录（sys._MEIPASS），main.py 的 RESOURCE_DIR 已按该路径解析。

用法（项目根目录，已装 pyinstaller 的环境）：
    pyinstaller build_onefile.spec --noconfirm
产物：dist/WingPaw.exe（单文件，可直接改名附带版本号发布）
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

# 纯净单文件版：pyinstaller build_onefile.spec -- --clean-profile
import sys
CLEAN_PROFILE = '--clean-profile' in sys.argv
ROOT = Path(SPECPATH).resolve()
ICON = ROOT / "assets" / "app.ico"

# v7.0：uvicorn 的 WS 协议类是运行时动态 import（ws="auto" → websockets_sansio_impl），
# 默认钩子不覆盖；两个包都整族收集，避免冻结包里 WS 升级 ImportError。
WS_HIDDEN = collect_submodules("websockets") + collect_submodules("uvicorn.protocols.websockets")

a = Analysis(
    ["desktop.py"],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(path), str(path.parent.relative_to(ROOT)))
        for path in (ROOT / 'fronted').rglob('*')
        if path.is_file() and path.suffix.lower() in {'.html', '.css', '.js', '.png', '.svg', '.webp', '.woff2'}
        and not any(part.startswith('_backup_') or part in {'demo', 'previews'}
                    for part in path.relative_to(ROOT).parts)
    ] + ([("assets/app.ico", "assets")] if ICON.exists() else []),
    hiddenimports=WS_HIDDEN,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(ROOT / 'clean_profile.py')] if CLEAN_PROFILE else [],
    excludes=["tkinter", "unittest", "pydoc", "doctest", "test", "xmlrpc"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="WingPaw-Clean" if CLEAN_PROFILE else "WingPaw",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,                      # --noconsole：无黑框；uvicorn 必须配 log_config=None（见 desktop.py）
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if ICON.exists() else None,
)
