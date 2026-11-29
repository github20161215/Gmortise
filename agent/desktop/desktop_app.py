#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""桌面端启动器：拉起后端服务 + 开一个原生窗口加载本地界面。

两种运行模式：
  源码  py -3 desktop/desktop_app.py        → 子进程拉起 agent/main.py
  打包  双击 exe（PyInstaller frozen）      → 同进程内起线程跑后端，单文件自包含

依赖：pywebview（Windows 走 WebView2 运行时）
原则：桌面端业务文件都收在 desktop/ 下；后端业务仍复用 agent/，不复制代码。
"""
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "agent", "main.py")
PAGE = os.path.join(HERE, "index.html")
HEALTH = "http://127.0.0.1:8300/api/health"

FROZEN = getattr(sys, "frozen", False)
BUNDLE = getattr(sys, "_MEIPASS", HERE)   # 打包后资源解压目录；源码下就是 desktop/


def resource(name: str) -> str:
    """取资源绝对路径：打包后从 _MEIPASS，源码下从 desktop/。"""
    path = os.path.join(BUNDLE, name)
    if os.path.isfile(path):
        return path
    return os.path.join(HERE, name)        # 兜底：源码运行


def backend_ready() -> bool:
    """后端是否已就绪。"""
    try:
        with urllib.request.urlopen(HEALTH, timeout=1) as resp:
            return resp.status == 200
    except Exception:
        return False


def inject_env():
    """打包后从内嵌 .env 注入环境变量（capabilities 另有一层读取，这里双保险）。"""
    env_file = resource(".env")
    if not os.path.isfile(env_file):
        return
    try:
        with open(env_file, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and not os.environ.get(k):
                    os.environ[k] = v
    except OSError:
        pass


def wait_ready(timeout=20):
    for _ in range(int(timeout * 2)):
        if backend_ready():
            return True
        time.sleep(0.5)
    return False


def ensure_backend():
    """源码模式：子进程拉起后端；返回子进程对象（原本就在跑则返回 None）。"""
    global _BACKEND_PROC
    if backend_ready():
        print("[desktop] 后端已在运行")
        return None
    print("[desktop] 启动后端 ...")
    proc = subprocess.Popen([sys.executable, BACKEND], cwd=ROOT)
    if not wait_ready():
        raise RuntimeError("后端 20 秒内未就绪，请检查 agent/main.py")
    print("[desktop] 后端就绪")
    _BACKEND_PROC = proc
    return proc


def restart_backend():
    """切换模型后重启源码模式的子进程（exe 模式同进程读环境变量，无需重启）。"""
    global _BACKEND_PROC
    if FROZEN:
        return                                  # 内嵌后端每次调用都读环境变量，热切换
    if _BACKEND_PROC is not None and _BACKEND_PROC.poll() is None:
        _BACKEND_PROC.terminate()
        try:
            _BACKEND_PROC.wait(timeout=5)
        except Exception:
            pass
    _BACKEND_PROC = ensure_backend()


def ensure_backend_embedded():
    """打包模式：同进程内起线程跑 uvicorn（不起子进程，因 sys.executable 会是 exe 自己）。"""
    if backend_ready():
        print("[desktop] 后端已在运行")
        return
    print("[desktop] 内嵌启动后端 ...")
    inject_env()
    agent_dir = os.path.join(BUNDLE, "agent")
    if os.path.isdir(agent_dir) and agent_dir not in sys.path:
        sys.path.insert(0, agent_dir)
    if BUNDLE not in sys.path:
        sys.path.insert(0, BUNDLE)

    from main import create_app          # 复用 agent/main.py，不复制业务代码
    import uvicorn

    def serve():
        uvicorn.run(create_app(), host="127.0.0.1", port=8300,
                    log_level="warning")

    import threading
    threading.Thread(target=serve, daemon=True).start()
    if not wait_ready():
        raise RuntimeError("内嵌后端 20 秒内未就绪")
    print("[desktop] 内嵌后端就绪")


def data_dir() -> str:
    """本机数据目录：exe 在 desktop/dist 下 → desktop/data；源码运行 → desktop/data。"""
    if FROZEN:
        return os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "..", "data"))
    return os.path.join(HERE, "data")


def root_dir(*parts: str) -> str:
    """项目根目录下的子路径：exe 模式为 exe 上两级（desktop/dist → 项目根），源码为 HERE 上级。"""
    if FROZEN:
        base = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "..", ".."))
    else:
        base = ROOT
    return os.path.join(base, *parts)


class StateStore:
    """界面状态落盘（token / 会话列表 / 消息），供 JS 通过 pywebview 桥读写。

    存 desktop/data/desktop_state.json：纯文本、可备份、可人工查看；exe 移动时随目录走。
    """

    def __init__(self, path: str):
        self.path = path

    def load_state(self) -> str:
        """返回 JSON 文本；文件不存在或损坏时返回空串（前端回退 localStorage）。"""
        try:
            with open(self.path, encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return ""

    def save_state(self, text: str) -> bool:
        """原子写：先写临时文件再替换，避免写一半崩溃导致状态损坏。"""
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    # ---- 模型套件切换（JS 桥） ------------------------------------------
    # .env 里每套模型 = LLM_<名字>_BASE_URL/_API_KEY/_CHAT_MODEL，
    # LLM_PROFILE 指定当前用哪套；capabilities 每次调用都读环境变量，
    # 因此切换 = 改 LLM_PROFILE（exe 热生效；源码模式需重启子进程后端）。

    def list_profiles(self) -> str:
        """返回已配好 API_KEY 的套件名，逗号分隔（供下拉框填充）。"""
        names = sorted({k[len("LLM_"):-len("_API_KEY")].lower()
                        for k, v in os.environ.items()
                        if k.startswith("LLM_") and k.endswith("_API_KEY") and v.strip()})
        return ",".join(names)

    def get_profile(self) -> str:
        """当前选中的套件名。"""
        return os.environ.get("LLM_PROFILE", "")

    def set_profile(self, name) -> str:
        """切换模型套件；返回生效后的套件名。"""
        name = str(name or "").strip()
        if name:
            os.environ["LLM_PROFILE"] = name
            restart_backend()                    # 源码模式重启子进程；exe 同进程热生效
        return os.environ.get("LLM_PROFILE", "")


def setup_logging():
    """无控制台模式（console=False）下，把输出落到 exe 旁的 desktop.log，报错有处可查。

    返回文件句柄（须保持引用，否则被回收导致日志中断）；源码模式返回 None。
    """
    if not FROZEN:
        return None
    log_path = os.path.join(os.path.dirname(sys.executable), "desktop.log")
    fh = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = fh
    sys.stderr = fh
    print("===== 启动 %s =====" % time.strftime("%Y-%m-%d %H:%M:%S"))
    return fh


_MUTEX_HANDLE = None      # 进程内保持引用，释放则互斥体失效
_BACKEND_PROC = None      # 源码模式的后端子进程（切模型时要重启它）


def ensure_single_instance() -> bool:
    """防多开：Windows 命名互斥体已存在说明有实例在跑，弹提示后返回 False。

    多开会导致第二个实例抢不到 8300 端口、后端起不来，故直接拦在启动前。
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        ERROR_ALREADY_EXISTS = 183
        _MUTEX_HANDLE = ctypes.windll.kernel32.CreateMutexW(
            None, False, "Local\\AgentAncientDesktop")
        if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            ctypes.windll.user32.MessageBoxW(
                None, "智能体桌面端已经在运行了，请勿重复打开。", "提示", 0x40)
            return False
    except Exception:
        pass                                  # 取不到互斥体时不阻断启动
    return True


def launch():
    try:
        import webview
    except ImportError:
        print("[desktop] 缺依赖，先执行：py -3 -m pip install pywebview")
        print("[desktop] 装好后重新运行本脚本即可。")
        return

    if not ensure_single_instance():
        print("[desktop] 已有实例在运行，退出")
        return

    # 本机数据目录约定：附件 desktop/uploads，对话记忆 desktop/data/agent_memory.sqlite，
    # 节点调试日志项目根 logs/（与源码模式共用一份，便于统一查看）
    os.environ.setdefault("UPLOAD_DIR",
                          os.path.join(os.path.dirname(data_dir()), "uploads"))
    os.environ.setdefault("MEMORY_DB",
                          os.path.join(data_dir(), "agent_memory.sqlite"))
    os.environ.setdefault("LOG_DIR", root_dir("logs"))

    # 应用上次在界面里选择的模型套件（存于 desktop_state.json；须在后端启动前生效）
    try:
        state_path = os.path.join(data_dir(), "desktop_state.json")
        with open(state_path, encoding="utf-8") as fh:
            saved = json.loads(fh.read() or "{}")
        saved_profile = str(saved.get("profile") or "").strip()
        if saved_profile:
            os.environ["LLM_PROFILE"] = saved_profile
    except Exception:
        pass                                      # 没存过/文件损坏不影响启动

    page = resource("index.html")
    if not os.path.isfile(page):
        raise FileNotFoundError(page)

    if FROZEN:
        ensure_backend_embedded()
        proc = None                       # 同进程线程，无需 terminate
    else:
        proc = ensure_backend()

    store = StateStore(os.path.join(data_dir(), "desktop_state.json"))
    try:
        webview.create_window("智能体桌面端", page, width=1200, height=800, js_api=store)
        # private_mode=False：WebView2 profile 持久化（localStorage 兜底层也能活）；
        # storage_path 指到 data/webview，避免写系统默认目录。
        webview.start(private_mode=False, storage_path=os.path.join(data_dir(), "webview"))
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            print("[desktop] 已停止本脚本拉起的后端")


if __name__ == "__main__":
    _log = setup_logging()
    try:
        launch()
    except Exception:
        traceback.print_exc()             # console=False 时落进 exe 旁 desktop.log
        raise
    finally:
        if _log:
            _log.flush()
