"""Routing order, failover and the no-paid-model invariant."""
from __future__ import annotations

import pytest

from mirl.failover import Executor, MirlUnavailable
from mirl.router import Router
from tests.helpers import FakeAdapter, add_bench, add_model, make_system

FREE_A = "openrouter:alpha/model:free"
FREE_B = "openrouter:beta/model:free"
PAID_C = "openrouter:gamma/paid-model"
LOCAL = "ollama:heretic-obliterated:standalone"


def _system(tmp_path, script=None, budget=50):
    orouter = FakeAdapter("openrouter", script=script)
    local = FakeAdapter("ollama", script=[("ok", "local answer")])
    system = make_system(tmp_path, adapters={"openrouter": orouter, "ollama": local},
                         overrides={"providers": {"openrouter": {"daily_request_budget": budget,
                                                                 "per_minute": 600}}})
    add_model(system, FREE_A)
    add_model(system, FREE_B)
    add_model(system, PAID_C, eligible=False, price_class="PAID", reasons=["nonzero_price:prompt"])
    add_model(system, LOCAL, ctx=4096)
    return system, orouter, local


def test_paid_model_never_enters_the_chain(tmp_path):
    system, _, _ = _system(tmp_path)
    plan = system.router.plan("hello")
    pks = [c["pk"] for c in plan["chain"]]
    assert PAID_C not in pks
    assert any(e["pk"] == PAID_C for e in plan["excluded"])


def test_local_is_pinned_last(tmp_path):
    system, _, _ = _system(tmp_path)
    add_bench(system, FREE_A, "chat", [0.9, 0.8])
    add_bench(system, FREE_B, "chat", [0.5, 0.5])
    chain = system.router.plan("hello")["chain"]
    assert chain[-1]["pk"] == LOCAL
    assert chain[0]["pk"] in (FREE_A, FREE_B)


def test_rate_limited_model_fails_over_to_next(tmp_path):
    system, orouter, _ = _system(tmp_path, script=[("err", "rate_limited"), ("ok", "second model")])
    add_bench(system, FREE_A, "chat", [0.9, 0.9])
    add_bench(system, FREE_B, "chat", [0.6, 0.6])
    plan = system.router.plan("hello")
    first = plan["chain"][0]["pk"]
    outcome = system.executor.complete([{"role": "user", "content": "hi"}], plan=plan)
    assert outcome["result"].text == "second model"
    assert outcome["used"] != first
    assert outcome["attempts"][0]["kind"] == "rate_limited"


def test_all_remote_failure_falls_back_to_local(tmp_path):
    system, orouter, local = _system(tmp_path, script=[("err", "unavailable")] * 6)
    add_bench(system, FREE_A, "chat", [0.9, 0.9])
    add_bench(system, FREE_B, "chat", [0.8, 0.8])
    outcome = system.executor.complete([{"role": "user", "content": "hi"}])
    assert outcome["used"] == LOCAL
    assert outcome["result"].text == "local answer"
    assert local.calls, "local model must actually have been called"


def test_total_failure_raises_and_reports_attempts(tmp_path):
    system, orouter, local = _system(tmp_path, script=[("err", "unavailable")] * 12)
    local.script = [("err", "unavailable")]
    add_bench(system, FREE_A, "chat", [0.9, 0.9])
    with pytest.raises(MirlUnavailable) as exc:
        system.executor.complete([{"role": "user", "content": "hi"}])
    assert len(exc.value.attempts) >= 2


def test_quota_exhaustion_still_allows_local(tmp_path):
    system, orouter, local = _system(tmp_path, budget=1)
    add_bench(system, FREE_A, "chat", [0.9, 0.9])
    add_bench(system, FREE_B, "chat", [0.8, 0.8])
    system.quota.acquire("openrouter")            # spend the whole day's budget
    outcome = system.executor.complete([{"role": "user", "content": "hi"}])
    assert outcome["used"] == LOCAL
    assert not orouter.calls


def test_capability_filter_requires_tool_support(tmp_path):
    system, _, _ = _system(tmp_path)
    add_model(system, "openrouter:notools/model:free", tools=False)
    plan = system.router.plan("use the tool to call get_weather", needs_tools=True)
    assert all(c["provider"] != "openrouter" or c["pk"] != "openrouter:notools/model:free"
               for c in plan["chain"])
    assert any(e["pk"] == "openrouter:notools/model:free" and e["reason"] == "no_tool_support"
               for e in plan["excluded"])


def test_context_filter_blocks_small_local_model(tmp_path):
    system, _, _ = _system(tmp_path)
    plan = system.router.plan("summarise this document " + ("word " * 4000))
    assert all(c["pk"] != LOCAL for c in plan["chain"])
    assert any(e["pk"] == LOCAL and e["reason"].startswith("context_too_small")
               for e in plan["excluded"])


def test_executor_never_bypasses_context_exclusion_for_local_fallback(tmp_path):
    system, _, local = _system(tmp_path, script=[("err", "unavailable")] * 8)
    add_model(system, LOCAL, ctx=4096)
    long_prompt = "summarise this report " + ("word " * 5000)
    plan = system.router.plan(long_prompt)
    assert all(c["pk"] != LOCAL for c in plan["chain"])
    with pytest.raises(MirlUnavailable):
        system.executor.complete([{"role": "user", "content": long_prompt}], plan=plan)
    assert not local.calls, "executor must not bypass the router's context exclusion"


def test_executor_never_bypasses_tool_capability_exclusion_for_local(tmp_path):
    system, _, local = _system(tmp_path, script=[("err", "unavailable")] * 8)
    add_model(system, LOCAL, tools=False)
    plan = system.router.plan("use the tool to call get_weather", needs_tools=True)
    assert all(c["pk"] != LOCAL for c in plan["chain"])
    with pytest.raises(MirlUnavailable):
        system.executor.complete([{"role": "user", "content": "use the tool to call get_weather"}], plan=plan)
    assert not local.calls


def test_cooldown_skips_model(tmp_path):
    system, _, _ = _system(tmp_path)
    add_bench(system, FREE_A, "chat", [0.99, 0.99])
    system.registry.update_state(FREE_A, cooldown_until=9_999_999_999.0)
    plan = system.router.plan("hello")
    assert FREE_A not in [c["pk"] for c in plan["chain"]]
    assert any(e["pk"] == FREE_A and e["reason"] == "cooldown" for e in plan["excluded"])


def test_local_only_request(tmp_path):
    system, _, _ = _system(tmp_path)
    plan = system.router.plan("hello", local_only=True)
    assert [c["pk"] for c in plan["chain"]] == [LOCAL]
