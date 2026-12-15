"""Resource Manager (§7) — memory inspection + admission control.

Ground truth comes from the machine itself: vm_stat pages, sysctl swap usage, and the
llama-server RSS via ps. Catalog sizes come from LM Studio's /api/v1/models endpoint; KV
cache is a documented rough proxy (kv_bytes_per_token) — never treated as precise truth.

Admission control is enforced by the Flow before every dispatch: if a stage would exceed
the hard ceiling or swap pressure appears, the task is marked blocked with numbers attached —
it is never silently loaded past the limit. Actual load/unload calls against LM Studio are
gated behind an explicit flag; this module only decides and reports.
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_KV_BYTES_PER_TOKEN = 16384   # rough proxy; ~15 GB KV+overhead at 262k ctx × parallel=4 (measured)
SWAP_TOLERANCE_MB = 10.0             # "zero swap pressure" means effectively zero, not exactly 0.00M
DEFAULT_BASE_URL = "http://127.0.0.1:1234"


class ResourceError(RuntimeError):
    pass


# ---------------------------------------------------------------- memory inspection

@dataclass(frozen=True)
class MemorySnapshot:
    pages_free: int = 0
    pages_active: int = 0
    pages_inactive: int = 0
    pages_wired_down: int = 0
    pages_purgeable: int = 0
    pages_speculative: int = 0
    swap_total_mb: float = 0.0
    swap_used_mb: float = 0.0
    physical_bytes: int = 0
    llama_rss_bytes: int | None = None

    @property
    def pages_free_gb(self) -> float:
        # macOS page size is 16384 bytes on Apple silicon; vm_stat reports in pages.
        return self.pages_free * 16384 / 1e9


def parse_vm_stat(text: str) -> dict[str, int]:
    """Parse `vm_stat` output into {page_class: count}. Pure function — testable with fixtures."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        m = re.match(r"^Pages\s+(\w[\w ]*?):\s*([0-9][0-9.]*)\.?\s*$", line.strip())
        if not m:
            continue
        name = re.sub(r"\s+", "_", m.group(1).lower())
        try:
            out[name] = int(float(m.group(2)))
        except ValueError:
            continue
    return out


def parse_swapusage(text: str) -> tuple[float, float, float]:
    """Parse `sysctl vm.swapusage` → (total_mb, used_mb, free_mb). Pure function."""
    m = re.search(r"total\s*=\s*([0-9.]+)M\s+used\s*=\s*([0-9.]+)M\s+free\s*=\s*([0-9.]+)M", text)
    if not m:
        raise ResourceError(f"cannot parse swap usage from: {text!r}")
    return float(m.group(1)), float(m.group(2)), float(m.group(3))


def _run(cmd: list[str]) -> str:
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT, timeout=30)
        return out
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ResourceError(f"command failed {cmd!r}: {exc}") from exc


def _llama_rss_bytes() -> int | None:
    """Resident memory of the llama-server process (measured truth, not catalog estimate)."""
    try:
        pids = subprocess.check_output(["pgrep", "-f", "llama-server --model"], text=True, timeout=10).split()
    except Exception:
        return None
    if not pids:
        return None
    total = 0
    for pid in pids[:1]:  # one server process; take the first match
        try:
            kb_text = subprocess.check_output(["ps", "-o", "rss=", "-p", pid], text=True, timeout=10).strip()
            total += int(kb_text) * 1024
        except Exception:
            return None
    return total or None


def collect_memory() -> MemorySnapshot:
    """Collect live memory state from the machine. Raises ResourceError on failure."""
    vm = parse_vm_stat(_run(["vm_stat"]))
    swap_total, swap_used, _swap_free = parse_swapusage(_run(["sysctl", "-n", "vm.swapusage"]))
    try:
        physical_bytes = int(_run(["sysctl", "-n", "hw.memsize"]).strip())
    except Exception:
        physical_bytes = 0
    return MemorySnapshot(
        pages_free=vm.get("free", 0),
        pages_active=vm.get("active", 0),
        pages_inactive=vm.get("inactive", 0),
        pages_wired_down=vm.get("wired_down", 0),
        pages_purgeable=vm.get("purgeable", 0),
        pages_speculative=vm.get("speculative", 0),
        swap_total_mb=swap_total,
        swap_used_mb=swap_used,
        physical_bytes=physical_bytes,
        llama_rss_bytes=_llama_rss_bytes(),
    )


# ---------------------------------------------------------------- LM Studio state

@dataclass(frozen=True)
class LoadedInstance:
    id: str
    engine: str = ""
    context_length: int | None = None


@dataclass(frozen=True)
class ModelInfo:
    key: str
    size_bytes: int
    loaded_instances: list[LoadedInstance] = field(default_factory=list)

    @property
    def is_loaded(self) -> bool:
        return bool(self.loaded_instances)


def fetch_models(base_url: str = DEFAULT_BASE_URL, timeout: float = 30.0) -> list[ModelInfo]:
    """GET /api/v1/models — catalog sizes + loaded instances (the plan's source of truth)."""
    native = base_url.rstrip("/")
    if native.endswith("/v1"):
        native = native[: -len("/v1")]
    url = f"{native}/api/v1/models"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
        raise ResourceError(f"cannot fetch LM Studio models from {url}: {exc}") from exc
    try:
        raw_models = data["models"]
    except (KeyError, TypeError) as exc:
        raise ResourceError(f"unexpected /api/v1/models response shape: {str(data)[:500]}") from exc
    out: list[ModelInfo] = []
    for m in raw_models:
        if not isinstance(m, dict) or not m.get("key"):
            continue
        instances = []
        for inst in m.get("loaded_instances") or []:
            if not isinstance(inst, dict):
                continue
            cfg = inst.get("config") or {}
            instances.append(LoadedInstance(
                id=str(inst.get("id") or m["key"]),
                engine=str(inst.get("engine") or ""),
                context_length=cfg.get("context_length") if isinstance(cfg, dict) else None,
            ))
        out.append(ModelInfo(key=str(m["key"]), size_bytes=int(m.get("size_bytes") or 0), loaded_instances=instances))
    return out


def unload_model(base_url: str, instance_id: str, timeout: float = 30.0) -> dict:
    """Unload a loaded model instance via LM Studio's native API — best-effort by design.

    POST /api/v1/models/unload with {"instance_id": ...} (native root, not the OpenAI-compat base).
    Raises ResourceError on any failure; callers decide whether to block or note and continue.
    """
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ResourceError(f"instance_id must be a non-empty string, got {instance_id!r}")
    native = base_url.rstrip("/")
    if native.endswith("/v1"):
        native = native[: -len("/v1")]
    url = f"{native}/api/v1/models/unload"
    data = json.dumps({"instance_id": instance_id.strip()}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
        raise ResourceError(f"cannot unload model instance {instance_id!r} from LM Studio at {url}: {exc}") from exc
    except TimeoutError as exc:
        raise ResourceError(f"timed out after {timeout}s waiting to unload model instance {instance_id!r}") from exc
    return body if isinstance(body, dict) else {}


def load_model(base_url: str, model_key: str, context_length: int, timeout: float = 120.0) -> dict:
    """Load a model via LM Studio's native API — explicit loading, not lazy.

    POST /api/v1/models/load with {"model": ..., "context_length": ...} (native root,
    not the OpenAI-compat base). Raises ResourceError on any failure.
    """
    if not isinstance(model_key, str) or not model_key.strip():
        raise ResourceError(f"model_key must be a non-empty string, got {model_key!r}")
    if not isinstance(context_length, int) or isinstance(context_length, bool) or context_length < 1024:
        raise ResourceError(f"context_length must be an int >= 1024, got {context_length!r}")
    native = base_url.rstrip("/")
    if native.endswith("/v1"):
        native = native[: -len("/v1")]
    url = f"{native}/api/v1/models/load"
    data = json.dumps({"model": model_key.strip(), "context_length": context_length}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
        raise ResourceError(f"cannot load model {model_key!r} from LM Studio at {url}: {exc}") from exc
    except TimeoutError as exc:
        raise ResourceError(f"timed out after {timeout}s waiting to load model {model_key!r}") from exc
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------- admission control (pure)

def estimate_kv_cache(context_length: int, kv_bytes_per_token: int = DEFAULT_KV_BYTES_PER_TOKEN) -> int:
    """Rough KV-cache proxy — documented as approximate, never precise truth."""
    if context_length < 0 or kv_bytes_per_token <= 0:
        raise ResourceError(f"invalid estimate inputs (context={context_length}, bytes/token={kv_bytes_per_token})")
    return int(context_length * kv_bytes_per_token)


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    footprint_gb: float = 0.0
    ceiling_gb: float = 120.0
    swap_used_mb: float = 0.0
    loaded_count: int = 0
    max_loaded: int = 2
    kv_estimate_gb: float = 0.0

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "footprint_gb": round(self.footprint_gb, 2),
            "ceiling_gb": self.ceiling_gb,
            "swap_used_mb": self.swap_used_mb,
            "loaded_count": self.loaded_count,
            "max_loaded": self.max_loaded,
            "kv_estimate_gb": round(self.kv_estimate_gb, 2),
        }


def check_admission(
    *,
    snapshot: MemorySnapshot | None,
    resident_models: list[ModelInfo],
    requested_model: str,
    context_length: int,
    ceiling_gb: float = 120.0,
    max_loaded: int = 2,
    kv_bytes_per_token: int = DEFAULT_KV_BYTES_PER_TOKEN,
    swap_tolerance_mb: float = SWAP_TOLERANCE_MB,
) -> AdmissionDecision:
    """Decide whether a stage may dispatch. Pure function — no I/O, fully testable.

    resident_models: models currently loaded (from fetch_models) plus the requested model if it is not already loaded.
    footprint = sum of catalog sizes + KV estimate for each instance's context length.
    """
    reasons: list[str] = []
    kv_total = 0
    resident_keys: set[str] = set()
    size_total = 0
    loaded_count = 0

    for m in resident_models:
        if m.key in resident_keys:
            continue
        resident_keys.add(m.key)
        size_total += m.size_bytes
        loaded_count += 1
        for inst in m.loaded_instances:
            ctx = inst.context_length or context_length
            kv_total += estimate_kv_cache(ctx, kv_bytes_per_token)
        if not m.loaded_instances and m.key == requested_model:
            # newly-loaded model: KV for the stage's configured context length
            kv_total += estimate_kv_cache(context_length, kv_bytes_per_token)

    footprint = size_total + kv_total
    ceiling_bytes = ceiling_gb * 1e9
    if footprint > ceiling_bytes:
        reasons.append(f"estimated resident memory {footprint / 1e9:.1f} GB exceeds hard ceiling {ceiling_gb:.0f} GB")

    swap_used = snapshot.swap_used_mb if snapshot else 0.0
    tolerance = max(swap_tolerance_mb, SWAP_TOLERANCE_MB)
    if snapshot is not None and swap_used > tolerance:
        reasons.append(f"swap pressure detected ({swap_used:.2f} MB used) — guardrail tolerance is {tolerance:.0f} MB")

    if loaded_count > max_loaded:
        reasons.append(f"would load {loaded_count} models simultaneously, cap is {max_loaded} (one director + one worker)")

    return AdmissionDecision(
        allowed=not reasons,
        reasons=reasons,
        footprint_gb=footprint / 1e9,
        ceiling_gb=ceiling_gb,
        swap_used_mb=swap_used,
        loaded_count=loaded_count,
        max_loaded=max_loaded,
        kv_estimate_gb=kv_total / 1e9,
    )


def find_idle_models(last_used: dict[str, float], loaded_keys: list[str], idle_minutes: int, now: float) -> list[str]:
    """Pure decision: which loaded models have been unused for > idle_minutes.

    last_used maps model key → epoch seconds of its most recent stage dispatch. Models with no
    recorded usage are treated as never-used (eligible) — the Flow records usage per dispatch.
    """
    threshold = now - idle_minutes * 60
    return [k for k in loaded_keys if last_used.get(k, 0.0) < threshold]
