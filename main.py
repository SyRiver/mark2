"""Agent Pulse desktop companion entry point."""

from __future__ import annotations

import ctypes
import logging
import logging.handlers
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMessageBox

from core.config import APP_DIR
from ui.floating_window import FloatingWindow

LOG_PATH = APP_DIR / "agentpulse-desktop.log"
MUTEX_NAME = "Global\\AgentPulseDesktop-SingleInstance-4D7E2B"


def setup_logging() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # httpx logs full request URLs at INFO; the platform billing URL carries a
    # tracking id, so keep the desktop log free of request URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def install_excepthooks() -> None:
    logger = logging.getLogger("agentpulse.desktop")

    def handle(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.error("未捕获异常", exc_info=(exc_type, exc_value, exc_tb))

    sys.excepthook = handle

    def thread_handle(args) -> None:
        logger.error(
            "线程未捕获异常 (%s)",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    try:
        import threading

        threading.excepthook = thread_handle
    except Exception:
        pass


def acquire_single_instance() -> bool:
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.GetLastError.restype = ctypes.c_ulong
        handle = kernel32.CreateMutexW(None, 0, MUTEX_NAME)
        if not handle:
            return True
        already = kernel32.GetLastError() == 183
        globals()["_MUTEX_HANDLE"] = handle
        return not already
    except Exception:
        return True


def main() -> int:
    setup_logging()
    install_excepthooks()
    logging.getLogger("agentpulse.desktop").info(
        "Agent Pulse Desktop 启动，日志：%s", LOG_PATH
    )

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Agent Pulse Desktop")
    app.setApplicationDisplayName("Agent Pulse")

    if not acquire_single_instance():
        QMessageBox.information(
            None, "Agent Pulse", "Agent Pulse Desktop 已经在运行了（检查一下系统托盘）。"
        )
        return 0

    window = FloatingWindow()
    window.show()
    window.raise_()
    app.aboutToQuit.connect(window.quit_app)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
