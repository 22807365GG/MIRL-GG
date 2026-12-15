"""Configuration loading + validation.

Design rules encoded here:
  * Secrets never live in the config file. Only env-var *names*.
  * `free_only` defaults to True and cannot be silently flipped by a provider.
  * Every budget/quota number has a conservative default.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .util import deep_merge, read_json, register_secret

DEFAULTS: dict[str, Any] = {
    "version": 1,
    "policy": {
        # Master switch. If False, MIRL refuses to start (paid routing is not implemented).
        "free_only": True,
        # Zero-priced models whose id lacks the ":free" suffix are UNKNOWN, not free.
        "require_free_suffix": True,
        # Never allow a model whose pricing cannot be parsed/verified.
        "allow_unknown_pricing": False,
        # Hard ceiling on money. Anything > 0 must be an explicit human decision.
        "max_spend_usd": 0.0,
        # Local inference is free but slow; it is always an eligible provider.
        "allow_local": True,
    },
    "providers": {
        "ollama": {
            "enabled": True,
            "base_url": "http://127.0.0.1:11436",
            "request_timeout_s": 180,
            "num_ctx": 4096,
            "keep_alive": "5m",
            "hide_models": [],
        },
        "openrouter": {
            "enabled": True,
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_env": "OPENROUTER_API_KEY",
            "request_timeout_s": 90,
            "daily_request_budget": 40,
            "per_minute": 4,
            "verify_endpoints": True,
            "min_endpoint_uptime_pct": 0.0,
            "http_referer": "https://localhost/mirl",
            "app_title": "MIRL",
        },
    },
    "quota": {
        # Fraction of each provider's daily budget kept for live routing, so that
        # benchmarking can never starve the router. Bench allowance = budget*(1-ratio).
        "route_reserve_ratio": 0.6,
        "max_bench_requests_per_day": 16,
    },
    "bench": {
        "repeats": 2,
        "temperature": 0.0,
        "seed": 42,
        "max_tokens": 320,
        "max_models_per_run": 5,
        "min_samples_for_rank": 2,
        "request_spacing_s": 1.5,
        "timeout_s": 120,
    },
    "health": {
        "fail_threshold": 2,
        "cooldown_s": 300,
        "ewma_alpha": 0.35,
        "endpoint_stale_s": 21600,   # 6h - /endpoints telemetry is free to poll
        "min_uptime_pct": 0.0,
    },
    "routing": {
        "exploration_bonus": 0.12,
        "weight_quality": 0.55,
        "weight_reliability": 0.30,
        "weight_latency": 0.15,
        "latency_reference_ms": 15000,
        "local_quality_prior": 0.35,
        "local_last": True,
        "max_attempts": 4,
        "max_retry_delay_s": 20,
        "min_context_headroom": 512,
    },
    "proxy": {
        "host": "127.0.0.1",
        "port": 11435,
        "token_env": "MIRL_LOCAL_TOKEN",
        "aliases": ["mirl:auto", "mirl:reasoning", "mirl:code_python",
                    "mirl:code_powershell", "mirl:debug", "mirl:long_context",
                    "mirl:tool_calling", "mirl:instruction_following"],
    },
    "logging": {"level": "INFO", "audit_max_bytes": 8_000_000, "keep_log_days": 30},
}


class Config:
    def __init__(self, data: dict[str, Any], home: Path):
        self.data = data
        self.home = Path(home)

    # ---- convenience accessors ------------------------------------------- #
    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def provider(self, name: str) -> dict[str, Any]:
        return dict(self.get(f"providers.{name}", {}) or {})

    # ---- paths ------------------------------------------------------------ #
    @property
    def db_path(self) -> Path:
        return self.home / "mirl.db"

    @property
    def config_path(self) -> Path:
        return self.home / "config.json"

    @property
    def audit_path(self) -> Path:
        return self.home / "logs" / "audit.jsonl"

    @property
    def log_path(self) -> Path:
        return self.home / "logs" / "mirl.log"

    @property
    def reports_dir(self) -> Path:
        return self.home / "reports"

    @property
    def raw_dir(self) -> Path:
        return self.home / "raw"

    @property
    def backups_dir(self) -> Path:
        return self.home / "backups"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    def api_key(self, provider: str) -> str | None:
        """Read a provider key from the environment only. Never from the config."""
        spec = self.provider(provider)
        env_name = spec.get("api_key_env")
        if not env_name:
            return None
        val = os.environ.get(env_name)
        if val:
            register_secret(val)
        return val

    def redacted(self) -> dict[str, Any]:
        """Config snapshot safe for logs/audit: key *names* only."""
        out = deep_merge({}, self.data)
        for name, spec in (out.get("providers") or {}).items():
            if isinstance(spec, dict) and "api_key_env" in spec:
                spec["api_key_present"] = bool(os.environ.get(spec["api_key_env"]))
                spec["api_key_env"] = spec["api_key_env"]
        return out


def default_home() -> Path:
    env = os.environ.get("MIRL_HOME")
    if env:
        return Path(env)
    return Path.cwd() / "var"


def load_config(home: Path | None = None, path: Path | None = None) -> Config:
    home = Path(home) if home else default_home()
    cfg_path = Path(path) if path else home / "config.json"
    stored = read_json(cfg_path, {}) or {}
    merged = deep_merge(DEFAULTS, stored)
    _validate(merged)
    return Config(merged, home)


def _validate(cfg: dict[str, Any]) -> None:
    if not cfg.get("policy", {}).get("free_only", True):
        raise SystemExit(
            "Refusing to start: policy.free_only is false. MIRL has no paid routing path; "
            "use a different tool if you need paid inference."
        )
    max_spend = float(cfg["policy"].get("max_spend_usd", 0.0))
    if max_spend > 0:
        raise SystemExit(
            f"Refusing to start: policy.max_spend_usd={max_spend} > 0. "
            "This build only routes $0 models."
        )
    for name, spec in cfg.get("providers", {}).items():
        if "api_key" in spec:
            raise SystemExit(
                f"Refusing to start: providers.{name}.api_key is set inline. "
                "Use api_key_env and an environment variable instead."
            )
    if cfg["quota"]["route_reserve_ratio"] > 1 or cfg["quota"]["route_reserve_ratio"] < 0:
        raise SystemExit("quota.route_reserve_ratio must be within [0, 1].")
