"""Health monitoring: circuit breakers + cheap canaries.

Signals, cheapest first:
  1. Free: OpenRouter /models/{id}/endpoints telemetry (uptime_last_30m), refreshed by Discovery.
  2. Free: local Ollama /api/version + /api/ps.
  3. Costs 1 request: a canary completion. Used sparingly, only for models the router
     is about to trust, and only if the daily budget allows it.
"""
from __future__ import annotations

import time
from typing import Any

from .audit import AuditLog
from .config import Config
from .errors import ProviderError
from .registry import Registry

CANARY_PROMPT = "Reply with the single word: ok"


class HealthMonitor:
    def __init__(self, cfg: Config, registry: Registry, audit: AuditLog,
                 adapters: dict[str, Any], quota: Any = None):
        self.cfg = cfg
        self.registry = registry
        self.audit = audit
        self.adapters = adapters
        self.quota = quota

    # ---- provider level ---------------------------------------------- #
    def provider_health(self) -> dict:
        out = {}
        for name, adapter in self.adapters.items():
            out[name] = adapter.health()
        self.audit.write("provider_health", result=out)
        return out

    # ---- model level ------------------------------------------------- #
    def in_cooldown(self, pk: str) -> bool:
        st = self.registry.state(pk)
        return float(st.get("cooldown_until") or 0) > time.time()

    def cooldown_remaining(self, pk: str) -> float:
        st = self.registry.state(pk)
        return max(0.0, float(st.get("cooldown_until") or 0) - time.time())

    def record_success(self, pk: str, latency_ms: float | None) -> None:
        self.registry.on_success(pk, latency_ms, alpha=float(self.cfg.get("health.ewma_alpha", 0.35)))

    def record_failure(self, pk: str, exc: ProviderError) -> None:
        self.registry.on_failure(
            pk, exc.kind, str(exc),
            cooldown_s=float(self.cfg.get("health.cooldown_s", 300)),
            fail_threshold=int(self.cfg.get("health.fail_threshold", 2)),
        )
        if exc.failover_class == "provider_disabled" and self.quota is not None and exc.provider:
            if exc.kind in ("auth", "payment_required"):
                self.quota.block(exc.provider, exc.kind)
        self.audit.write("model_failure", pk=pk, kind=exc.kind, status=exc.status,
                         failover_class=exc.failover_class, message=str(exc)[:300])

    # ---- canary ------------------------------------------------------- #
    def canary(self, pk: str, task_class: str = "chat") -> dict:
        """Spend exactly one request to confirm a model answers. Returns {ok, kind}."""
        from .providers.openrouter import OpenRouterAdapter
        prov, _, model_id = pk.partition(":")
        adapter = self.adapters.get(prov)
        if adapter is None:
            return {"ok": False, "kind": "no_adapter"}
        if self.quota is not None:
            try:
                self.quota.acquire(prov, purpose="canary")
            except ProviderError as exc:
                return {"ok": False, "kind": exc.kind, "detail": str(exc)}
        try:
            kwargs: dict[str, Any] = {"max_tokens": 8, "temperature": 0.0}
            if isinstance(adapter, OpenRouterAdapter):
                kwargs["allow_ids"] = set()
            res = adapter.chat(model_id, [{"role": "user", "content": CANARY_PROMPT}], **kwargs)
            self.record_success(pk, res.latency_ms)
            return {"ok": True, "kind": "ok", "latency_ms": res.latency_ms, "text": res.text[:40]}
        except ProviderError as exc:
            self.record_failure(pk, exc)
            return {"ok": False, "kind": exc.kind, "detail": str(exc)[:200]}
        except Exception as exc:                                  # pragma: no cover
            return {"ok": False, "kind": "unknown", "detail": str(exc)[:200]}

    # ---- aggregate ----------------------------------------------------- #
    def snapshot(self) -> list[dict]:
        out = []
        for m in self.registry.models(active_only=True):
            st = self.registry.state(m["pk"])
            out.append({
                "pk": m["pk"],
                "eligible": m["eligible"],
                "price_class": m["price_class"],
                "cooldown_s": round(self.cooldown_remaining(m["pk"]), 1),
                "fails": st.get("consecutive_fail"),
                "successes": st.get("success_count"),
                "failures": st.get("fail_count"),
                "ewma_latency_ms": round(st["ewma_latency_ms"], 1) if st.get("ewma_latency_ms") else None,
                "uptime_30m": st.get("uptime_pct"),
                "last_kind": st.get("last_kind"),
            })
        return out
