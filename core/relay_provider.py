"""Optional relay-dashboard usage reader.

The user supplies a compatible base URL and a Windows Credential Manager target;
the desktop app refreshes the token pair and reads balance/today usage.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from core import relay_auth
from core.relay_auth import NeedLogin, RelayAuth, TokenBundle, shared_auth

log = logging.getLogger("agentpulse.relay")

CHINA_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


@dataclass(slots=True)
class RelayCall:
    request_time: str
    model: str
    tokens: int
    input_tokens: int
    output_tokens: int
    actual_cost: float


@dataclass(slots=True)
class RelayUsageState:
    ok: bool = False
    error: str = ""
    balance: float | None = None
    today_cost: float | None = None
    standard_cost: float | None = None
    today_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    today_requests: int = 0
    updated_at: str = ""
    recent_calls: list[RelayCall] = field(default_factory=list)
    # 授权状态：needs_login=True 表示刷新链已断，需要程序内重新登录
    needs_login: bool = False
    auth_remaining_s: int = 0
    auth_source: str = ""


class RelayMonitor:
    def __init__(
        self,
        auth: RelayAuth | None = None,
        base_url: str = "",
        credential_target: str = "",
    ) -> None:
        if base_url or credential_target:
            relay_auth.configure(base_url, credential_target)
        self.auth = auth or shared_auth()
        self._state = RelayUsageState()
        self._last_poll = 0.0

    @property
    def state(self) -> RelayUsageState:
        return self._state

    # -- 授权 --------------------------------------------------------

    def adopt_tokens(self, data: dict, source: str = "webengine") -> None:
        """界面拿到登录结果后调用：接管令牌并让下一次轮询立刻生效。"""
        self.auth.adopt(data, source)
        self._last_poll = 0.0

    def _auth_failed(self, message: str) -> RelayUsageState:
        self._state = RelayUsageState(error=message, needs_login=True)
        return self._state

    # -- 请求 --------------------------------------------------------

    @staticmethod
    def _request_json(client: httpx.Client, path: str, params: dict | None = None) -> dict:
        response = client.get(path, params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise RuntimeError(str((payload or {}).get("message") or "中转站接口响应异常"))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("中转站接口数据格式异常")
        return data

    def _fetch(self, bundle: TokenBundle) -> RelayUsageState:
        with httpx.Client(
            base_url=relay_auth.API_BASE,
            headers={
                "Authorization": f"Bearer {bundle.access_token}",
                "Accept": "application/json",
            },
            timeout=12.0,
        ) as client:
            profile = self._request_json(client, "/auth/me", {"timezone": "Asia/Shanghai"})
            stats = self._request_json(
                client, "/usage/dashboard/stats", {"timezone": "Asia/Shanghai"}
            )
            today = datetime.now(CHINA_TZ).date().isoformat()
            usage = self._request_json(
                client,
                "/usage",
                {
                    "page": 1,
                    "page_size": 3,
                    "start_date": today,
                    "end_date": today,
                    "sort_by": "created_at",
                    "sort_order": "desc",
                    "timezone": "Asia/Shanghai",
                },
            )

        calls: list[RelayCall] = []
        for item in usage.get("items") or []:
            created_at = str(item.get("created_at") or "")
            try:
                request_time = (
                    datetime.fromisoformat(created_at).astimezone(CHINA_TZ).strftime("%H:%M:%S")
                )
            except ValueError:
                request_time = created_at
            input_tokens = int(item.get("input_tokens") or 0)
            output_tokens = int(item.get("output_tokens") or 0)
            cache_tokens = int(item.get("cache_creation_tokens") or 0) + int(
                item.get("cache_read_tokens") or 0
            )
            calls.append(
                RelayCall(
                    request_time=request_time,
                    model=str(item.get("model") or "未知模型"),
                    tokens=input_tokens + output_tokens + cache_tokens,
                    input_tokens=input_tokens + cache_tokens,
                    output_tokens=output_tokens,
                    actual_cost=float(item.get("actual_cost") or 0.0),
                )
            )

        return RelayUsageState(
            ok=True,
            balance=float(profile["balance"]) if profile.get("balance") is not None else None,
            today_cost=float(stats.get("today_actual_cost") or 0.0),
            standard_cost=float(stats.get("today_cost") or 0.0),
            today_tokens=int(stats.get("today_tokens") or 0),
            input_tokens=int(stats.get("today_input_tokens") or 0),
            output_tokens=int(stats.get("today_output_tokens") or 0),
            today_requests=int(stats.get("today_requests") or 0),
            updated_at=datetime.now().strftime("%H:%M:%S"),
            recent_calls=calls,
            auth_remaining_s=bundle.remaining,
            auth_source=bundle.source,
        )

    # -- 轮询 --------------------------------------------------------

    def poll(self, force: bool = False) -> RelayUsageState:
        if not relay_auth.API_BASE or not relay_auth.CREDENTIAL_TARGET:
            return self._auth_failed("未配置中转站 Base URL / 凭据目标")
        now = time.monotonic()
        if not force and self._last_poll and now - self._last_poll < 25:
            return self._state
        self._last_poll = now

        try:
            bundle = self.auth.ensure()
        except NeedLogin as exc:
            return self._auth_failed(str(exc) or "需要登录中转站")
        except Exception as exc:  # 凭据库读写异常等
            log.exception("读取中转站授权失败")
            return self._auth_failed(f"中转站授权异常：{type(exc).__name__}")

        try:
            self._state = self._fetch(bundle)
            return self._state
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                self._state = RelayUsageState(
                    error=f"中转站请求失败：HTTP {exc.response.status_code}"
                )
                return self._state
            # 访问令牌被站点提前作废（比如别处踢了会话）：换一对再试一次
            log.info("中转站访问令牌被拒，尝试刷新后重试")
            try:
                bundle = self.auth.refresh_now()
                self._state = self._fetch(bundle)
                return self._state
            except NeedLogin as refresh_exc:
                return self._auth_failed(str(refresh_exc) or "中转站登录已失效")
            except Exception as exc:
                self._state = RelayUsageState(error=f"中转站读取失败：{type(exc).__name__}")
                return self._state
        except Exception as exc:
            log.exception("读取中转站用量失败")
            self._state = RelayUsageState(error=f"中转站读取失败：{type(exc).__name__}")
            return self._state
