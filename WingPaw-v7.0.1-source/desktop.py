# -*- coding: utf-8 -*-
"""狗头军师 · 桌面入口（v7.0）

启动顺序：
  单实例互斥（Windows Named Mutex）→ 探测空闲端口（优先 8765）→ 后台守护线程跑 FastAPI/Uvicorn
  → 轮询 /api/health 就绪（绕过系统代理）→ 打开 PyWebView 窗口（系统自带 Edge WebView2）
  → 关窗后让在途请求收尾再退出

开发：python desktop.py        打包：pyinstaller build.spec
"""
from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import uvicorn  # noqa: E402

ERROR_ALREADY_EXISTS = 183
PREFERRED_PORT = 8765
READY_TIMEOUT = 10.0
WINDOW_TITLE = "WingPaw"
WINDOW_SIZE = (1060, 780)
WINDOW_MIN_SIZE = (420, 600)


def _alert(text: str, title: str = "WingPaw") -> None:
    """原生提示框：没有控制台也能把"已在运行 / 启动失败"告诉用户。"""
    if os.name == "nt":
        MB_ICONINFORMATION, MB_SETFOREGROUND = 0x40, 0x10000
        ctypes.windll.user32.MessageBoxW(0, text, title, MB_ICONINFORMATION | MB_SETFOREGROUND)
    else:
        print(text)


def _already_running(data_dir: Path) -> bool:
    """Windows 同一会话内每个规范化数据目录只允许一个实例。"""
    if os.name != "nt":
        return False
    key = os.path.normcase(str(data_dir.resolve())).encode('utf-8')
    name = 'GoujunAdvisor_v7_' + hashlib.sha1(key, usedforsecurity=False).hexdigest()[:8]
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return True
    # 首个实例持有句柄直至进程退出，由 Windows 自动回收。
    return False


def bind_local(preferred: int) -> socket.socket:
    # 持续持有端口直到服务接管，避免两个桌面同时启动时抢占同一端口。
    sock = socket.socket()
    try:
        try:
            sock.bind(("127.0.0.1", preferred))
        except OSError:
            sock.bind(("127.0.0.1", 0))
        return sock
    except Exception:
        sock.close()
        raise


def wait_ready(port: int, timeout: float = READY_TIMEOUT) -> bool:
    """轮询本地健康检查。必须绕过系统代理：开着 Clash 等代理时，回环地址的探测也会被丢给代理，
    导致"后端已起但客户端判定未就绪"而误报启动失败。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1) as resp:
                resp.read()
                return True
        except Exception:  # noqa: BLE001  (连接被拒 / 超时都只是"还没起好")
            time.sleep(0.2)
    return False


def main() -> int:
    import main as backend  # 导入即完成路径、日志、配置初始化

    logger = logging.getLogger("goujun.desktop")
    if _already_running(backend.DATA_DIR):
        _alert("WingPaw 已经在运行了。")
        return 0

    listener = bind_local(PREFERRED_PORT)
    port = listener.getsockname()[1]
    # --noconsole 下 sys.stdout 为 None，uvicorn 默认日志格式化器会调 isatty() 直接崩；log_config=None 由标准库文件日志接管
    config = uvicorn.Config(
        backend.app, host="127.0.0.1", port=port,
        loop="asyncio", http="h11", timeout_graceful_shutdown=3, log_config=None, access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="uvicorn", daemon=True)
    thread.start()
    try:
        if not wait_ready(port):
            logger.error("本地核心服务 %.0f 秒内未就绪", READY_TIMEOUT)
            _alert(f"本地核心服务启动失败，请查看日志：\n{backend.LOG_DIR / 'app.log'}")
            return 1
        logger.info("本地核心服务就绪：http://127.0.0.1:%s/  数据目录：%s", port, backend.DATA_DIR)

        import webview

        webview.create_window(
            WINDOW_TITLE, f"http://127.0.0.1:{port}/",
            width=WINDOW_SIZE[0], height=WINDOW_SIZE[1], min_size=WINDOW_MIN_SIZE,
        )
        webview.start()  # 阻塞直到窗口关闭

    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        if thread.is_alive():
            raise RuntimeError("本地服务退出超时")
    logger.info("窗口已关闭，退出")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        logging.getLogger("goujun.desktop").exception("启动失败")
        _alert("启动失败。详细信息已写入数据目录下的 logs/app.log。")
        sys.exit(1)
