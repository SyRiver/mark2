"""DeepSeek Harness（DSH）本机用量与实时 TPS 采集。

数据来源（全部为本机文件，不联网、不额外授权）：
    ~/.dsh/sessions/<workspace>/<session>/session.v4.jsonl.zstd
        每个 ``assistant/message`` 事件带 ``data.usage``：
        {inputTokens, outputTokens, cacheReadTokens, cacheWriteTokens, totalTokens}
        以及 ``turn`` / ``step`` / ``time``，可精确按天、按任务、按模型聚合。
    ~/.dsh/storages/session_projcache/sessions/<session>.json
        会话级缓存：sessionStats（turn/step/ttft/decode/openStep）、标题、当前模型。
        文件很小（5~9 KB），适合高频轮询做"是否正在生成"的实时判断。

费用口径：token × 单价。单价优先级
    1. config.dsh.pricing["provider/model"] 或 ["model"]
       可写 input/cache_read/output，也可写 blended（每百万 token 综合单价）
    2. 账单接口反推出的当日单价（由账单的 model → cost/tokens 反推）
    3. 都没有 → 只显示 token，不编造金额
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

_TURN_STEP_RE = re.compile(r'"turn":(\d+),"step":(\d+)')

try:  # Python 3.14+ 自带 zstd
    from compression import zstd as _stdlib_zstd  # type: ignore
except Exception:  # pragma: no cover
    _stdlib_zstd = None

try:  # 可选的第三方实现
    import zstandard as _py_zstandard  # type: ignore
except Exception:  # pragma: no cover
    _py_zstandard = None


def _decompress(data: bytes) -> bytes:
    """解压 zstd。DSH 的会话文件是"每事件追加一帧"的多帧格式（实测单文件几百帧）：
    ``zstd.decompress`` 会逐帧串起来，1.2 MB 需要 160 ms；``ZstdFile.read`` 同样多帧
    只要 23 ms，所以优先走后者。
    """
    if _stdlib_zstd is not None:
        try:
            import io

            with _stdlib_zstd.ZstdFile(io.BytesIO(data), "rb") as fh:
                return fh.read()
        except Exception:
            return _stdlib_zstd.decompress(data)
    if _py_zstandard is not None:
        return _py_zstandard.ZstdDecompressor().decompressobj().decompress(data)
    raise RuntimeError("缺少 zstd 解压支持（Python 3.14+ 自带 compression.zstd）")


ZSTD_AVAILABLE = _stdlib_zstd is not None or _py_zstandard is not None

_TOKEN_KEYS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "totalTokens")


def _find_time(line: str) -> float:
    """取事件顶层的 "time":<毫秒>，只在行首 96 字符里找，避免命中正文。"""
    idx = line.find('"time":', 0, 96)
    if idx < 0:
        return 0.0
    pos = idx + 7
    while pos < len(line) and line[pos] in " \t":
        pos += 1
    start = pos
    while pos < len(line) and line[pos].isdigit():
        pos += 1
    if pos == start:
        return 0.0
    return int(line[start:pos]) / 1000.0


def _find_usage(line: str) -> dict[str, Any] | None:
    """从行尾往前找 data.usage 对象并只解析这一小段 JSON。

    用 rfind 是因为 usage 一定在 message 正文之后；正文里即使出现 "usage": 字样
    也不会被误取。解析结果必须带 token 字段，否则视为没找到。
    """
    idx = line.rfind('"usage":')
    if idx < 0:
        return None
    start = idx + 8
    while start < len(line) and line[start] in " \t":
        start += 1
    if start >= len(line) or line[start] != "{":
        return None
    depth = 0
    limit = min(len(line), start + 1024)
    for pos in range(start, limit):
        ch = line[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(line[start : pos + 1])
                except Exception:
                    return None
                if isinstance(parsed, dict) and any(k in parsed for k in _TOKEN_KEYS):
                    return parsed
                return None
    return None


def _parse_assistant_line(line: str) -> tuple[dict[str, Any] | None, int, int, float]:
    """返回 (usage, turn, step, when)；快速路径失败时回退整行解析。"""
    usage = _find_usage(line)
    when = _find_time(line)
    match = _TURN_STEP_RE.search(line, 0, 400)
    if usage is not None and match is not None:
        return usage, int(match.group(1)), int(match.group(2)), when
    try:
        event = json.loads(line)
    except Exception:
        return None, 0, 0, when
    data = event.get("data") or {}
    return (
        data.get("usage") or None,
        int(data.get("turn") or 0),
        int(data.get("step") or 0),
        float(event.get("time") or 0) / 1000.0,
    )


@dataclass(slots=True)
class TokenTotals:
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0

    def add(self, usage: dict[str, Any]) -> None:
        self.input += int(usage.get("inputTokens") or 0)
        self.cache_read += int(usage.get("cacheReadTokens") or 0)
        self.cache_write += int(usage.get("cacheWriteTokens") or 0)
        self.output += int(usage.get("outputTokens") or 0)

    def merge(self, other: "TokenTotals") -> None:
        self.input += other.input
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write
        self.output += other.output

    @property
    def total(self) -> int:
        return self.input + self.cache_read + self.cache_write + self.output


@dataclass(slots=True)
class _FileState:
    """增量解析游标：已消费的压缩字节数 + 指纹 + 未闭合残行。"""

    consumed: int
    head: bytes
    tail: bytes
    remainder: str


@dataclass(slots=True)
class ParsedSession:
    session_id: str
    path: str
    mtime: float
    size: int
    title: str = ""
    cwd: str = ""
    provider: str = ""
    model: str = ""
    created_at: float = 0.0
    last_activity: float = 0.0
    steps: int = 0
    totals: TokenTotals = field(default_factory=TokenTotals)
    per_day: dict[str, TokenTotals] = field(default_factory=dict)
    per_day_model: dict[str, dict[str, TokenTotals]] = field(default_factory=dict)
    turns_per_day: dict[str, set[int]] = field(default_factory=dict)
    last_step_tps: float | None = None
    tps_history: list[float] = field(default_factory=list)
    last_message_at: float = 0.0
    last_step_start_at: float = 0.0
    step_starts: dict[tuple[int, int], float] = field(default_factory=dict)

    @property
    def model_key(self) -> str:
        if self.provider and self.model:
            return f"{self.provider}/{self.model}"
        return self.model or self.provider or "unknown"

    @property
    def busy(self) -> bool:
        """有 step 开始但还没有落盘的 assistant/message → 模型正在生成。"""
        return self.last_step_start_at > self.last_message_at + 0.001

    @property
    def avg_tps(self) -> float | None:
        """最近若干步的平均生成速度，比单步更稳定。"""
        window = self.tps_history[-4:]
        if not window:
            return self.last_step_tps
        return round(sum(window) / len(window), 1)


@dataclass(slots=True)
class DshTask:
    session_id: str
    title: str
    workspace: str
    model: str
    cost_usd: float | None
    tokens_total: int
    tokens_out: int
    steps: int
    updated_at: float
    live: bool
    tps: float | None


@dataclass(slots=True)
class DshSnapshot:
    available: bool = False
    note: str = ""
    currency: str = "CNY"
    # 今日（本机时区）：token × 单价折算，真实账单由 core.billing 提供
    today_cost: float | None = None
    today_input: int = 0
    today_output: int = 0
    today_total: int = 0
    today_turns: int = 0
    today_tasks: int = 0
    # 实时
    live_tps: float | None = None
    live_model: str = ""
    generating: bool = False
    generating_for_s: float = 0.0
    ttft_s: float | None = None
    decode_tps: float | None = None
    last_activity: float = 0.0
    # 最近任务
    recent: list[DshTask] = field(default_factory=list)
    scanned_sessions: int = 0
    scan_ms: float = 0.0
    updated_at: str = ""


class DshMonitor:
    """扫描 DSH 会话文件，产出用量快照。请在单个采样线程内调用。"""

    def __init__(
        self,
        sessions_dir: str = "~/.dsh/sessions",
        cache_dir: str = "~/.dsh/storages/session_projcache/sessions",
        pricing: dict[str, Any] | None = None,
        recent_tasks: int = 3,
        reparse_interval_s: float = 1.0,
        mask_titles: bool = True,
        currency: str = "CNY",
    ) -> None:
        self.sessions_dir = Path(os.path.expanduser(sessions_dir))
        self.cache_dir = Path(os.path.expanduser(cache_dir))
        self.pricing: dict[str, Any] = pricing or {}
        self.recent_tasks = max(1, min(int(recent_tasks), 8))
        self.reparse_interval_s = reparse_interval_s
        self.mask_titles = bool(mask_titles)
        self.currency = currency or "CNY"
        self._parsed: dict[str, ParsedSession] = {}
        self._last_parse_at: dict[str, float] = {}
        self._parse_cost: dict[str, float] = {}
        self._file_state: dict[str, _FileState] = {}
        self._lock = threading.Lock()
        # 用账户实扣反推出的综合单价（元/百万 token），优先级高于配置里的单价表
        self.blended_override: float | None = None

    # ------------------------------------------------------------ 价格

    def price_of(self, model_key: str, model: str) -> dict[str, float] | None:
        # 账户实扣反推的单价优先：它反映真正扣了多少钱
        if self.blended_override is not None and self.blended_override > 0:
            return {"blended": float(self.blended_override)}
        entry = self.pricing.get(model_key) or self.pricing.get(model)
        if isinstance(entry, dict):
            if "blended" in entry:
                return {"blended": float(entry["blended"])}
            out = {
                "input": float(entry.get("input", 0.0)),
                "cache_read": float(entry.get("cache_read", entry.get("input", 0.0))),
                "cache_write": float(entry.get("cache_write", entry.get("input", 0.0))),
                "output": float(entry.get("output", 0.0)),
            }
            if any(out.values()):
                return out
        return None

    def cost_of(self, totals: TokenTotals, model_key: str, model: str) -> float | None:
        price = self.price_of(model_key, model)
        if price is None or totals.total <= 0:
            return None
        if "blended" in price:
            return totals.total * price["blended"] / 1_000_000.0
        return (
            totals.input * price["input"]
            + totals.cache_read * price["cache_read"]
            + totals.cache_write * price["cache_write"]
            + totals.output * price["output"]
        ) / 1_000_000.0

    @staticmethod
    def _model_of(key: str) -> str:
        return key.split("/", 1)[1] if "/" in key else key

    @staticmethod
    def _session_model_totals(parsed: ParsedSession) -> dict[str, TokenTotals]:
        """全会话按模型累计（跨天合并）。"""
        out: dict[str, TokenTotals] = {}
        for day_models in parsed.per_day_model.values():
            for key, totals in day_models.items():
                out.setdefault(key, TokenTotals()).merge(totals)
        return out

    # ------------------------------------------------------------ 解析

    def _parse_file(self, path: Path, mtime: float, size: int) -> ParsedSession | None:
        """全量解析（首次或发现文件被重写时使用）。"""
        try:
            raw = path.read_bytes()
            text = _decompress(raw).decode("utf-8", errors="ignore")
        except Exception:
            return None

        parsed = ParsedSession(session_id=path.parent.name, path=str(path), mtime=mtime, size=size)
        self._parse_text(text, parsed, complete=True)
        self._file_state[str(path)] = _FileState(
            consumed=len(raw), head=raw[:64], tail=raw[-32:], remainder=""
        )
        return parsed

    def _append_file(self, path: Path, mtime: float, size: int, parsed: ParsedSession) -> bool:
        """增量解析：只解压追加的那几帧。返回 False 表示需要回退到全量解析。"""
        key = str(path)
        state = self._file_state.get(key)
        if state is None or state.consumed > size:
            return False
        try:
            with path.open("rb") as fh:
                head = fh.read(64)
                if head != state.head:
                    return False
                if state.consumed >= 32:
                    fh.seek(state.consumed - 32)
                    if fh.read(32) != state.tail:
                        return False
                fh.seek(state.consumed)
                chunk = fh.read()
        except OSError:
            return False
        if not chunk:
            parsed.mtime = mtime
            parsed.size = size
            return True
        # 追加区必须从帧边界开始；否则说明上次读到了半帧，改走全量解析
        if not chunk.startswith(b"\x28\xb5\x2f\xfd"):
            return False
        try:
            text = state.remainder + _decompress(chunk).decode("utf-8", errors="ignore")
        except Exception:
            return False
        state.remainder = self._parse_text(text, parsed, complete=False)
        state.consumed += len(chunk)
        state.tail = (state.tail + chunk)[-32:]
        parsed.mtime = mtime
        parsed.size = size
        return True

    def _parse_text(self, text: str, parsed: ParsedSession, complete: bool) -> str:
        """解析文本并累加到 parsed；返回未闭合的尾部残行。"""
        lines = text.split("\n")
        remainder = ""
        if not complete and lines:
            remainder = lines.pop()
            if remainder.endswith("\r"):
                remainder = remainder[:-1]

        for line in lines:
            if not line or not line.startswith('{"type":'):
                continue
            # 只处理需要的行；工具结果等大行直接跳过（长会话也能维持毫秒级）
            quote = line.find('"', 8)
            end_quote = line.find('"', quote + 1) if quote > 0 else -1
            kind = line[quote + 1 : end_quote] if end_quote > quote > 0 else ""
            if kind not in ("assistant/message", "step/start", "session", "session/title", "request/header"):
                continue

            if kind == "assistant/message":
                # 性能关键路径：这一行带着整段回复文本，动辄几十 KB，全量 json.loads
                # 会让长会话每次解析上百毫秒。这里只取 usage 子对象与 turn/step/time。
                usage, turn, step, when = _parse_assistant_line(line)
                if not usage:
                    continue
                day_key = datetime.fromtimestamp(when).strftime("%Y-%m-%d") if when else ""
                parsed.per_day.setdefault(day_key, TokenTotals()).add(usage)
                parsed.totals.add(usage)
                model_key = parsed.model_key
                parsed.per_day_model.setdefault(day_key, {}).setdefault(
                    model_key, TokenTotals()
                ).add(usage)
                parsed.turns_per_day.setdefault(day_key, set()).add(turn)
                parsed.steps += 1
                parsed.last_message_at = max(parsed.last_message_at, when)
                parsed.last_activity = max(parsed.last_activity, when)

                started = parsed.step_starts.get((turn, step))
                out_tokens = int(usage.get("outputTokens") or 0)
                if started and when > started + 0.2 and out_tokens > 0:
                    parsed.last_step_tps = round(out_tokens / (when - started), 1)
                    parsed.tps_history.append(parsed.last_step_tps)
                    if len(parsed.tps_history) > 12:
                        del parsed.tps_history[:-12]
                continue

            try:
                event = json.loads(line)
            except Exception:
                continue

            if kind == "session":
                parsed.cwd = str(event.get("cwd") or "")
                parsed.created_at = float(event.get("createdAt") or 0) / 1000.0
            elif kind == "session/title":
                title = str((event.get("data") or {}).get("title") or "").strip()
                if title:
                    parsed.title = title
            elif kind == "request/header":
                config = ((event.get("data") or {}).get("header") or {}).get("config") or {}
                if config.get("provider"):
                    parsed.provider = str(config["provider"])
                if config.get("model"):
                    parsed.model = str(config["model"])
            elif kind == "step/start":
                data = event.get("data") or {}
                when = float(event.get("time") or 0) / 1000.0
                parsed.step_starts[(int(data.get("turn") or 0), int(data.get("step") or 0))] = when
                parsed.last_step_start_at = max(parsed.last_step_start_at, when)

        if complete:
            if not parsed.title:
                parsed.title = Path(parsed.cwd).name if parsed.cwd else parsed.session_id
            if parsed.last_activity <= 0:
                parsed.last_activity = parsed.created_at or parsed.mtime
        return remainder

    def _refresh(self) -> None:
        if not self.sessions_dir.exists():
            return
        now = time.monotonic()
        try:
            candidates = list(self.sessions_dir.glob("*/*/session.v4.jsonl.zstd"))
        except OSError:
            return
        seen: set[str] = set()
        for path in candidates:
            key = str(path)
            seen.add(key)
            try:
                stat = path.stat()
            except OSError:
                continue
            cached = self._parsed.get(key)
            if cached is not None and cached.mtime == stat.st_mtime and cached.size == stat.st_size:
                continue
            # 长会话解析更贵：保证解析占用不超过约 5% 的时间
            interval = max(self.reparse_interval_s, self._parse_cost.get(key, 0.0) * 20.0)
            if now - self._last_parse_at.get(key, 0.0) < interval:
                continue
            began = time.perf_counter()
            updated = False
            if cached is not None:
                updated = self._append_file(path, stat.st_mtime, stat.st_size, cached)
            if not updated:
                parsed = self._parse_file(path, stat.st_mtime, stat.st_size)
                if parsed is not None:
                    self._parsed[key] = parsed
            self._parse_cost[key] = time.perf_counter() - began
            self._last_parse_at[key] = now
        for key in [k for k in self._parsed if k not in seen]:
            self._parsed.pop(key, None)
            self._last_parse_at.pop(key, None)
            self._parse_cost.pop(key, None)
            self._file_state.pop(key, None)

    def _live_state(self, session_id: str) -> dict[str, Any]:
        path = self.cache_dir / f"{session_id}.json"
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            rows = (data.get("record") or {}).get("rows") or {}
            return {
                "stats": (rows.get("sessionStats") or {}).get("val") or {},
                "title": (rows.get("title") or {}).get("val"),
            }
        except Exception:
            return {}

    # ------------------------------------------------------------ 对外

    def snapshot(self) -> DshSnapshot:
        started = time.perf_counter()
        if not ZSTD_AVAILABLE:
            return DshSnapshot(available=False, note="缺少 zstd 支持，无法读取 DSH 会话")
        if not self.sessions_dir.exists():
            return DshSnapshot(available=False, note=f"未找到 DSH 目录：{self.sessions_dir}")

        self._refresh()
        sessions = list(self._parsed.values())
        if not sessions:
            return DshSnapshot(available=False, note="还没有 DSH 会话记录")

        today = date.today().strftime("%Y-%m-%d")
        today_totals = TokenTotals()
        today_cost = 0.0
        cost_known = False
        today_turns = 0
        today_sessions = 0

        for parsed in sessions:
            day = parsed.per_day.get(today)
            if day is None or day.total <= 0:
                continue
            today_sessions += 1
            today_totals.merge(day)
            today_turns += len(parsed.turns_per_day.get(today, ()))
            for model_key, totals in (parsed.per_day_model.get(today) or {}).items():
                cost = self.cost_of(totals, model_key, self._model_of(model_key))
                if cost is not None:
                    today_cost += cost
                    cost_known = True

        sessions.sort(key=lambda s: s.last_activity, reverse=True)
        newest = sessions[0]
        live = self._live_state(newest.session_id)
        stats = live.get("stats") or {}
        generating = newest.busy and (time.time() - newest.last_activity) < 180
        generating_for = max(0.0, time.time() - newest.last_step_start_at) if generating else 0.0

        ttft_s = None
        decode_tps = None
        try:
            ttft_steps = int(stats.get("ttftSteps") or 0)
            ttft_ms = float(stats.get("ttftMs") or 0)
            if ttft_steps > 0 and ttft_ms > 0:
                ttft_s = round(ttft_ms / ttft_steps / 1000.0, 2)
            decode_ms = float(stats.get("decodeMs") or 0)
            decode_tokens = float(stats.get("decodeTokens") or 0)
            if decode_ms > 0 and decode_tokens > 0:
                decode_tps = round(decode_tokens / (decode_ms / 1000.0), 1)
        except Exception:
            pass

        recent: list[DshTask] = []
        for index, parsed in enumerate(sessions[: self.recent_tasks], start=1):
            cost = 0.0
            known = False
            for model_key, totals in self._session_model_totals(parsed).items():
                value = self.cost_of(totals, model_key, self._model_of(model_key))
                if value is not None:
                    cost += value
                    known = True
            # 脱敏：不把会话标题/工作区带进界面，只留序号
            title = f"任务 {index}" if self.mask_titles else (parsed.title or parsed.session_id)
            recent.append(
                DshTask(
                    session_id=parsed.session_id,
                    title=title,
                    workspace="" if self.mask_titles else (Path(parsed.cwd).name if parsed.cwd else ""),
                    model=parsed.model or parsed.provider,
                    cost_usd=round(cost, 4) if known else None,
                    tokens_total=parsed.totals.total,
                    tokens_out=parsed.totals.output,
                    steps=parsed.steps,
                    updated_at=parsed.last_activity,
                    live=generating and parsed is newest,
                    tps=parsed.avg_tps,
                )
            )

        return DshSnapshot(
            available=True,
            currency=self.currency,
            today_cost=round(today_cost, 4) if cost_known else None,
            today_input=today_totals.input,
            today_output=today_totals.output,
            today_total=today_totals.total,
            today_turns=today_turns,
            today_tasks=today_sessions,
            live_tps=newest.avg_tps,
            live_model=newest.model,
            generating=generating,
            generating_for_s=round(generating_for, 1),
            ttft_s=ttft_s,
            decode_tps=decode_tps,
            last_activity=newest.last_activity,
            recent=recent,
            scanned_sessions=len(sessions),
            scan_ms=round((time.perf_counter() - started) * 1000.0, 1),
            updated_at=datetime.now().strftime("%H:%M:%S"),
        )
