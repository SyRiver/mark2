"""系统与 Agent 资源采样。

相对原实现的变化：
- 逐进程统计改走 ``core.winapi`` 的原生接口，全量一轮约 12~15 ms（原来 1.29 s），
  因此可以把采样间隔压到 500 ms 甚至更低，数据实时性大幅提升。
- 命令行关键字对所有进程生效（命令行按 pid 缓存，只在进程首次出现时读一次），
  不再只对解释器进程生效。
- Agent 之间的进程归属去重（按配置顺序，先匹配者优先），避免同一棵进程树被
  多个 Agent 重复计入内存。
- 网络速率排除回环网卡，避免把本程序代理的本地流量算进"网速"。
- 温度走 ``core.temperature`` 的真实传感器探测，并按独立节奏采样。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import psutil

from core import winapi
from core.temperature import TemperatureReader, TempReading


@dataclass(slots=True)
class AgentMetrics:
    id: str
    name: str
    color: str
    running: bool
    process_count: int
    cpu_percent: float
    memory_mb: float
    status: str  # active | idle | offline
    top_process: str = ""


@dataclass(slots=True)
class SystemSnapshot:
    cpu_percent: float
    memory_used_gb: float
    memory_total_gb: float
    memory_percent: float
    net_up_bps: float
    net_down_bps: float
    agents: list[AgentMetrics]
    timestamp: float
    cpu_count: int = 1
    temp: TempReading = field(default_factory=lambda: TempReading(None, "", "unavailable", ""))
    process_total: int = 0
    sample_ms: float = 0.0

    @property
    def cpu_temp_c(self) -> float | None:
        return self.temp.value if self.temp.state == "ok" else None


def format_speed(bps: float) -> str:
    if bps < 1024:
        return f"{bps:.0f}B/s"
    if bps < 1024 ** 2:
        return f"{bps / 1024:.0f}K/s"
    return f"{bps / (1024 ** 2):.1f}M/s"


def _loopback_interfaces() -> set[str]:
    names: set[str] = set()
    try:
        for nic, addrs in psutil.net_if_addrs().items():
            ips = [a.address for a in addrs if getattr(a, "family", None) in (2, 23)]
            if ips and all(ip.startswith("127.") or ip in ("::1", "0.0.0.0") for ip in ips):
                names.add(nic)
    except Exception:
        pass
    return names


class SystemMonitor:
    def __init__(self, temp_mode: str = "auto", temp_poll_ms: int = 2000) -> None:
        self._cpu_count = psutil.cpu_count(logical=True) or 1
        self._sampler = winapi.create_sampler(self._cpu_count)
        self._temperature = TemperatureReader(temp_mode)
        self._temp_poll_s = max(0.5, temp_poll_ms / 1000.0)
        self._last_temp_at = 0.0
        self._temp_reading = TempReading(None, "", "unavailable", "等待首次采样")

        initial = psutil.net_io_counters(pernic=True) or {}
        self._loopback = _loopback_interfaces()
        self._last_net = self._sum_net(initial)
        self._last_time = time.monotonic()
        # 自己算整机 CPU：psutil.cpu_percent 的基线是"按线程"存的，而采集跑在
        # 每轮新建的线程里，线程 id 每次都变 → 它永远拿不到上一次的采样，恒返回 0。
        self._last_cpu_times: tuple[float, float] | None = None

    def _cpu_percent(self) -> float:
        """整机 CPU 使用率（0-100），基于 cpu_times 差值的线程无关实现。"""
        try:
            times = psutil.cpu_times()
        except Exception:
            return 0.0
        total = float(sum(times))
        idle = float(getattr(times, "idle", 0.0)) + float(getattr(times, "iowait", 0.0))
        previous = self._last_cpu_times
        self._last_cpu_times = (total, idle)
        if previous is None:
            return 0.0
        delta_total = total - previous[0]
        delta_idle = idle - previous[1]
        if delta_total <= 0:
            return 0.0
        return max(0.0, min(100.0, (1.0 - delta_idle / delta_total) * 100.0))

    def _sum_net(self, per_nic: dict[str, Any]) -> tuple[int, int]:
        sent = recv = 0
        for nic, counters in per_nic.items():
            if nic in self._loopback:
                continue
            sent += counters.bytes_sent
            recv += counters.bytes_recv
        return sent, recv

    def collect(self, agent_rules: list[dict[str, Any]]) -> SystemSnapshot:
        started = time.perf_counter()
        now = time.monotonic()
        dt = max(0.05, now - self._last_time)
        self._last_time = now

        cpu_total = self._cpu_percent()
        vm = psutil.virtual_memory()
        net_now = self._sum_net(psutil.net_io_counters(pernic=True) or {})
        up_bps = max(0.0, (net_now[0] - self._last_net[0]) / dt)
        down_bps = max(0.0, (net_now[1] - self._last_net[1]) / dt)
        self._last_net = net_now

        table = self._sampler.snapshot()

        children: dict[int, list[int]] = {}
        for entry in table.values():
            children.setdefault(entry.ppid, []).append(entry.pid)

        claimed: set[int] = set()
        plans: list[tuple[dict[str, Any], bool, list[int], str]] = []
        for rule in agent_rules:
            if not rule.get("enabled", True):
                continue
            names = {str(x).lower() for x in rule.get("process_names", []) if x}
            keywords = [str(x).lower() for x in rule.get("cmdline_keywords", []) if x]
            roots: list[int] = []
            for entry in table.values():
                if entry.name in names or (keywords and any(k in entry.cmdline for k in keywords)):
                    roots.append(entry.pid)
            root_label = table[roots[0]].name if roots else ""
            tree: set[int] = set()
            stack = [pid for pid in roots if pid not in claimed]
            while stack:
                pid = stack.pop()
                if pid in tree or pid in claimed:
                    continue
                tree.add(pid)
                for child_pid in children.get(pid, ()):
                    if child_pid not in tree:
                        stack.append(child_pid)
            claimed |= tree
            plans.append((rule, bool(roots), sorted(tree), root_label))

        wanted: list[int] = []
        for _, _, tree, _label in plans:
            wanted.extend(tree)
        samples = self._sampler.sample(wanted)

        agents: list[AgentMetrics] = []
        for rule, running, tree, root_label in plans:
            cpu_sum = 0.0
            mem_sum = 0.0
            top_name = ""
            top_cpu = 0.05
            for pid in tree:
                cpu, rss = samples.get(pid, (0.0, 0.0))
                cpu_sum += cpu
                mem_sum += rss
                entry = table.get(pid)
                if entry is not None and cpu > top_cpu:
                    top_cpu = cpu
                    top_name = entry.name
            agents.append(
                AgentMetrics(
                    id=str(rule.get("id", rule.get("name", "agent"))),
                    name=str(rule.get("name", "Agent")),
                    color=str(rule.get("color", "#38bdf8")),
                    running=running,
                    process_count=len(tree),
                    cpu_percent=round(cpu_sum, 1),
                    memory_mb=round(mem_sum, 1),
                    status=("active" if cpu_sum >= 1.0 else "idle") if running else "offline",
                    top_process=top_name or root_label,
                )
            )

        agents.sort(key=lambda a: (a.running, a.cpu_percent, a.memory_mb), reverse=True)

        if now - self._last_temp_at >= self._temp_poll_s:
            self._last_temp_at = now
            self._temp_reading = self._temperature.poll()

        return SystemSnapshot(
            cpu_percent=round(cpu_total, 1),
            memory_used_gb=round(vm.used / (1024 ** 3), 1),
            memory_total_gb=round(vm.total / (1024 ** 3), 1),
            memory_percent=round(vm.percent, 1),
            net_up_bps=up_bps,
            net_down_bps=down_bps,
            agents=agents,
            timestamp=now,
            cpu_count=self._cpu_count,
            temp=self._temp_reading,
            process_total=len(table),
            sample_ms=round((time.perf_counter() - started) * 1000.0, 1),
        )

    def close(self) -> None:
        self._temperature.close()
