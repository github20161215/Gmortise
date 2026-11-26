# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：把桌面端 + 后端打成一个自包含 exe。

用法：py -3 -m PyInstaller --clean --noconfirm --distpath desktop/dist --workpath desktop/build desktop/build.spec
产物：desktop/dist/智能体桌面端.exe
"""
import os

HERE = SPECPATH                          # spec 所在目录 = desktop/
ROOT = os.path.dirname(HERE)             # 项目根
AGENT = os.path.join(ROOT, "agent")

# 内嵌资源：界面 + 配置（.env 含密钥，exe 请勿外发）
datas = [
    (os.path.join(HERE, "index.html"), "."),
]
env_file = os.path.join(ROOT, ".env")
if os.path.isfile(env_file):
    datas.append((env_file, "."))

# 后端模块走静态分析即可发现（main 里 import 了其余）；显式声明防漏。
hiddenimports = [
    "main", "capabilities", "graph_core", "envelope",
    "uvicorn", "uvicorn.logging", "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto", "uvicorn.protocols.websockets.auto",
    "fastapi", "pydantic",
    "webview", "webview.platforms.winforms",
    "clr", "pythonnet",
]

a = Analysis(
    [os.path.join(HERE, "desktop_app.py")],
    pathex=[HERE, AGENT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="智能体桌面端",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,                       # 无控制台窗口；报错排查时临时改回 True
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
