# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（--onedir --noconsole）。

用法（项目根目录，已装 pyinstaller 的环境）：
    pyinstaller build.spec --noconfirm
产物：dist/WingPaw/WingPaw.exe（整个文件夹一起分发）

hiddenimports 留空是有意为之：pywebview 与 pythonnet 自带 pyinstaller40 入口钩子，
会自动收集 WebView2 / .NET 程序集（Phase 0 实测一次打包成功，无需手写）。
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve()
ICON = ROOT / "assets" / "app.ico"

# v7.0：uvicorn 的 WS 协议类是运行时动态 import（ws="auto" → websockets_sansio_impl），
# 默认钩子不覆盖；两个包都整族收集，避免冻结包里 WS 升级 ImportError（r3 §6 锁死策略）。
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
    runtime_hooks=[],
    # 用不到的大件剔掉，减小体积；tkinter 尤其要排（否则可能被某些钩子误收）
    excludes=["tkinter", "unittest", "pydoc", "doctest", "test", "xmlrpc"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="WingPaw",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,                      # --noconsole：无黑框；uvicorn 必须配 log_config=None（见 desktop.py）
    icon=str(ICON) if ICON.exists() else None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="WingPaw",
)
