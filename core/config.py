"""Desktop companion configuration: thread-safe, atomic, corrupt-file backup."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

APP_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "AgentPulse"
CONFIG_PATH = APP_DIR / "config.json"


def _ensure_dir() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)


_lock = threading.RLock()

DEFAULT_AGENTS: list[dict[str, Any]] = [
    {
        "id": "codex",
        "name": "Codex",
        "process_names": [
            "codex.exe",
            "chatgpt.exe",
            "codex-computer-use-swift.exe",
            "codex-windows-sandbox-service.exe",
        ],
        "cmdline_keywords": ["@openai/codex", "\\codex\\", "openai.codex"],
        "color": "#22c55e",
        "enabled": True,
    },
    {
        "id": "mimo",
        "name": "MiMo",
        "process_names": ["xiaomi mimo.exe", "mimo.exe", "mimo-desktop.exe", "mimocode.exe"],
        "cmdline_keywords": ["xiaomi mimo", "mimocode", "mimo-desktop"],
        "color": "#38bdf8",
        "enabled": True,
    },
    {
        "id": "deepseek-harness",
        "name": "DeepSeek Harness",
        "process_names": ["deepseek harness.exe"],
        "cmdline_keywords": ["dsh-desktop", "deepseek harness", "\\dsh\\"],
        "color": "#a78bfa",
        "enabled": True,
    },
    {
        "id": "workbuddy",
        "name": "WorkBuddy",
        "process_names": ["workbuddy.exe"],
        "cmdline_keywords": ["\\workbuddy\\", ".workbuddy"],
        "color": "#f59e0b",
        "enabled": True,
    },
]

DEFAULT_CONFIG: dict[str, Any] = {
    "window": {
        "x": 40,
        "y": 40,
        "compact": False,
        "always_on_top": True,
        "opacity": 0.92,
        "theme": "dark",
        "refresh_ms": 500,
        "hide_offline_agents": False,
    },
    "features": {"dsh_panel": True, "usage_rotation": True},
    "relay": {
        "enabled": False,
        "label": "Relay",
        "poll_ms": 30000,
        "base_url": "",
        "credential_target": "",
    },
    "usage": {"rotation_ms": 5000},
    "temperature": {
        "mode": "auto",
        "poll_ms": 1000,
        "auto_start_hwinfo": True,
        "hwinfo_path": "",
    },
    "dsh": {
        "enabled": True,
        "sessions_dir": "~/.dsh/sessions",
        "cache_dir": "~/.dsh/storages/session_projcache/sessions",
        "recent_tasks": 3,
        "mask_task_titles": True,
        "billing_source": "dsh-account",
        "billing_poll_ms": 60000,
        "currency": "CNY",
        "pricing": {
            "deepseek-account/deepseek-flash": {"input": 2.0, "cache_read": 0.2, "output": 3.0},
        },
    },
    "agents": DEFAULT_AGENTS,
}

_MERGE_SECTIONS = ("window", "features", "relay", "usage", "temperature", "dsh")


def _defaults() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONFIG)


def _merge(base: dict[str, Any], user: Any) -> dict[str, Any]:
    out = copy.deepcopy(base)
    if not isinstance(user, dict):
        return out
    for key, value in user.items():
        if key in _MERGE_SECTIONS and isinstance(value, dict):
            out[key] = _merge(out.get(key, {}), value)
        elif key == "agents" and isinstance(value, list):
            out[key] = value
        else:
            out[key] = value
    return out


def _backup_corrupt(reason: str) -> None:
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = CONFIG_PATH.with_name(f"config.bad-{stamp}.json")
        CONFIG_PATH.replace(target)
        print(f"[config] 配置解析失败（{reason}），已备份为 {target.name}，使用默认配置。")
    except Exception:
        pass


def load_config() -> dict[str, Any]:
    with _lock:
        _ensure_dir()
        if not CONFIG_PATH.exists():
            cfg = _defaults()
            save_config(cfg)
            return cfg
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("配置根节点不是对象")
        except Exception as exc:
            _backup_corrupt(type(exc).__name__)
            return _defaults()

        merged = _merge(_defaults(), data)
        if not isinstance(merged.get("agents"), list):
            merged["agents"] = copy.deepcopy(DEFAULT_AGENTS)
        return merged


def save_config(cfg: dict[str, Any]) -> bool:
    with _lock:
        _ensure_dir()
        try:
            payload = json.dumps(cfg, ensure_ascii=False, indent=2)
            fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(APP_DIR))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, CONFIG_PATH)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return True
        except Exception:
            return False
