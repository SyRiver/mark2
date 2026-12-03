"""Start the local HWiNFO temperature source with the desktop companion."""

from __future__ import annotations

import ctypes
import logging
import os
import time
from pathlib import Path

import psutil

from core.temperature import HwinfoReader

log = logging.getLogger("agentpulse.desktop.hwinfo")


def _candidate_paths(hint: str = "") -> list[Path]:
    candidates: list[Path] = []
    if hint:
        candidates.append(Path(os.path.expandvars(os.path.expanduser(hint))))
    candidates.extend(
        [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "HWiNFO64" / "HWiNFO64.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "HWiNFO64" / "HWiNFO64.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "HWiNFO" / "HWiNFO64.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "HWiNFO" / "HWiNFO64.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "HWiNFO64" / "HWiNFO64.exe",
            Path(os.environ.get("USERPROFILE", "")) / "HWiNFO64" / "HWiNFO64.exe",
        ]
    )
    return candidates


def find_hwinfo(hint: str = "") -> Path | None:
    seen: set[str] = set()
    for candidate in _candidate_paths(hint):
        key = os.path.normcase(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate
    return None


def is_running(exe: Path | None = None) -> bool:
    target = os.path.normcase(str(exe)) if exe is not None else ""
    for process in psutil.process_iter(["pid", "name", "exe"]):
        try:
            info = process.info
            name = os.path.normcase(str(info.get("name") or "")).lower()
            if name in ("hwinfo64.exe", "hwinfo32.exe"):
                return True
            if target and info.get("exe") and os.path.normcase(str(info["exe"])) == target:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def launch_hwinfo(exe: Path) -> None:
    """Launch HWiNFO elevated; UAC is shown by Windows, the monitor never elevates itself."""
    shell = ctypes.windll.shell32.ShellExecuteW
    shell.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_int,
    ]
    shell.restype = ctypes.c_void_p
    result = shell(None, "runas", str(exe), None, str(exe.parent), 1)
    if not result or int(result) <= 32:
        raise OSError(f"无法启动 HWiNFO（ShellExecute={result}）")


def _read_temperature() -> float | None:
    try:
        reader = HwinfoReader()
        result = reader.read()
    except Exception:
        return None
    if result is None:
        return None
    return float(result[0])


def ensure_hwinfo(settings: dict, logger: logging.Logger | None = None) -> str:
    """Ensure HWiNFO is running and report whether its shared memory is readable."""
    logger = logger or log
    temp_cfg = settings.get("temperature", {}) if isinstance(settings, dict) else {}
    if not bool(temp_cfg.get("auto_start_hwinfo", True)):
        return "HWiNFO 自动启动已关闭"

    hint = str(temp_cfg.get("hwinfo_path", "") or "")
    exe = find_hwinfo(hint)
    if exe is None:
        return "未找到 HWiNFO64.exe，请在设置中填写 HWiNFO 路径"

    if not is_running(exe):
        logger.info("HWiNFO 未运行，正在以管理员权限启动：%s", exe)
        try:
            launch_hwinfo(exe)
        except Exception as exc:
            logger.warning("启动 HWiNFO 失败：%s", exc)
            return f"启动 HWiNFO 失败：{exc}"
        for _ in range(15):
            time.sleep(1.0)
            if is_running(exe):
                break
        else:
            return "HWiNFO 启动超时"

    # Wait for shared memory; HWiNFO needs a moment after elevation.
    for _ in range(15):
        value = _read_temperature()
        if value is not None:
            logger.info("HWiNFO 共享内存已可用：%.1f°C", value)
            return f"HWiNFO 已启动，共享内存可用（{value:.1f}°C）"
        time.sleep(1.0)

    logger.warning("HWiNFO 已运行，但共享内存不可读；请确认 Shared Memory Support")
    return "HWiNFO 已运行，但共享内存不可读；请在 HWiNFO 中启用 Shared Memory Support"
