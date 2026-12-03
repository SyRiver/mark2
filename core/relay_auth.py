"""Generic relay-dashboard authorization.

The desktop companion keeps an OAuth-style access/refresh token pair in the
Windows Credential Manager. The base URL and credential target are supplied
by the user; nothing is hard-coded in this file.
"""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import re
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger("agentpulse.relay.auth")

API_BASE = ""
CREDENTIAL_TARGET = ""
USER_NAME = "AgentPulse"

# 距过期不足 6 小时就提前换新令牌：一天里最多换 4 次，留足容错。
REFRESH_MARGIN_S = 6 * 3600
# 两次刷新尝试之间的最小间隔，避免接口异常时把刷新令牌打爆。
MIN_REFRESH_INTERVAL_S = 300


def configure(base_url: str, credential_target: str) -> None:
    """Set the user-supplied relay endpoint and Windows credential target."""
    global API_BASE, CREDENTIAL_TARGET
    API_BASE = str(base_url or "").strip().rstrip("/")
    CREDENTIAL_TARGET = str(credential_target or "").strip()


class NeedLogin(RuntimeError):
    """刷新链已经失效，必须重新走一次登录。"""


@dataclass(slots=True)
class TokenBundle:
    access_token: str
    refresh_token: str = ""
    expires_at: int = 0  # Unix 秒
    source: str = ""
    saved_at: int = 0

    @property
    def remaining(self) -> int:
        return max(0, int(self.expires_at - time.time()))

    def as_dict(self) -> dict[str, object]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": int(self.expires_at),
            "source": self.source,
            "saved_at": int(self.saved_at or time.time()),
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "TokenBundle | None":
        if not isinstance(data, dict):
            return None
        access = str(data.get("access_token") or "").strip()
        if not access:
            return None
        expires_at = int(data.get("expires_at") or 0)
        if not expires_at and data.get("token_expires_at"):
            # 站点的 localStorage 里存的是毫秒时间戳
            raw = int(float(data["token_expires_at"]))
            expires_at = raw // 1000 if raw > 10**12 else raw
        if not expires_at:
            expires_at = int(jwt_payload(access).get("exp") or 0)
        return cls(
            access_token=access,
            refresh_token=str(data.get("refresh_token") or ""),
            expires_at=expires_at,
            source=str(data.get("source") or ""),
            saved_at=int(data.get("saved_at") or 0),
        )


# ---------------------------------------------------------------- 凭据管理器


class _CredentialW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def _credential_api():
    if os.name != "nt":
        raise OSError("Windows 凭据管理器仅适用于 Windows")
    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CredentialW), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CredentialW)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi32.CredDeleteW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    return advapi32


def save_tokens(bundle: TokenBundle) -> None:
    """把令牌写进当前 Windows 用户的加密凭据库（不落明文文件）。"""
    if not CREDENTIAL_TARGET:
        raise NeedLogin("未配置中转站凭据目标")
    advapi32 = _credential_api()
    blob = json.dumps(bundle.as_dict(), separators=(",", ":")).encode("utf-8")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    credential = _CredentialW(
        Flags=0,
        Type=1,
        TargetName=CREDENTIAL_TARGET,
        Comment="中转站只读用量监控",
        LastWritten=wintypes.FILETIME(),
        CredentialBlobSize=len(blob),
        CredentialBlob=ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
        Persist=2,
        AttributeCount=0,
        Attributes=None,
        TargetAlias=None,
        UserName=USER_NAME,
    )
    if not advapi32.CredWriteW(ctypes.byref(credential), 0):
        raise ctypes.WinError(ctypes.get_last_error())


def load_tokens() -> TokenBundle | None:
    if not CREDENTIAL_TARGET:
        return None
    try:
        advapi32 = _credential_api()
    except OSError:
        return None
    pointer = ctypes.POINTER(_CredentialW)()
    if not advapi32.CredReadW(CREDENTIAL_TARGET, 1, 0, ctypes.byref(pointer)):
        return None
    try:
        raw = ctypes.string_at(
            pointer.contents.CredentialBlob, pointer.contents.CredentialBlobSize
        )
        return TokenBundle.from_dict(json.loads(raw.decode("utf-8")))
    except (ValueError, OSError):
        return None
    finally:
        advapi32.CredFree(ctypes.cast(pointer, ctypes.c_void_p))


def clear_tokens() -> None:
    if not CREDENTIAL_TARGET:
        return
    try:
        advapi32 = _credential_api()
    except OSError:
        return
    advapi32.CredDeleteW(CREDENTIAL_TARGET, 1, 0)


# ---------------------------------------------------------------- JWT / 浏览器导入


def jwt_payload(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (IndexError, ValueError, json.JSONDecodeError):
        return {}


# ---------------------------------------------------------------- 刷新链


class RelayAuth:
    """程序自己的令牌链：读凭据 → 需要时刷新 → 失效时报 NeedLogin。"""

    def __init__(self, timeout: float = 15.0) -> None:
        self._lock = threading.RLock()
        self._timeout = timeout
        self._bundle: TokenBundle | None = None
        self._last_refresh_attempt = 0.0
        self._last_error = ""

    # -- 读取 --------------------------------------------------------

    @property
    def bundle(self) -> TokenBundle | None:
        with self._lock:
            if self._bundle is None:
                self._bundle = load_tokens()
            return self._bundle

    @property
    def last_error(self) -> str:
        return self._last_error

    def status(self) -> dict[str, object]:
        bundle = self.bundle
        return {
            "logged_in": bool(bundle and bundle.access_token),
            "remaining_s": bundle.remaining if bundle else 0,
            "source": bundle.source if bundle else "",
            "error": self._last_error,
        }

    # -- 写入 --------------------------------------------------------

    def adopt(self, data: dict, source: str = "webengine") -> TokenBundle:
        """接管一份外部拿到的令牌（程序内登录 / Chrome 导入）。"""
        bundle = TokenBundle.from_dict(data)
        if bundle is None or not bundle.access_token:
            raise ValueError("登录结果里没有访问令牌")
        bundle.source = source
        bundle.saved_at = int(time.time())
        if not bundle.expires_at:
            bundle.expires_at = int(time.time()) + 86400
        with self._lock:
            save_tokens(bundle)
            self._bundle = bundle
            self._last_error = ""
        log.info(
            "接管中转站令牌（来源 %s，有效期 %.1f 小时）", source, bundle.remaining / 3600
        )
        return bundle

    # -- 刷新 --------------------------------------------------------

    def ensure(self, margin: int = REFRESH_MARGIN_S) -> TokenBundle:
        """返回可用的访问令牌；快过期就先换一对新的。"""
        if not API_BASE:
            raise NeedLogin("未配置中转站 Base URL")
        if not CREDENTIAL_TARGET:
            raise NeedLogin("未配置中转站凭据目标")
        with self._lock:
            bundle = self.bundle
            if bundle is None or not bundle.access_token:
                raise NeedLogin("尚未登录中转站")
            if not bundle.refresh_token:
                if bundle.remaining <= 60:
                    raise NeedLogin("中转站登录已过期")
                return bundle
            if bundle.remaining > margin:
                return bundle
            if time.time() - self._last_refresh_attempt < MIN_REFRESH_INTERVAL_S:
                # 刚失败过就别硬刷，手上这张还能用就先顶着
                if bundle.remaining > 120:
                    return bundle
                raise NeedLogin(self._last_error or "中转站登录已过期")
            return self._refresh_locked(bundle)

    def refresh_now(self) -> TokenBundle:
        with self._lock:
            bundle = self.bundle
            if bundle is None:
                raise NeedLogin("尚未登录中转站")
            self._last_refresh_attempt = 0.0
            return self._refresh_locked(bundle)

    def _refresh_locked(self, bundle: TokenBundle) -> TokenBundle:
        self._last_refresh_attempt = time.time()
        if not bundle.refresh_token:
            raise NeedLogin("中转站登录已过期")
        try:
            with httpx.Client(base_url=API_BASE, timeout=self._timeout) as client:
                response = client.post(
                    "/auth/refresh", json={"refresh_token": bundle.refresh_token}
                )
            if response.status_code in (400, 401, 403):
                raise NeedLogin("中转站登录已失效，需要重新登录")
            response.raise_for_status()
            payload = response.json()
            data = payload.get("data") or {}
            if payload.get("code") != 0 or not data.get("access_token"):
                raise NeedLogin("中转站刷新返回异常")
        except NeedLogin as exc:
            self._last_error = str(exc)
            log.warning("中转站刷新失败：%s", exc)
            raise
        except httpx.HTTPError as exc:
            # 网络问题不算登录失效，保留手上的令牌
            self._last_error = f"刷新请求失败：{type(exc).__name__}"
            log.warning("中转站刷新请求失败：%s", exc)
            if bundle.remaining > 120:
                return bundle
            raise NeedLogin(self._last_error) from exc

        new_bundle = TokenBundle(
            access_token=str(data["access_token"]),
            refresh_token=str(data.get("refresh_token") or bundle.refresh_token),
            expires_at=int(time.time() + int(data.get("expires_in") or 86400)),
            source=bundle.source or "refresh",
            saved_at=int(time.time()),
        )
        save_tokens(new_bundle)
        self._bundle = new_bundle
        self._last_error = ""
        log.info("中转站令牌已刷新，新有效期 %.1f 小时", new_bundle.remaining / 3600)
        return new_bundle


_shared_auth: RelayAuth | None = None
_shared_lock = threading.Lock()


def shared_auth() -> RelayAuth:
    """全局唯一的授权实例，监控线程和界面共用同一条刷新链。"""
    global _shared_auth
    with _shared_lock:
        if _shared_auth is None:
            _shared_auth = RelayAuth()
        return _shared_auth
