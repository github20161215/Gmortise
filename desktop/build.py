"""打包桌面端为单文件 exe（PyCharm 运行配置 / 命令行两用）。

产物：desktop/dist/智能体桌面端.exe
命令行用法：py -3 desktop/build.py
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 项目根
cmd = [
    sys.executable, "-m", "PyInstaller",
    "--clean", "--noconfirm",
    "--distpath", os.path.join(ROOT, "desktop", "dist"),
    "--workpath", os.path.join(ROOT, "desktop", "build"),
    os.path.join(ROOT, "desktop", "build.spec"),
]
print("> " + " ".join(cmd))
sys.exit(subprocess.call(cmd, cwd=ROOT))
