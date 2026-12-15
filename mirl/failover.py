"""Execution with automatic failover.

Contract:
  * Try candidates in router order.
  * A failed attempt is classified, recorded, and (for auth/billing failures) disables the
    provider for the rest of the UTC day.
  * The local model is the guaranteed last resort; it is never metered and never blocked
    by remote quota.
  * If nothing can answer, raise MirlUnavailable with the full attempt list. MIRL never
    silently degrades to a paid model - there is no such code path at all.
"""
from __future__ import annotations

from typing import Any

from .audit import AuditLog
from .config import Config
from .errors import ProviderError
from .providers.base import ChatResult
from .providers.openrouter import OpenRouterAdapter
from .quota import PURPOSE_ROUTE
from .router import LOCAL_PROVIDER


class MirlUnavailable(RuntimeError):
    def __init__(self, message: str, attempts: list[dict]):
        super().__init__(message)
        self.attempts = attempts


class Executor:
    def __init__(self, cfg: Config, router: Any, adapters: dict[str, Any], audit: AuditLog,
                 health: Any = None, quota: Any = None):
        self.cfg = cfg
        self.router = router
        self.adapters = adapters
        self.audit = audit
        self.health = health
        self.quota = quota

    # ------------------------------------------------------------------ #
    def complete(self, messages: list[dict], *, task_class: str | None = None,
                 local_only: bool = False, max_tokens: int = 1024, temperature: float = 0.2,
                 seed: int | None = None, tools: list[dict] | None = None,
                 timeout: float | None = None, plan: dict | None = None) -> dict:
        plan = plan or self.router.plan(messages, force_class=task_class, local_only=local_only)
        attempts: list[dict] = []
        chain = list(plan["chain"])

        for cand in chain:
            result = self._attempt(cand, messages, max_tokens=max_tokens, temperature=temperature,
                                  seed=seed, tools=tools, timeout=timeout, attempts=attempts)
            if result is not None:
                return {"result": result, "attempts": attempts, "plan": plan,
                        "used": cand["pk"], "task_class": plan["task_class"]}

        self.audit.write("route_exhausted", attempts=attempts, task_class=plan["task_class"])
        raise MirlUnavailable(
            "no eligible model could answer; local fallback also failed" if attempts
            else "no eligible model available (free-only policy)", attempts)

    # ------------------------------------------------------------------ #
    def _attempt(self, cand: dict, messages: list[dict], *, max_tokens: int, temperature: float,
                 seed: int | None, tools: list[dict] | None, timeout: float | None,
                 attempts: list[dict]) -> ChatResult | None:
        provider = cand["provider"]
        adapter = self.adapters.get(provider)
        if adapter is None:
            attempts.append({"pk": cand["pk"], "kind": "no_adapter", "ok": False})
            return None

        if isinstance(adapter, OpenRouterAdapter):
            try:
                adapter.verify_zero_cost(cand["model_id"])
            except ProviderError as exc:
                attempts.append({"pk": cand["pk"], "kind": exc.kind, "ok": False,
                                 "status": exc.status, "detail": str(exc)[:300]})
                self.audit.write("route_skip_price_recheck", pk=cand["pk"], kind=exc.kind,
                                 detail=str(exc)[:300])
                return None

        if self.quota is not None:
            try:
                self.quota.acquire(provider, purpose=PURPOSE_ROUTE)
            except ProviderError as exc:
                attempts.append({"pk": cand["pk"], "kind": exc.kind, "ok": False,
                                 "detail": str(exc)})
                self.audit.write("route_skip_quota", pk=cand["pk"], detail=str(exc))
                return None

        kwargs: dict[str, Any] = dict(max_tokens=max_tokens, temperature=temperature,
                                     seed=seed, tools=tools, timeout=timeout)
        if isinstance(adapter, OpenRouterAdapter):
            kwargs["allow_ids"] = set()      # only ':free' ids are ever admissible
        try:
            res = adapter.chat(cand["model_id"], messages, **kwargs)
        except ProviderError as exc:
            attempts.append({"pk": cand["pk"], "kind": exc.kind, "ok": False,
                             "status": exc.status, "detail": str(exc)[:300],
                             "retry_after": exc.retry_after})
            if self.health is not None:
                self.health.record_failure(cand["pk"], exc)
            self.audit.write("route_attempt_failed", pk=cand["pk"], kind=exc.kind,
                             status=exc.status, failover_class=exc.failover_class)
            return None
        except Exception as exc:                                   # pragma: no cover - defensive
            attempts.append({"pk": cand["pk"], "kind": "unexpected", "ok": False,
                             "detail": str(exc)[:300]})
            self.audit.write("route_attempt_error", pk=cand["pk"], detail=str(exc)[:300])
            return None

        if self.health is not None:
            self.health.record_success(cand["pk"], res.latency_ms)
        attempts.append({"pk": cand["pk"], "kind": "ok", "ok": True,
                         "latency_ms": round(res.latency_ms, 1)})
        self.audit.write("route_attempt_ok", pk=cand["pk"], latency_ms=round(res.latency_ms, 1),
                         completion_tokens=res.completion_tokens)
        return res
