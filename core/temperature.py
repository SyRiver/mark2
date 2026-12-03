"""CPU 温度读取：真实传感器优先，绝不伪造数值。

背景：
    原实现只读 PDH 的 ``\\Thermal Zone Information(\\_TZ.TZ01)\\High Precision
    Temperature``。实测该计数器在本机（AMD Ryzen 7 8745H）恒为 2932（即 20.05℃），
    空载、满载完全不变，属于 ACPI 温区的固定占位值，不是 CPU 封装温度。把它显示
    成"实时温度"等于编数据。

策略（按优先级自动探测）：
    1. HWiNFO 共享内存（``Global\\HWiNFO_SENS_SM2``）—— 无需管理员，1 ms 级读取，
       是用户态拿到 Ryzen Tctl/Tdie 的可靠途径；HWiNFO 需要管理员加载驱动，并在
       ``HWiNFO64.INI`` 的 ``[Settings]`` 里设置 ``SensorsSM=1``。
    2. LibreHardwareMonitor 的 WMI 命名空间（仅在装了 pywin32/comtypes 时可用）。
    3. ACPI 温区（PDH）—— 带"活性校验"：连续采样若长期纹丝不动，判定为占位值并
       置为不可用，而不是拿它充当真实温度。
    4. 都不可用时返回 None，界面显示 ``--``。
"""

from __future__ import annotations

import ctypes
import os
import struct
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass

# ---------------------------------------------------------------- HWiNFO SM


_HWINFO_SM2 = "Global\\HWiNFO_SENS_SM2"
_HWINFO_SM1 = "Global\\HWiNFO_SENS_SM"
_SIGNATURE = 0x53695748  # 'HWiS'

READING_TEMP = 1

# HWiNFO 8.60 实测布局（与网上流传的 SDK 结构体 264/320 不同，元素步长由共享内存
# 头部声明，必须先读头再按声明步长解析，否则会错位）：
#   header : 0 sig / 4 version / 8 revision / 12 poll_time(int64)
#            20 sensor_off / 24 sensor_size / 28 sensor_count
#            32 reading_off / 36 reading_size / 40 reading_count
#   sensor : +0 id, +4 inst, +8 name[128], +136 name_user[128]
#   reading: +0 type, +4 sensor_index, +8 reading_id,
#            +12 label[128], +140 label_user[128], +268 unit[16],
#            +284 value(double), +292 min, +300 max, +308 avg
_HEADER = struct.Struct("<IIIqIIIIII")  # sig, ver, rev, poll, s_off, s_size, s_n, r_off, r_size, r_n
_SENSOR_NAME_OFF = 8
_SENSOR_USER_OFF = 136
_READING_LABEL_OFF = 12
_READING_LABEL_USER_OFF = 140
_READING_VALUE_OFF = 284
_MIN_SENSOR_SIZE = 264
_MIN_READING_SIZE = 316


class _MemoryBasicInformation(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("PartitionId", wintypes.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


def _decode(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()


class HwinfoReader:
    """读取 HWiNFO 共享内存里的 CPU 温度。"""

    # 标签优先级：越靠前越像"封装/核心"温度
    PREFERRED = (
        "cpu (tctl/tdie)",
        "cpu package",
        "cpu (tctl)",
        "core (tctl/tdie)",
        "cpu die (average)",
        "ccd1 (tdie)",
        "cpu core",
        "core max",
        "cpu",
    )

    def __init__(self) -> None:
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32.OpenFileMappingW.restype = wintypes.HANDLE
        self._k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        self._k32.MapViewOfFile.restype = ctypes.c_void_p
        self._k32.MapViewOfFile.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_size_t,
        ]
        self._k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        self._k32.VirtualQuery.restype = ctypes.c_size_t
        self._k32.VirtualQuery.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_MemoryBasicInformation),
            ctypes.c_size_t,
        ]

    def _open(self) -> tuple[int, int] | None:
        """返回 (view 基址, 可用字节数)。"""
        for name in (_HWINFO_SM2, _HWINFO_SM1):
            handle = self._k32.OpenFileMappingW(0x0004, False, name)  # FILE_MAP_READ
            if not handle:
                continue
            try:
                view = self._k32.MapViewOfFile(handle, 0x0004, 0, 0, 0)
            finally:
                self._k32.CloseHandle(handle)
            if not view:
                continue
            base = int(view)
            size = 0
            try:
                info = _MemoryBasicInformation()
                if self._k32.VirtualQuery(
                    ctypes.c_void_p(base), ctypes.byref(info), ctypes.sizeof(info)
                ):
                    size = int(info.RegionSize)
            except Exception:
                size = 0
            if size <= 0:
                size = 8 * 1024 * 1024  # 保守上限，_parse 里还有边界检查
            return base, size
        return None

    def _parse(self, base: int, size: int) -> list[tuple[str, str, float]]:
        if size < _HEADER.size:
            return []
        head = ctypes.string_at(base, _HEADER.size)
        (
            signature,
            _version,
            _revision,
            _poll,
            sensor_off,
            sensor_size,
            sensor_count,
            reading_off,
            reading_size,
            reading_count,
        ) = _HEADER.unpack_from(head, 0)
        # 共享内存可能仍能打开，但发布方已停止刷新。不要把旧值当实时温度。
        if signature != _SIGNATURE or not -5 <= time.time() - _poll <= 15:
            return []
        if sensor_count <= 0 or reading_count <= 0:
            return []
        if sensor_size < _MIN_SENSOR_SIZE or reading_size < _MIN_READING_SIZE:
            return []
        end = reading_off + reading_count * reading_size
        if end <= 0 or end > size or end > 32 * 1024 * 1024:
            return []

        buf = ctypes.string_at(base, end)

        names: list[str] = []
        for index in range(sensor_count):
            off = sensor_off + index * sensor_size
            if off + _SENSOR_USER_OFF + 128 > len(buf):
                break
            user = _decode(buf[off + _SENSOR_USER_OFF : off + _SENSOR_USER_OFF + 128])
            orig = _decode(buf[off + _SENSOR_NAME_OFF : off + _SENSOR_NAME_OFF + 128])
            names.append(user or orig)

        out: list[tuple[str, str, float]] = []
        for index in range(reading_count):
            off = reading_off + index * reading_size
            if off + _READING_VALUE_OFF + 8 > len(buf):
                break
            reading_type = int.from_bytes(buf[off : off + 4], "little", signed=True)
            if reading_type != READING_TEMP:
                continue
            sensor_index = int.from_bytes(buf[off + 4 : off + 8], "little")
            label = _decode(
                buf[off + _READING_LABEL_USER_OFF : off + _READING_LABEL_USER_OFF + 128]
            )
            if not label:
                label = _decode(buf[off + _READING_LABEL_OFF : off + _READING_LABEL_OFF + 128])
            value = struct.unpack_from("<d", buf, off + _READING_VALUE_OFF)[0]
            if not (-20.0 < value < 130.0):
                continue
            sensor = names[sensor_index] if 0 <= sensor_index < len(names) else ""
            out.append((sensor, label, value))
        return out

    def available(self) -> bool:
        opened = self._open()
        if not opened:
            return False
        base, size = opened
        try:
            return bool(self._parse(base, size))
        finally:
            self._k32.UnmapViewOfFile(ctypes.c_void_p(base))

    def read(self) -> tuple[float, str] | None:
        opened = self._open()
        if not opened:
            return None
        base, size = opened
        try:
            readings = self._parse(base, size)
        except Exception:
            readings = []
        finally:
            self._k32.UnmapViewOfFile(ctypes.c_void_p(base))
        if not readings:
            return None
        return self._pick(readings)

    @classmethod
    def _pick(cls, readings: list[tuple[str, str, float]]) -> tuple[float, str]:
        # 1) 先按标签优先级挑（只认 CPU 相关传感器）
        for wanted in cls.PREFERRED:
            for sensor, label, value in readings:
                low = label.lower()
                if low.startswith(wanted) and ("cpu" in sensor.lower() or "cpu" in low):
                    return round(value, 1), label
        # 2) 退而求其次：CPU 传感器上的最高温度
        cpu_only = [r for r in readings if "cpu" in r[0].lower()]
        pool = cpu_only or readings
        _sensor, label, value = max(pool, key=lambda item: item[2])
        return round(value, 1), label


# ---------------------------------------------------------------- LibreHardwareMonitor

_LHM_TRIED = False
_LHM_OK = False


def _lhm_available() -> bool:
    global _LHM_TRIED, _LHM_OK
    if _LHM_TRIED:
        return _LHM_OK
    _LHM_TRIED = True
    try:
        import win32com.client  # type: ignore

        wmi = win32com.client.GetObject("winmgmts:")
        rows = wmi.ExecQuery(
            "SELECT Name FROM Sensor WHERE SensorType='Temperature'",
            "WQL",
            0x30,
        )
        _LHM_OK = bool(list(rows))
    except Exception:
        _LHM_OK = False
    return _LHM_OK


def _lhm_score(name: str) -> int:
    low = name.lower()
    if "package" in low:
        return 5
    if "tctl" in low or "tdie" in low:
        return 4
    if low.startswith("cpu"):
        return 3
    if "core max" in low:
        return 2
    if "core" in low:
        return 1
    return 0


def _read_lhm() -> tuple[float, str] | None:
    try:
        import win32com.client  # type: ignore

        wmi = win32com.client.GetObject("winmgmts:")
        best: tuple[int, float, str] | None = None
        for row in wmi.ExecQuery(
            "SELECT Name, Value FROM Sensor WHERE SensorType='Temperature'",
            "WQL",
            0x30,
        ):
            name = str(row.Name)
            score = _lhm_score(name)
            if score <= 0:
                continue
            value = float(row.Value)
            if not (-20.0 < value < 130.0):
                continue
            if best is None or score > best[0]:
                best = (score, value, name)
        if best is None:
            return None
        return round(best[1], 1), best[2]
    except Exception:
        return None


# ---------------------------------------------------------------- ACPI / PDH


class _PDH_COUNTER(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class AcpiReader:
    """ACPI 温区（PDH）。带活性校验，长期不变则判定为占位值。"""

    CANDIDATES = (
        (r"\Thermal Zone Information(\_TZ.TZ01)\High Precision Temperature", True),
        (r"\Thermal Zone Information(\_TZ.TZ00)\High Precision Temperature", True),
        (r"\Thermal Zone Information(\_TZ.THRM)\High Precision Temperature", True),
        (r"\Thermal Zone Information(\_TZ.TZ01)\Temperature", False),
        (r"\Thermal Zone Information(\_TZ.TZ00)\Temperature", False),
    )
    STATIC_WINDOW = 6
    STATIC_EPSILON = 0.15

    def __init__(self) -> None:
        self._pdh = None
        self._query = None
        self._counter = None
        self._high_precision = True
        self._history: deque[float] = deque(maxlen=self.STATIC_WINDOW)
        self._init()

    def _init(self) -> None:
        if os.name != "nt":
            return
        try:
            pdh = ctypes.WinDLL("pdh")
            pdh.PdhOpenQueryW.argtypes = [
                wintypes.LPCWSTR,
                ctypes.c_size_t,
                ctypes.POINTER(wintypes.HANDLE),
            ]
            pdh.PdhOpenQueryW.restype = ctypes.c_long
            pdh.PdhAddEnglishCounterW.argtypes = [
                wintypes.HANDLE,
                wintypes.LPCWSTR,
                ctypes.c_size_t,
                ctypes.POINTER(wintypes.HANDLE),
            ]
            pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
            pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
            pdh.PdhCollectQueryData.restype = ctypes.c_long
            pdh.PdhGetFormattedCounterValue.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(_PDH_COUNTER),
            ]
            pdh.PdhGetFormattedCounterValue.restype = ctypes.c_long
            pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]

            query = wintypes.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                return
            for path, high_precision in self.CANDIDATES:
                counter = wintypes.HANDLE()
                if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)) == 0:
                    self._pdh = pdh
                    self._query = query
                    self._counter = counter
                    self._high_precision = high_precision
                    pdh.PdhCollectQueryData(query)  # 预热：第一次读数无意义
                    return
            pdh.PdhCloseQuery(query)
        except Exception:
            self._pdh = None

    def available(self) -> bool:
        return self._pdh is not None

    def read(self) -> tuple[float, str] | None:
        if not self._pdh or not self._query or not self._counter:
            return None
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return None
            value = _PDH_COUNTER()
            if (
                self._pdh.PdhGetFormattedCounterValue(
                    self._counter, 0x00000200, None, ctypes.byref(value)
                )
                != 0
            ):
                return None
            raw = value.doubleValue
            celsius = (raw / 10.0 - 273.15) if self._high_precision else (raw - 273.15)
            if not (-20.0 < celsius < 130.0):
                return None
            self._history.append(celsius)
            return round(celsius, 1), "ACPI 温区"
        except Exception:
            return None

    def is_static(self) -> bool:
        """连续采样几乎不变 → 判定为占位值。"""
        if len(self._history) < self.STATIC_WINDOW:
            return False
        return (max(self._history) - min(self._history)) < self.STATIC_EPSILON

    def close(self) -> None:
        if self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._pdh = None
            self._query = None


# ---------------------------------------------------------------- 对外接口


@dataclass(slots=True)
class TempReading:
    value: float | None
    source: str
    state: str  # ok | static | unavailable | off
    detail: str = ""


class TemperatureReader:
    """按优先级选择可用后端，并在同一后端上保持稳定。"""

    def __init__(self, mode: str = "auto") -> None:
        self.mode = (mode or "auto").lower()
        self._hwinfo = HwinfoReader()
        self._acpi: AcpiReader | None = None
        self._backend: str | None = None
        self._last: TempReading = TempReading(None, "", "unavailable", "未初始化")

    def _pick_backend(self) -> str:
        if self.mode == "off":
            return "off"
        if self.mode == "lhm":
            return "lhm" if _lhm_available() else "unavailable"
        if self.mode == "acpi":
            return "acpi"
        # 自动模式的备用源；HWiNFO 在每次 poll 时独立探测。
        if _lhm_available():
            return "lhm"
        return "acpi"

    def poll(self) -> TempReading:
        # 自动和指定 HWiNFO 模式都要重新探测，不能在断开后永久降级。
        if self.mode in ("auto", "hwinfo"):
            result = self._hwinfo.read()
            if result is not None:
                value, label = result
                self._last = TempReading(value, "HWiNFO", "ok", label)
                return self._last
            if self.mode == "hwinfo":
                self._last = TempReading(None, "HWiNFO", "unavailable", "HWiNFO 未发布实时读数；请在托盘设置中重新开启 Shared Memory Support")
                return self._last

        if self._backend is None:
            self._backend = self._pick_backend()

        if self._backend == "off":
            self._last = TempReading(None, "", "off", "温度读取已关闭")
            return self._last

        if self._backend == "unavailable":
            self._last = TempReading(None, "", "unavailable", "指定的温度来源当前不可用")
            return self._last

        if self._backend == "lhm":
            result = _read_lhm()
            if result:
                value, label = result
                self._last = TempReading(value, "LibreHardwareMonitor", "ok", label)
                return self._last
            self._backend = "acpi"

        if self._acpi is None:
            self._acpi = AcpiReader()
        result = self._acpi.read() if self._acpi.available() else None
        if result is None:
            self._last = TempReading(None, "ACPI 温区", "unavailable", "系统未提供可读温度传感器")
            return self._last
        value, label = result
        if self._acpi.is_static():
            self._last = TempReading(
                None,
                label,
                "static",
                f"ACPI 温区恒为 {value:.1f}℃ 不随负载变化，判定为占位值（非 CPU 封装温度）",
            )
            return self._last
        self._last = TempReading(value, label, "ok", "ACPI 温区读数")
        return self._last

    def close(self) -> None:
        if self._acpi is not None:
            self._acpi.close()
