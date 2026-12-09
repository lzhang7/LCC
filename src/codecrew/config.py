"""Config loader for role assignments + resource policy + learning bounds + autonomy/budgets.

Strict validation mirrors AutoDnD's state pattern: malformed config raises ConfigError
instead of being silently accepted or partially applied.

CodeCrewAgent additions over CodeHost:
- budgets: daily token/wall-clock governor for unattended operation.
- tiers: per-repo autonomy tiers (observe → suggest → act_on_branch → act_and_merge).
  Trust is earned gradually; the default tier is conservative.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONTEXT_LENGTH = 32768
DEFAULT_MAX_TOKENS = 2000

# Autonomy tiers, ordered from most to least autonomous. A repo's tier decides what
# CodeCrewAgent may do without a human trigger:
#   observe          — watch and log only; never create tasks
#   suggest          — draft candidate tasks into the inbox for human approval
#   act_on_branch    — run tasks autonomously in a worktree; human reviews/merges
#   act_and_merge    — additionally allowed to merge a passing branch locally (never push)
TIER_ORDER = ("act_and_merge", "act_on_branch", "suggest", "observe")


class ConfigError(ValueError):
    """Raised when the config file is missing, unreadable, or malformed."""


@dataclass(frozen=True)
class RoleConfig:
    model: str
    context_length: int = DEFAULT_CONTEXT_LENGTH
    max_tokens: int = DEFAULT_MAX_TOKENS


@dataclass(frozen=True)
class ResourcePolicy:
    hard_memory_ceiling_gb: float = 120.0   # of 128 GB physical — never load past this
    zero_swap_pressure: bool = True
    swap_used_tolerance_mb: float = 0.0     # macOS swap is sticky (lagging indicator); allow residual swap up to this bound
    max_loaded_models: int = 2              # one director + one worker
    idle_eviction_minutes: int = 10
    auto_unload_between_stages: bool = False
    kv_bytes_per_token: int = 16384         # rough KV-cache proxy — never precise truth


@dataclass(frozen=True)
class LearningBounds:
    enabled: bool = True                    # always on — tighten bounds, don't disable
    min_pass_rate_threshold: float = 0.50   # below this, propose an alternative model
    max_fix_iterations: int = 3


@dataclass(frozen=True)
class BudgetPolicy:
    daily_token_budget: int = 2_000_000     # total completion+reasoning tokens per UTC day
    daily_wall_clock_seconds: int = 6 * 3600
    max_task_wall_clock_seconds: int = 30 * 60
    max_loops_per_task: int = 12            # director action-loop iterations per task
    max_task_token_budget: int = 200_000   # director-loop tokens per single task (was conflated with the daily budget — a dead gate)


@dataclass(frozen=True)
class TierPolicy:
    default_tier: str = "suggest"

    def __post_init__(self) -> None:
        if self.default_tier not in TIER_ORDER:
            raise ConfigError(f"tiers.default_tier must be one of {TIER_ORDER}, got {self.default_tier!r}")


@dataclass(frozen=True)
class AppConfig:
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    resource: ResourcePolicy = field(default_factory=ResourcePolicy)
    learning: LearningBounds = field(default_factory=LearningBounds)
    budgets: BudgetPolicy = field(default_factory=BudgetPolicy)
    tiers: TierPolicy = field(default_factory=TierPolicy)

    def role(self, name: str) -> RoleConfig:
        try:
            return self.roles[name]
        except KeyError as exc:
            raise ConfigError(f"no role named {name!r} in config (have: {sorted(self.roles)})") from exc

    def role_for_model(self, model: str) -> RoleConfig:
        """Find the role assigned to a model id (used for per-model max_tokens in the CLI)."""
        for role_cfg in self.roles.values():
            if role_cfg.model == model:
                return role_cfg
        raise ConfigError(f"no role in config uses model {model!r}")


def _require_mapping(data: Any, where: str) -> dict:
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a mapping, got {type(data).__name__}")
    return data


def _parse_positive_int(raw: Any, where: str, *, minimum: int = 1) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < minimum:
        raise ConfigError(f"{where} must be an integer >= {minimum}, got {raw!r}")
    return raw


def _parse_role(name: str, raw: Any) -> RoleConfig:
    where = f"roles.{name}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping, got {type(raw).__name__}")
    model = raw.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError(f"{where}.model must be a non-empty string, got {model!r}")
    context_length = _parse_positive_int(raw.get("context_length", DEFAULT_CONTEXT_LENGTH), f"{where}.context_length", minimum=1024)
    max_tokens = _parse_positive_int(raw.get("max_tokens", DEFAULT_MAX_TOKENS), f"{where}.max_tokens")
    return RoleConfig(model=model.strip(), context_length=context_length, max_tokens=max_tokens)


def _parse_resource(raw: Any) -> ResourcePolicy:
    if raw is None:
        return ResourcePolicy()
    data = _require_mapping(raw, "resource")
    ceiling = data.get("hard_memory_ceiling_gb", 120.0)
    if not isinstance(ceiling, (int, float)) or isinstance(ceiling, bool) or ceiling <= 0:
        raise ConfigError(f"resource.hard_memory_ceiling_gb must be a positive number, got {ceiling!r}")
    return ResourcePolicy(
        hard_memory_ceiling_gb=float(ceiling),
        zero_swap_pressure=bool(data.get("zero_swap_pressure", True)),
        swap_used_tolerance_mb=float(data.get("swap_used_tolerance_mb", 0.0)),
        max_loaded_models=_parse_positive_int(data.get("max_loaded_models", 2), "resource.max_loaded_models"),
        idle_eviction_minutes=_parse_positive_int(data.get("idle_eviction_minutes", 10), "resource.idle_eviction_minutes", minimum=0),
        auto_unload_between_stages=bool(data.get("auto_unload_between_stages", False)),
        kv_bytes_per_token=_parse_positive_int(data.get("kv_bytes_per_token", 16384), "resource.kv_bytes_per_token"),
    )


def _parse_learning(raw: Any) -> LearningBounds:
    if raw is None:
        return LearningBounds()
    data = _require_mapping(raw, "learning")
    threshold = data.get("min_pass_rate_threshold", 0.50)
    if not isinstance(threshold, (int, float)) or isinstance(threshold, bool) or not (0.0 <= threshold <= 1.0):
        raise ConfigError(f"learning.min_pass_rate_threshold must be a number in [0, 1], got {threshold!r}")
    return LearningBounds(
        enabled=bool(data.get("enabled", True)),
        min_pass_rate_threshold=float(threshold),
        max_fix_iterations=_parse_positive_int(data.get("max_fix_iterations", 3), "learning.max_fix_iterations"),
    )


def _parse_budgets(raw: Any) -> BudgetPolicy:
    if raw is None:
        return BudgetPolicy()
    data = _require_mapping(raw, "budgets")
    return BudgetPolicy(
        daily_token_budget=_parse_positive_int(data.get("daily_token_budget", 2_000_000), "budgets.daily_token_budget"),
        daily_wall_clock_seconds=_parse_positive_int(data.get("daily_wall_clock_seconds", 6 * 3600), "budgets.daily_wall_clock_seconds"),
        max_task_wall_clock_seconds=_parse_positive_int(data.get("max_task_wall_clock_seconds", 30 * 60), "budgets.max_task_wall_clock_seconds"),
        max_loops_per_task=_parse_positive_int(data.get("max_loops_per_task", 12), "budgets.max_loops_per_task"),
        max_task_token_budget=_parse_positive_int(data.get("max_task_token_budget", 200_000), "budgets.max_task_token_budget"),
    )


def _parse_tiers(raw: Any) -> TierPolicy:
    if raw is None:
        return TierPolicy()
    data = _require_mapping(raw, "tiers")
    tier = data.get("default_tier", "suggest")
    if not isinstance(tier, str) or tier not in TIER_ORDER:
        raise ConfigError(f"tiers.default_tier must be one of {TIER_ORDER}, got {tier!r}")
    return TierPolicy(default_tier=tier)


def load_config(path: str | Path) -> AppConfig:
    """Load and validate config/models.yaml. Raises ConfigError on any problem."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file is not valid YAML ({path}): {exc}") from exc
    data = _require_mapping(raw, "config")
    roles_raw = data.get("roles")
    if not isinstance(roles_raw, dict) or not roles_raw:
        raise ConfigError("config must define a non-empty 'roles' mapping")
    roles = {str(name): _parse_role(str(name), r) for name, r in roles_raw.items()}
    return AppConfig(
        roles=roles,
        resource=_parse_resource(data.get("resource")),
        learning=_parse_learning(data.get("learning")),
        budgets=_parse_budgets(data.get("budgets")),
        tiers=_parse_tiers(data.get("tiers")),
    )