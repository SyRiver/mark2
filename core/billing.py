"""DSH 账号账单：余额 / 今日消费 / 今日 token / 今日请求数。

全部来自 DeepSeek 平台自己的统计接口（和网页仪表盘同一套数据），不再用 token 折算：

    GET /api/v0/users/get_user_summary          余额、累计消费
    GET /api/v0/usage/by_api_key/cost           今日消费金额（按 API Key 分桶）
    GET /api/v0/usage/by_api_key/amount         今日 token / 请求次数

鉴权：DSH 账号的 grant 放在 ``x-dsh-auth-token``，配合 5 个 x-client-* 头。
用量接口的 ``start`` / ``end`` 必须是**整小时对齐**的秒级时间戳，``tz`` 是整小时时区偏移，
否则平台返回 INVALID_PARAM（这是实测踩出来的口径）。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx

PLATFORM_ORIGIN = "https://platform.deepseek.com"
SUMMARY_PATH = "/api/v0/users/get_user_summary"
API_KEYS_PATH = "/api/v0/users/get_api_keys"
COST_PATH = "/api/v0/usage/by_api_key/cost"
AMOUNT_PATH = "/api/v0/usage/by_api_key/amount"
CREDENTIALS_PATH = Path.home() / ".dsh" / ".credentials.yaml"
DSH_VERSION_FILE = Path(os.environ.get("DSH_VERSION_FILE", "")) if os.environ.get("DSH_VERSION_FILE") else None


@dataclass(slots=True)
class BillingState:
    currency: str = "CNY"
    balance: float | None = None       # 充值余额
    bonus: float | None = None         # 赠送余额
    total_costs: float | None = None   # 累计消费
    today_cost: float | None = None    # 今日消费（平台统计）
    today_tokens: int = 0              # 今日 token（平台统计）
    today_requests: int = 0            # 今日请求次数（平台统计）
    key_name: str = ""                 # 统计口径对应的 API Key 名称
    source: str = "DSH 平台"
    error: str = ""
    updated_at: str = ""
    stale: bool = False

    @property
    def ok(self) -> bool:
        return self.balance is not None

    @property
    def rate_per_million(self) -> float | None:
        """今日实扣 ÷ 今日 token，反推的综合单价（元/百万 token）。"""
        if self.today_cost and self.today_tokens > 0:
            return self.today_cost / self.today_tokens * 1_000_000.0
        return None


def _read_grant(path: Path = CREDENTIALS_PATH) -> tuple[str, str]:
    """从 DSH 凭据文件里取出 platform grant 和 issuer（不依赖 yaml 库）。

    文件是 2 空格缩进的 YAML，结构形如::

        records:
          deepseek-account-platform/default:
            kind: grant
            payload:
              version: 1
              token: xxxx
              issuer: https://platform.deepseek.com
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "", ""

    inside = False
    depth = 0
    token = ""
    issuer = ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()

        if not inside:
            if stripped.startswith("deepseek-account-platform/default:"):
                inside = True
                depth = indent
            continue
        if indent <= depth:
            break
        match = re.match(r"token:\s*(\S+)", stripped)
        if match and not token:
            token = match.group(1).strip()
            continue
        match = re.match(r"issuer:\s*(\S+)", stripped)
        if match and not issuer:
            issuer = match.group(1).strip()

    if token:
        return token, issuer
    fallback = re.search(r"token:\s*(\S+)\s*\n\s*issuer:\s*(\S+)", text)
    if fallback:
        return fallback.group(1).strip(), fallback.group(2).strip()
    return "", ""


def _read_version() -> str:
    try:
        if DSH_VERSION_FILE is not None:
            return DSH_VERSION_FILE.read_text(encoding="utf-8").strip() or "1.0.0"
    except OSError:
        pass
    return os.environ.get("DSH_VERSION", "1.0.0")


def _num(value) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _hour_range(now: datetime | None = None) -> tuple[int, int, int]:
    """今日窗口：整小时对齐的 [零点, 当前整点+1h]，以及整小时时区偏移。"""
    now = now or datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tz_sec = int(-time.timezone) or 28800
    tz = 3600 * (tz_sec // 3600)
    shift = tz_sec - tz
    start = int(midnight.timestamp()) + shift
    end = int(now.timestamp()) + shift
    start = start // 3600 * 3600
    end = end // 3600 * 3600 + 3600
    return start, end, tz


class DshAccountBilling:
    """带缓存的账单轮询器（单线程使用）。"""

    def __init__(self, interval_s: float = 30.0, credentials_path: Path = CREDENTIALS_PATH) -> None:
        self._interval = max(10.0, float(interval_s))
        self._credentials_path = credentials_path
        self._version = _read_version()
        self._state = BillingState()
        self._last_try = 0.0
        self._tracking_id = ""
        self._key_name = ""

    @property
    def state(self) -> BillingState:
        return self._state

    # ------------------------------------------------------------ HTTP

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "x-dsh-auth-token": token,
            "x-client-platform": "desktop-win",
            "x-client-bundle-id": "",
            "x-client-locale": "zh_CN",
            "x-client-version": self._version,
            "x-client-timezone-offset": str(int(-time.timezone) or 28800),
            "Accept": "application/json",
        }

    @staticmethod
    def _biz(payload: dict) -> dict:
        """解出 biz_data；biz_code 非 0 抛 RuntimeError。"""
        if not isinstance(payload, dict):
            raise RuntimeError("响应格式异常")
        inner = payload.get("data") or {}
        if payload.get("code") == 40003 or inner.get("biz_code") == 40003:
            raise PermissionError("登录已过期，请在 DSH 重新登录")
        if inner.get("biz_code") not in (0, None):
            raise RuntimeError(str(inner.get("biz_msg") or inner.get("biz_code")))
        return inner.get("biz_data") or {}

    def _resolve_tracking_id(self, client: httpx.Client, headers: dict[str, str]) -> None:
        """找到 DSH 托管密钥的 tracking_id，让统计口径和仪表盘一致。"""
        if self._tracking_id:
            return
        try:
            data = self._biz(client.get(PLATFORM_ORIGIN + API_KEYS_PATH, headers=headers).json())
        except Exception:
            return
        for key in data.get("api_keys") or []:
            tracking = key.get("tracking_id")
            if not tracking:
                continue
            if str(key.get("key_type", "")).upper() == "DSH" or "harness" in str(key.get("name", "")).lower():
                self._tracking_id = tracking
                self._key_name = str(key.get("name") or "DSH")
                return
        for key in data.get("api_keys") or []:
            if key.get("tracking_id"):
                self._tracking_id = key["tracking_id"]
                self._key_name = str(key.get("name") or "")
                return

    def _usage(self, client: httpx.Client, headers: dict[str, str], path: str) -> dict:
        start, end, tz = _hour_range()
        params: dict[str, object] = {"start": start, "end": end, "tz": tz}
        if self._tracking_id:
            params["api_key_tracking_id"] = self._tracking_id
        return self._biz(client.get(PLATFORM_ORIGIN + path, headers=headers, params=params).json())

    # ------------------------------------------------------------ 轮询

    def poll(self, force: bool = False) -> BillingState:
        now = time.monotonic()
        if not force and self._last_try and now - self._last_try < self._interval:
            return self._state
        self._last_try = now

        token, issuer = _read_grant(self._credentials_path)
        if not token:
            self._state = BillingState(error="未找到 DSH 账号登录态")
            return self._state
        if issuer and issuer.rstrip("/") != PLATFORM_ORIGIN:
            self._state = BillingState(error=f"账号签发方不匹配：{issuer}")
            return self._state

        headers = self._headers(token)
        try:
            with httpx.Client(timeout=15.0) as client:
                summary = self._biz(client.get(PLATFORM_ORIGIN + SUMMARY_PATH, headers=headers).json())
                self._resolve_tracking_id(client, headers)
                amount = self._usage(client, headers, AMOUNT_PATH)
                cost = self._usage(client, headers, COST_PATH)
        except PermissionError as exc:
            self._state = BillingState(error=str(exc))
            return self._state
        except Exception as exc:
            previous = self._state
            if previous.updated_at:
                previous.stale = True
                previous.error = f"{type(exc).__name__}"
                return previous
            self._state = BillingState(error=str(exc)[:60] or type(exc).__name__)
            return self._state

        state = BillingState(source="DSH 平台", updated_at=datetime.now().strftime("%H:%M:%S"))
        wallets = summary.get("normal_wallets") or []
        for wallet in wallets:
            value = _num(wallet.get("balance"))
            if value is not None:
                state.balance = value
                state.currency = str(wallet.get("currency") or "CNY")
                break
        for wallet in summary.get("bonus_wallets") or []:
            value = _num(wallet.get("balance"))
            if value is not None:
                state.bonus = value
                break
        for item in summary.get("total_costs") or []:
            value = _num(item.get("amount"))
            if value is not None:
                state.total_costs = value
                break

        # 今日消费（平台实扣）
        total_cost = 0.0
        cost_seen = False
        for block in cost.get("data") or []:
            if block.get("currency"):
                state.currency = str(block["currency"])
            for series in block.get("series") or []:
                for bucket in series.get("buckets") or []:
                    value = _num(bucket.get("cost"))
                    if value is not None:
                        total_cost += value
                        cost_seen = True
        state.today_cost = round(total_cost, 4) if cost_seen else None

        # 今日 token / 请求次数（接口字段是大写下划线风格）
        tokens = 0
        requests = 0
        for series in amount.get("series") or []:
            for bucket in series.get("buckets") or []:
                usage = bucket.get("usage") or {}
                for key in ("PROMPT_CACHE_HIT_TOKEN", "PROMPT_CACHE_MISS_TOKEN", "RESPONSE_TOKEN"):
                    tokens += int(usage.get(key) or 0)
                requests += int(usage.get("REQUEST") or 0)
        state.today_tokens = tokens
        state.today_requests = requests
        state.key_name = self._key_name

        self._state = state
        return state
