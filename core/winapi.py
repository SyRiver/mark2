"""原生 Windows 进程采样（不依赖 psutil 的逐进程调用）。

为什么需要这个模块：
    实测本机 psutil 每次 ``Process.name() / memory_info() / cpu_times()`` 约
    1.8~2.8 ms，全量 309 个进程一轮接近 1.3 s，导致 1.5 s 的刷新间隔下采样线程
    长期满载。改用 Win32 原生接口后：
      - ``CreateToolhelp32Snapshot`` 一次拿到全部 pid/ppid/进程名 ≈ 8 ms
      - ``OpenProcess + GetProcessTimes + GetProcessMemoryInfo`` ≈ 13 us/进程
      - ``NtQueryInformationProcess(ProcessCommandLineInformation)`` ≈ 12 us/进程
    全量一轮约 12~15 ms，可以轻松支撑 500 ms 级采样。

所有句柄都用 ``wintypes.HANDLE`` 声明了 argtypes/restype，避免 64 位下句柄被
截断成 32 位（旧实现的隐患）。
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import dataclass

AVAILABLE = os.name == "nt"

TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
ProcessCommandLineInformation = 60


@dataclass(slots=True)
class ProcEntry:
    pid: int
    ppid: int
    name: str          # 小写 exe 文件名，如 "codex.exe"
    cmdline: str       # 小写命令行（读不到时为空串）


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


def _bind() -> tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.GetProcessTimes.restype = wintypes.BOOL

    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    return k32, psapi, ntdll


def _to100ns(ft: wintypes.FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


class WindowsProcessSampler:
    """线程不安全：请只在单个采样线程中使用。"""

    def __init__(self, cpu_count: int) -> None:
        self._cpu_count = max(1, cpu_count)
        self._k32, self._psapi, self._ntdll = _bind()
        self._cmdline_cache: dict[int, str] = {}
        self._name_cache: dict[int, str] = {}
        # pid -> (累计 CPU 100ns, 采样时刻 monotonic)
        self._cpu_baseline: dict[int, tuple[int, float]] = {}
        self._last_snapshot: dict[int, ProcEntry] = {}

    # ---------------- 快照 ----------------

    def _read_cmdline(self, pid: int) -> str:
        handle = self._k32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
        )
        if not handle:
            return ""
        try:
            size = wintypes.ULONG(4096)
            buf = ctypes.create_string_buffer(size.value)
            status = self._ntdll.NtQueryInformationProcess(
                handle, ProcessCommandLineInformation, buf, size.value, ctypes.byref(size)
            )
            if status < 0:
                size = wintypes.ULONG(65536)
                buf = ctypes.create_string_buffer(size.value)
                status = self._ntdll.NtQueryInformationProcess(
                    handle, ProcessCommandLineInformation, buf, size.value, ctypes.byref(size)
                )
                if status < 0:
                    return ""
            ustr = ctypes.cast(buf, ctypes.POINTER(_UNICODE_STRING)).contents
            if not ustr.Buffer or not ustr.Length:
                return ""
            raw = ctypes.string_at(ustr.Buffer, ustr.Length)
            return raw.decode("utf-16-le", errors="ignore").lower()
        except Exception:
            return ""
        finally:
            self._k32.CloseHandle(handle)

    def snapshot(self) -> dict[int, ProcEntry]:
        """枚举当前所有进程。命令行只对新出现的 pid 读取并长期缓存。"""
        handle = self._k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if handle == INVALID_HANDLE_VALUE:
            return dict(self._last_snapshot)

        table: dict[int, ProcEntry] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self._k32.Process32FirstW(handle, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                if pid:
                    name = self._name_cache.get(pid)
                    if name is None:
                        name = (entry.szExeFile or "").lower()
                        self._name_cache[pid] = name
                    cmdline = self._cmdline_cache.get(pid)
                    if cmdline is None:
                        cmdline = self._read_cmdline(pid)
                        self._cmdline_cache[pid] = cmdline
                    table[pid] = ProcEntry(
                        pid=pid,
                        ppid=int(entry.th32ParentProcessID),
                        name=name,
                        cmdline=cmdline,
                    )
                ok = self._k32.Process32NextW(handle, ctypes.byref(entry))
        finally:
            self._k32.CloseHandle(handle)

        if table:
            self._prune(table)
            self._last_snapshot = table
            return table
        return dict(self._last_snapshot)

    def _prune(self, alive: dict[int, ProcEntry]) -> None:
        """清掉已退出进程的缓存，避免 pid 复用后拿到旧命令行。"""
        dead = [pid for pid in self._name_cache if pid not in alive]
        for pid in dead:
            self._name_cache.pop(pid, None)
            self._cmdline_cache.pop(pid, None)
            self._cpu_baseline.pop(pid, None)

    # ---------------- 单进程 CPU / 内存 ----------------

    def sample(self, pids: list[int]) -> dict[int, tuple[float, float]]:
        """返回 {pid: (整机 CPU 百分比, 常驻内存 MB)}。

        CPU 口径与任务管理器一致：该进程占用整机 CPU 的百分比。
        """
        now = time.monotonic()
        out: dict[int, tuple[float, float]] = {}
        for pid in pids:
            entry = self._sample_one(pid, now)
            if entry is not None:
                out[pid] = entry
        return out

    def _sample_one(self, pid: int, now: float) -> tuple[float, float] | None:
        handle = self._k32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
        )
        if not handle:
            return None
        try:
            create, exit_, kernel, user = (
                wintypes.FILETIME(),
                wintypes.FILETIME(),
                wintypes.FILETIME(),
                wintypes.FILETIME(),
            )
            if not self._k32.GetProcessTimes(
                handle,
                ctypes.byref(create),
                ctypes.byref(exit_),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return None
            total = _to100ns(kernel) + _to100ns(user)

            mem = _PROCESS_MEMORY_COUNTERS()
            mem.cb = ctypes.sizeof(mem)
            rss_mb = 0.0
            if self._psapi.GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb):
                rss_mb = mem.WorkingSetSize / (1024.0 * 1024.0)

            previous = self._cpu_baseline.get(pid)
            self._cpu_baseline[pid] = (total, now)
            if previous is None:
                cpu_percent = 0.0
            else:
                prev_total, prev_time = previous
                wall_100ns = (now - prev_time) * 10_000_000.0
                if wall_100ns <= 0:
                    cpu_percent = 0.0
                else:
                    cpu_percent = (total - prev_total) / wall_100ns / self._cpu_count * 100.0
            return max(0.0, min(cpu_percent, 100.0 * self._cpu_count)), rss_mb
        except Exception:
            return None
        finally:
            self._k32.CloseHandle(handle)


# ------------------------- psutil 回退实现 -------------------------


class PsutilProcessSampler:
    """非 Windows 或原生接口不可用时的回退实现（较慢）。"""

    def __init__(self, cpu_count: int) -> None:
        import psutil

        self._psutil = psutil
        self._cpu_count = max(1, cpu_count)
        self._cmdline_cache: dict[int, str] = {}
        self._last_snapshot: dict[int, ProcEntry] = {}
        # 必须复用 Process 对象：cpu_percent 的基线挂在对象上，每次 new 一个永远是 0
        self._procs: dict[int, Any] = {}

    def snapshot(self) -> dict[int, ProcEntry]:
        psutil = self._psutil
        table: dict[int, ProcEntry] = {}
        for proc in psutil.process_iter(["pid", "ppid", "name"]):
            try:
                info = proc.info
                pid = int(info["pid"])
                cmdline = self._cmdline_cache.get(pid)
                if cmdline is None:
                    try:
                        cmdline = " ".join(proc.cmdline() or []).lower()
                    except Exception:
                        cmdline = ""
                    self._cmdline_cache[pid] = cmdline
                table[pid] = ProcEntry(
                    pid=pid,
                    ppid=int(info.get("ppid") or 0),
                    name=(info.get("name") or "").lower(),
                    cmdline=cmdline,
                )
            except Exception:
                continue
        alive = set(table)
        for pid in [p for p in self._cmdline_cache if p not in alive]:
            self._cmdline_cache.pop(pid, None)
        if table:
            self._last_snapshot = table
        return table or dict(self._last_snapshot)

    def sample(self, pids: list[int]) -> dict[int, tuple[float, float]]:
        psutil = self._psutil
        out: dict[int, tuple[float, float]] = {}
        for pid in pids:
            proc = self._procs.get(pid)
            try:
                if proc is None:
                    proc = psutil.Process(pid)
                    self._procs[pid] = proc
                    proc.cpu_percent(interval=None)
                    cpu = 0.0
                else:
                    cpu = proc.cpu_percent(interval=None)
                rss = proc.memory_info().rss / (1024.0 * 1024.0)
                out[pid] = (max(0.0, cpu / self._cpu_count), rss)
            except Exception:
                self._procs.pop(pid, None)
                continue
        return out


def create_sampler(cpu_count: int):
    if AVAILABLE:
        try:
            return WindowsProcessSampler(cpu_count)
        except Exception:
            pass
    return PsutilProcessSampler(cpu_count)
