"""Quota is the scarce currency; these tests protect it."""
from __future__ import annotations

import pytest

from mirl.errors import ProviderError
from mirl.quota import PURPOSE_BENCH, PURPOSE_ROUTE, QuotaGovernor
from tests.helpers import make_system


def test_remote_account_usage_is_synced_before_spending(tmp_path):
    from mirl.quota import QuotaGovernor
    system = make_system(tmp_path, adapters={"openrouter": object()}, overrides={
        "providers": {"openrouter": {"daily_request_budget": 40, "per_minute": 600}}})
    q = QuotaGovernor(system.cfg, system.registry, system.audit,
                      remote_status=lambda: {"data": {"free_model_daily_requests":
                          {"used": 32, "limit": 50, "remaining": 18}}})
    q.acquire("openrouter", PURPOSE_ROUTE)
    assert q.used("openrouter") == 33
    assert q.remaining("openrouter") == 7


def test_remote_quota_missing_fields_fails_closed(tmp_path):
    from mirl.quota import QuotaGovernor
    system = make_system(tmp_path, adapters={})
    q = QuotaGovernor(system.cfg, system.registry, system.audit, remote_status=lambda: {"data": {}})
    with pytest.raises(ProviderError) as exc:
        q.acquire("openrouter", PURPOSE_ROUTE)
    assert exc.value.kind == "quota_sync"
    assert q.used("openrouter") == 0


def test_benchmark_reserve_accounts_for_usage_outside_mirl(tmp_path):
    from mirl.quota import QuotaGovernor
    system = make_system(tmp_path, adapters={})
    q = QuotaGovernor(system.cfg, system.registry, system.audit,
                      remote_status=lambda: {"data": {"free_model_daily_requests":
                          {"used": 20, "limit": 50, "remaining": 30}}})
    q._sync_remote_account("openrouter")
    assert q.bench_remaining("openrouter") == 0


def test_route_budget_enforced(tmp_path):
    system = make_system(tmp_path, adapters={}, overrides={"providers": {"openrouter": {
        "daily_request_budget": 3, "per_minute": 600}}})
    q = system.quota
    for _ in range(3):
        q.acquire("openrouter", PURPOSE_ROUTE)
    assert q.remaining("openrouter") == 0
    with pytest.raises(ProviderError) as exc:
        q.acquire("openrouter", PURPOSE_ROUTE)
    assert exc.value.kind == "quota_local"


def test_bench_budget_is_a_fraction_of_the_daily_budget(tmp_path):
    system = make_system(tmp_path, adapters={}, overrides={
        "providers": {"openrouter": {"daily_request_budget": 10, "per_minute": 600}},
        "quota": {"route_reserve_ratio": 0.6, "max_bench_requests_per_day": 100}})
    q = system.quota
    assert q.bench_budget("openrouter") == 4          # 10 * (1 - 0.6)
    for _ in range(4):
        q.acquire("openrouter", PURPOSE_BENCH)
    with pytest.raises(ProviderError):
        q.acquire("openrouter", PURPOSE_BENCH)
    # Routing can still use the reserved part.
    q.acquire("openrouter", PURPOSE_ROUTE)


def test_hard_bench_cap_wins_when_lower(tmp_path):
    system = make_system(tmp_path, adapters={}, overrides={
        "providers": {"openrouter": {"daily_request_budget": 100}},
        "quota": {"route_reserve_ratio": 0.5, "max_bench_requests_per_day": 5}})
    assert system.quota.bench_budget("openrouter") == 5


def test_blocked_provider_refuses_requests(tmp_path):
    system = make_system(tmp_path, adapters={}, overrides={
        "providers": {"openrouter": {"daily_request_budget": 50}}})
    system.quota.block("openrouter", "payment_required")
    assert system.quota.blocked_reason("openrouter") == "provider_blocked_today"
    with pytest.raises(ProviderError):
        system.quota.acquire("openrouter")


def test_local_provider_is_unmetered(tmp_path):
    system = make_system(tmp_path, adapters={})
    for _ in range(1000):
        system.quota.acquire("ollama", PURPOSE_ROUTE)
    assert system.quota.used("ollama") == 0


def test_ledger_survives_restart(tmp_path):
    system = make_system(tmp_path, adapters={}, overrides={
        "providers": {"openrouter": {"daily_request_budget": 5, "per_minute": 600}}})
    system.quota.acquire("openrouter")
    system.registry.close()

    from mirl.system import build_system
    system2 = build_system(tmp_path, adapters={})
    assert system2.quota.used("openrouter") == 1        # not double-spent, not forgotten


def test_remote_remaining_is_used_as_the_effective_quota_ceiling(tmp_path):
    from mirl.quota import QuotaGovernor
    system = make_system(tmp_path, adapters={})
    q = QuotaGovernor(system.cfg, system.registry, system.audit,
                      remote_status=lambda: {"data": {"free_model_daily_requests":
                          {"used": 20, "limit": 50, "remaining": 5}}})
    q._sync_remote_account("openrouter")
    assert q.budget("openrouter") == 25
    assert q.remaining("openrouter") == 5


def test_missing_openrouter_key_status_blocks_cloud_inference(tmp_path):
    from mirl.quota import QuotaGovernor
    system = make_system(tmp_path, adapters={})
    q = QuotaGovernor(system.cfg, system.registry, system.audit, remote_status=lambda: None)
    with pytest.raises(ProviderError) as exc:
        q.acquire("openrouter", PURPOSE_ROUTE)
    assert exc.value.kind == "quota_sync"
    assert q.used("openrouter") == 0
