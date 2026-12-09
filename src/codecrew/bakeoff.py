"""Model bake-off harness — measure model reliability empirically, early and continuously.

AutoDnD's biggest lesson: model reliability varies wildly by role and changes as models
update (Bonsai produced zero text; NemoMix hallucinated equipment; glm-4.7-flash was the
only grounded one). This harness makes that a measurement, not a vibe: run N prompts per
candidate model per role, score each response (grounded / empty / parse_error / latency),
and write a report. Run it in week one and after any model swap.

Scoring is mechanical:
- empty        — response had no final content (the glm-4.7-flash failure mode)
- parse_error  — response was not valid JSON when a JSON object was required
- schema_fail  — JSON parsed but failed strict validation for the role
- grounded     — response passed schema validation AND (for reviewer roles) quotes checked
- latency      — wall-clock seconds per call
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .schemas import SchemaError, DirectorAction, WorkerResult, ReviewVerdict, parse_json_object


@dataclass
class BakeResult:
    model: str
    role: str
    prompt: str
    ok: bool
    failure: str = ""        # empty | parse_error | schema_fail | transport | timeout
    latency_s: float = 0.0
    tokens: int = 0
    detail: str = ""


@dataclass
class BakeReport:
    results: list[BakeResult] = field(default_factory=list)

    def by_model(self) -> dict[str, list[BakeResult]]:
        out: dict[str, list[BakeResult]] = {}
        for r in self.results:
            out.setdefault(r.model, []).append(r)
        return out

    def summary(self) -> list[dict]:
        rows = []
        for model, results in sorted(self.by_model().items()):
            total = len(results)
            ok = sum(1 for r in results if r.ok)
            failures: dict[str, int] = {}
            for r in results:
                if not r.ok:
                    failures[r.failure or "unknown"] = failures.get(r.failure or "unknown", 0) + 1
            latencies = sorted(r.latency_s for r in results)
            rows.append({
                "model": model,
                "calls": total,
                "ok": ok,
                "ok_rate": ok / total if total else 0.0,
                "failures": failures,
                "mean_latency_s": sum(latencies) / len(latencies) if latencies else 0.0,
                "p95_latency_s": latencies[int(0.95 * (len(latencies) - 1))] if latencies else 0.0,
                "total_tokens": sum(r.tokens for r in results),
            })
        return rows

    def to_markdown(self) -> str:
        lines = ["# Model bake-off report", ""]
        lines.append("| model | calls | ok | ok rate | failures | mean latency | p95 latency | tokens |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for row in self.summary():
            fail_str = ", ".join(f"{k}×{v}" for k, v in sorted(row["failures"].items())) or "—"
            lines.append(
                f"| {row['model']} | {row['calls']} | {row['ok']} | {row['ok_rate']:.0%} | "
                f"{fail_str} | {row['mean_latency_s']:.1f}s | {row['p95_latency_s']:.1f}s | {row['total_tokens']} |"
            )
        lines.append("")
        return "\n".join(lines)


# per-role validators: what does a "good" response look like for each role?
ROLE_VALIDATORS: dict[str, Callable[[str], object]] = {
    "director": lambda text: DirectorAction.from_dict(parse_json_object(text)),
    "worker": lambda text: WorkerResult.from_dict(parse_json_object(text)),
    "reviewer": lambda text: ReviewVerdict.from_dict(parse_json_object(text)),
}


def classify_response(text: str, role: str, *, require_json: bool = True) -> tuple[bool, str, str]:
    """Mechanically score one response. Returns (ok, failure_kind, detail)."""
    if not isinstance(text, str) or not text.strip():
        return False, "empty", "no final content returned"
    if not require_json:
        return True, "", text[:200]
    try:
        data = parse_json_object(text)
    except SchemaError as exc:
        return False, "parse_error", str(exc)[:300]
    validator = ROLE_VALIDATORS.get(role)
    if validator is None:
        return True, "", ""
    try:
        validator(text)
    except SchemaError as exc:
        return False, "schema_fail", str(exc)[:300]
    return True, "", ""


def run_bakeoff(
    call_model: Callable[[str, str, str], tuple[str, int]],
    models: list[str],
    prompts: list[tuple[str, str]],  # (role, prompt)
    *,
    system: str = "",
) -> BakeReport:
    """Run every (model × prompt) combination. call_model(model, system, user) -> (content, tokens).

    Transport failures are recorded as failures, never raised — the report is the product.
    """
    report = BakeReport()
    for model in models:
        for role, prompt in prompts:
            started = time.monotonic()
            try:
                content, tokens = call_model(model, system, prompt)
                latency = time.monotonic() - started
                ok, failure, detail = classify_response(content, role)
                report.results.append(BakeResult(model=model, role=role, prompt=prompt[:200],
                                                 ok=ok, failure=failure, latency_s=latency,
                                                 tokens=tokens, detail=detail))
            except Exception as exc:  # ClientError, timeouts, etc.
                latency = time.monotonic() - started
                report.results.append(BakeResult(model=model, role=role, prompt=prompt[:200],
                                                 ok=False, failure="transport", latency_s=latency,
                                                 tokens=0, detail=f"{type(exc).__name__}: {exc}"[:300]))
    return report


def write_report(report: BakeReport, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.to_markdown(), encoding="utf-8")
    json_path = path.with_suffix(".json")
    json_path.write_text(json.dumps([r.__dict__ for r in report.results], indent=2), encoding="utf-8")
    return path