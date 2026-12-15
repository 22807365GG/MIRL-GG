"""Routing policy: task -> ordered candidate chain.

The router is a *filter first, then sort* pipeline:
  hard filters (eligibility, capability, context, quota, health)
  -> utility ordering (quality with shrinkage, reliability, latency, UCB)
  -> local model pinned last (fallback only, unless local_only)
Every exclusion is recorded with a machine-readable reason, so "why did it pick that
model" is answerable from the audit log rather than the maintainer's memory.
"""
from __future__ import annotations

from typing import Any

from .audit import AuditLog
from .bench.score import compute as compute_scores
from .classify import classify
from .config import Config
from .registry import Registry

LOCAL_PROVIDER = "ollama"


class Router:
    def __init__(self, cfg: Config, registry: Registry, audit: AuditLog,
                 health: Any = None, quota: Any = None, adapters: dict[str, Any] | None = None):
        self.cfg = cfg
        self.registry = registry
        self.audit = audit
        self.health = health
        self.quota = quota
        self.adapters = adapters or {}

    # ------------------------------------------------------------------ #
    def plan(self, messages: list[dict] | str, *, force_class: str | None = None,
             local_only: bool = False, needs_tools: bool | None = None,
             min_context: int | None = None, explain: bool = True) -> dict:
        cls = classify(messages)
        task_class = force_class or cls["task_class"]
        min_ctx = int(min_context if min_context is not None else cls["min_context"])
        need_tools = bool(cls["needs_tools"] if needs_tools is None else needs_tools)
        headroom = int(self.cfg.get("routing.min_context_headroom", 512))
        max_attempts = int(self.cfg.get("routing.max_attempts", 4))
        local_last = bool(self.cfg.get("routing.local_last", True))

        # include ineligible rows so that exclusions are explicit and auditable
        rows = compute_scores(self.registry, self.cfg, task_class=task_class, only_eligible=False)
        excluded: list[dict] = []
        candidates: list[dict] = []

        for row in rows:
            reason = self._exclusion_reason(row, min_ctx + headroom, need_tools, local_only)
            if reason:
                excluded.append({"pk": row["pk"], "reason": reason, "utility": row["utility"]})
            else:
                candidates.append(row)

        remote = [c for c in candidates if c["provider"] != LOCAL_PROVIDER]
        local = [c for c in candidates if c["provider"] == LOCAL_PROVIDER]
        remote.sort(key=lambda r: r["utility"], reverse=True)
        local.sort(key=lambda r: r["utility"], reverse=True)

        chain_rows = local if local_only else (remote + local if local_last else sorted(remote + local, key=lambda r: r["utility"], reverse=True))
        chain = [{
            "pk": r["pk"], "provider": r["provider"], "model_id": r["model_id"],
            "utility": r["utility"], "quality": r["quality"], "reliability": r["reliability"],
            "latency_ms": r["latency_ms"], "n_samples": r["n_samples"],
            "price_class": r["price_class"],
            "why": f"utility={r['utility']} (q={r['quality']}, r={r['reliability']}, n={r['n_samples']})",
        } for r in chain_rows[:max_attempts] if r["provider"] in self.adapters or not self.adapters]

        # Guarantee: a local fallback is always in the chain when one exists, even if the
        # attempt budget truncated the remote list.
        if not local_only and local and not any(c["provider"] == LOCAL_PROVIDER for c in chain):
            r = local[0]
            chain.append({"pk": r["pk"], "provider": r["provider"], "model_id": r["model_id"],
                          "utility": r["utility"], "quality": r["quality"],
                          "reliability": r["reliability"], "latency_ms": r["latency_ms"],
                          "n_samples": r["n_samples"], "price_class": r["price_class"],
                          "why": "pinned local fallback"})

        plan = {
            "task_class": task_class,
            "classification": cls,
            "min_context_required": min_ctx + headroom,
            "needs_tools": need_tools,
            "chain": chain,
            "excluded": excluded,
            "local_only": local_only,
            "policy": {"free_only": True, "local_pinned_last": local_last},
        }
        if explain:
            self.audit.write("route_plan", task_class=task_class,
                             chain=[c["pk"] for c in chain],
                             excluded_count=len(excluded),
                             confidence=cls.get("confidence"))
        return plan

    # ------------------------------------------------------------------ #
    def _exclusion_reason(self, row: dict, need_ctx: int, need_tools: bool,
                          local_only: bool) -> str | None:
        if not row["eligible"]:
            return "not_eligible:" + ",".join(row.get("reasons") or [])
        if row["price_class"] != "FREE":
            return f"price_class_{row['price_class']}"
        if local_only and row["provider"] != LOCAL_PROVIDER:
            return "local_only_requested"
        if need_tools and not row["supports_tools"]:
            return "no_tool_support"
        ctx = row.get("context_length") or 0
        if ctx and ctx < need_ctx:
            return f"context_too_small:{ctx}<{need_ctx}"
        if self.health is not None and self.health.in_cooldown(row["pk"]):
            return "cooldown"
        if self.adapters and row["provider"] not in self.adapters:
            return "adapter_disabled"
        if self.quota is not None and row["provider"] != LOCAL_PROVIDER:
            reason = self.quota.blocked_reason(row["provider"])
            if reason:
                return f"quota:{reason}"
        return None
