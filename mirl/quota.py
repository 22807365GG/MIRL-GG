"""Quota governance.

Why this exists: on a fresh OpenRouter account a `:free` model allows **50 requests/day**
and **20/minute**, and *failed attempts count toward the daily cap*. A naive benchmark
matrix (10 tasks x 5 models) is 50 requests - the entire day - before a single routing
decision. So requests, not tokens, are the scarce currency, and MIRL meters them.

Ledger is in SQLite keyed by (provider, UTC day), so a restart cannot double-spend.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .audit import AuditLog
from .errors import ProviderError
from .registry import Registry
from .util import utc_day

PURPOSE_ROUTE = "route"
PURPOSE_BENCH = "bench"
PURPOSE_CANARY = "canary"


class QuotaGovernor:
    def __init__(self, cfg: Any, registry: Registry, audit: AuditLog,
                 remote_status: Any = None):
        self.cfg = cfg
        self.registry = registry
        self.audit = audit
        self.remote_status = remote_status
        self._lock = threading.Lock()
        self._last_call: dict[str, float] = {}

    # ---- budget math -------------------------------------------------- #
    def budget(self, provider: str) -> int:
        if provider == "ollama":
            return 10 ** 9                       # local: unmetered
        spec = self.cfg.provider(provider)
        configured = int(spec.get("daily_request_budget", 0))
        remote_limit = self.registry.kv_get(f"remote_quota_limit:{provider}:{utc_day()}")
        return min(configured, int(remote_limit)) if remote_limit is not None else configured

    def bench_budget(self, provider: str) -> int:
        total = self.budget(provider)
        reserve = float(self.cfg.get("quota.route_reserve_ratio", 0.6))
        cap = max(0, int(total * (1.0 - reserve)))
        hard = int(self.cfg.get("quota.max_bench_requests_per_day", 0))
        return min(cap, hard) if hard else cap

    def used(self, provider: str) -> int:
        return self.registry.quota_used(provider)

    def remaining(self, provider: str) -> int:
        return max(0, self.budget(provider) - self.used(provider))

    def bench_remaining(self, provider: str) -> int:
        bench_used = int(self.registry.kv_get(f"bench_used:{provider}:{utc_day()}", 0) or 0)
        reserve = int(self.budget(provider) * float(self.cfg.get("quota.route_reserve_ratio", 0.6)))
        # Account usage includes requests made outside MIRL. Keep the route reserve
        # intact after accounting for all observed account usage.
        available_above_reserve = max(0, self.budget(provider) - self.used(provider) - reserve)
        return min(max(0, self.bench_budget(provider) - bench_used), available_above_reserve)

    def _sync_remote_account(self, provider: str) -> None:
        """Refresh OpenRouter's account-wide free quota before every inference call.

        The key-status endpoint is a non-inference API call. If it is unavailable or
        omits the quota fields, fail closed rather than trusting a stale local ledger.
        """
        if provider != "openrouter" or self.remote_status is None:
            return
        try:
            payload = self.remote_status()
        except ProviderError as exc:
            raise ProviderError("quota_sync", f"cannot verify OpenRouter account quota: {exc}",
                                provider=provider, status=exc.status) from exc
        if not isinstance(payload, dict):
            raise ProviderError("quota_sync", "OpenRouter account quota unavailable; cloud call blocked",
                                provider=provider)
        data = payload.get("data") or {}
        quota = data.get("free_model_daily_requests") or {}
        try:
            used = int(quota["used"])
            limit = int(quota["limit"])
            remaining = int(quota["remaining"])
        except (KeyError, TypeError, ValueError):
            raise ProviderError("quota_sync",
                                "OpenRouter key status omitted valid free_model_daily_requests; cloud call blocked",
                                provider=provider)
        if min(used, limit, remaining) < 0 or used > limit or remaining > limit:
            raise ProviderError("quota_sync", "OpenRouter returned inconsistent account quota; cloud call blocked",
                                provider=provider)
        if used + remaining > limit:
            raise ProviderError("quota_sync", "OpenRouter quota fields are inconsistent; cloud call blocked",
                                provider=provider)
        key = f"remote_quota_limit:{provider}:{utc_day()}"
        # Use the provider-reported remaining amount, not merely the nominal limit.
        # This stays conservative if the account has other restrictions.
        self.registry.kv_set(key, used + remaining)
        local_used = self.used(provider)
        if used > local_used:
            self.registry.quota_consume(provider, used - local_used)
        self.audit.write("quota_remote_sync", provider=provider, remote_used=used,
                         remote_limit=limit, remote_remaining=remaining,
                         effective_budget=self.budget(provider))

    # ---- admission ---------------------------------------------------- #
    def blocked_reason(self, provider: str) -> str | None:
        if provider == "ollama":
            return None
        if self.registry.quota_blocked(provider):
            return "provider_blocked_today"
        if self.used(provider) >= self.budget(provider):
            return "daily_budget_exhausted"
        return None

    def acquire(self, provider: str, purpose: str = PURPOSE_ROUTE) -> None:
        """Reserve one request. Raises ProviderError(kind='quota_local') if not allowed.

        A reservation is consumed *before* the HTTP call: OpenRouter charges failed
        attempts against the daily cap anyway, so counting optimistically is the
        honest model. Local Ollama is never metered.
        """
        if provider == "ollama":
            return
        self._sync_remote_account(provider)
        with self._lock:
            reason = self.blocked_reason(provider)
            if reason:
                raise ProviderError("quota_local", f"{provider}: {reason}", provider=provider)
            if purpose == PURPOSE_BENCH and self.bench_remaining(provider) <= 0:
                raise ProviderError("quota_local", f"{provider}: benchmark budget exhausted",
                                    provider=provider)
            per_min = int(self.cfg.provider(provider).get("per_minute", 0) or 0)
            if per_min > 0:
                gap = 60.0 / per_min
                last = self._last_call.get(provider, 0.0)
                wait = gap - (time.time() - last)
                if wait > 0:
                    time.sleep(min(wait, 5.0))     # bounded pacing; never block a turn for long
                self._last_call[provider] = time.time()
            used = self.registry.quota_consume(provider, 1)
            if purpose == PURPOSE_BENCH:
                key = f"bench_used:{provider}:{utc_day()}"
                self.registry.kv_set(key, int(self.registry.kv_get(key, 0) or 0) + 1)
            self.audit.write("quota_acquire", provider=provider, purpose=purpose, used=used,
                             budget=self.budget(provider))

    def block(self, provider: str, reason: str) -> None:
        self.registry.quota_block(provider)
        self.audit.write("quota_block", provider=provider, reason=reason)

    # ---- reporting ---------------------------------------------------- #
    def status(self, providers: list[str] | None = None) -> dict:
        providers = providers or ["openrouter", "ollama"]
        out = {"day": utc_day(), "providers": {}}
        for p in providers:
            out["providers"][p] = {
                "budget": self.budget(p),
                "used": self.used(p),
                "remaining": self.remaining(p),
                "bench_budget": self.bench_budget(p),
                "bench_remaining": self.bench_remaining(p),
                "blocked": bool(self.registry.quota_blocked(p)),
            }
        return out
