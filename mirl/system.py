"""Composition root: wires config -> registry -> adapters -> governance -> router.

One place where the object graph is built. Nothing here reaches the network at import.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .audit import AuditLog
from .config import Config, load_config
from .discovery import Discovery
from .failover import Executor
from .health import HealthMonitor
from .providers import build_adapters
from .quota import QuotaGovernor
from .registry import Registry
from .router import Router


class System:
    def __init__(self, cfg: Config, *, adapters: dict[str, Any] | None = None):
        self.cfg = cfg
        self.audit = AuditLog(cfg.audit_path, max_bytes=int(cfg.get("logging.audit_max_bytes", 8_000_000)))
        self.registry = Registry(cfg.db_path)
        self.adapters = adapters if adapters is not None else build_adapters(cfg)
        openrouter = self.adapters.get("openrouter")
        remote_status = getattr(openrouter, "key_status", None)
        self.quota = QuotaGovernor(cfg, self.registry, self.audit, remote_status=remote_status)
        self.health = HealthMonitor(cfg, self.registry, self.audit, self.adapters, quota=self.quota)
        self.router = Router(cfg, self.registry, self.audit, health=self.health,
                             quota=self.quota, adapters=self.adapters)
        self.executor = Executor(cfg, self.router, self.adapters, self.audit,
                                 health=self.health, quota=self.quota)
        self.discovery = Discovery(cfg, self.registry, self.audit, adapters=self.adapters)

    # ---- convenience -------------------------------------------------- #
    def close(self) -> None:
        self.registry.close()

    def bench_runner(self):
        from .bench.runner import BenchRunner
        return BenchRunner(self.cfg, self.registry, self.audit, self.adapters, self.quota)

    def status(self) -> dict:
        return {
            "home": str(self.cfg.home),
            "counts": self.registry.counts(),
            "quota": self.quota.status(list(self.adapters.keys())),
            "last_discovery": self.registry.kv_get("last_discovery"),
            "adapters": list(self.adapters.keys()),
            "policy": self.cfg.get("policy"),
        }

    def recover(self) -> dict:
        """Called on every start. Repairs half-finished state left by a crash."""
        notes: list[str] = []
        # 1. Clear stale cooldowns that reference models which are no longer active.
        active = {m["pk"] for m in self.registry.models(active_only=True)}
        for m in self.registry.models(active_only=False):
            if m["pk"] not in active:
                self.registry.update_state(m["pk"], consecutive_fail=0, cooldown_until=0)
                notes.append(f"reset state for inactive {m['pk']}")
        # 2. If the registry is empty, that is a fresh install, not a crash.
        if not self.registry.models(active_only=False):
            notes.append("registry empty: run `discover` to populate")
        # 3. Sanity: quota ledger for today must exist for metered providers.
        for name in self.adapters:
            if name != "ollama":
                self.registry.quota_consume(name, 0)
        self.audit.write("recover", notes=notes)
        return {"notes": notes, "counts": self.registry.counts()}


def build_system(home: str | Path | None = None, cfg_path: str | Path | None = None,
                 *, adapters: dict[str, Any] | None = None) -> System:
    cfg = load_config(Path(home) if home else None, Path(cfg_path) if cfg_path else None)
    return System(cfg, adapters=adapters)
