"""LM Studio preflight check (§10) — ping the server before any stage dispatches.

The Flow refuses to start stages without LM Studio reachable; this module is the shared
check used by the web app, the CLI serve command, and the health endpoint. Auto-start is a
best-effort macOS convenience (`open -a "LM Studio"`) — it never crashes the caller and its
result is reported honestly as `auto_started: true/false` with whatever error occurred.
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.request
import urllib.error
from typing import Any, Callable

DEFAULT_BASE_URL = "http://127.0.0.1:1234"


def check_lmstudio(base_url: str = DEFAULT_BASE_URL, timeout: float = 5.0) -> dict[str, Any]:
    """Ping LM Studio's OpenAI-compatible /v1/models endpoint. Never raises."""
    url = f"{base_url.rstrip('/')}/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        models = data.get("data") if isinstance(data, dict) else None
        count = len(models) if isinstance(models, list) else 0
        return {"reachable": True, "url": url, "models_count": count, "error": None}
    except (OSError, json.JSONDecodeError, TimeoutError) as exc:  # URLError/HTTPError are OSErrors; never raise
        return {"reachable": False, "url": url, "models_count": 0, "error": str(exc)}


def auto_start_lmstudio(base_url: str = DEFAULT_BASE_URL, timeout: float = 5.0, wait_seconds: float = 8.0, sleep_fn: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Best-effort launch of LM Studio on macOS (`open -a "LM Studio"`), then re-check once.

    Returns a status dict; never raises. `auto_started` is True only if the process was launched
    and the server became reachable within wait_seconds — otherwise False with an honest error.
    The re-check targets the same base_url that was unreachable, not the default host.
    """
    try:
        subprocess.run(["open", "-a", "LM Studio"], capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {"auto_started": False, "reachable": False, "error": f"could not launch LM Studio: {exc}"}
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        status = check_lmstudio(base_url=base_url, timeout=2.0)
        if status["reachable"]:
            return {"auto_started": True, "reachable": True, "models_count": status["models_count"], "error": None}
        sleep_fn(1.0)
    return {"auto_started": False, "reachable": False, "error": f"LM Studio did not become reachable within {wait_seconds:.0f}s after launch attempt"}


def ensure_lmstudio(base_url: str = DEFAULT_BASE_URL, timeout: float = 5.0, auto_start: bool = True) -> dict[str, Any]:
    """Check reachability; if unreachable and auto_start is on, try to launch LM Studio once."""
    status = check_lmstudio(base_url=base_url, timeout=timeout)
    if status["reachable"] or not auto_start:
        return {**status, "auto_started": False}
    started = auto_start_lmstudio(base_url=base_url)
    if started.get("reachable"):
        return {"reachable": True, "url": status["url"], "models_count": started.get("models_count", 0), "error": None, "auto_started": True}
    return {**status, "auto_started": False, "error": started.get("error") or status["error"]}
