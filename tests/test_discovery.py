"""Discovery: catalogue -> firewall -> registry, with the real traps from the live API."""
from __future__ import annotations

from mirl.discovery import Discovery
from tests.helpers import FakeAdapter, make_system, or_model

GOOD = or_model("vendor/good-model:free", {"prompt": "0", "completion": "0"})
PAID = or_model("vendor/paid-model", {"prompt": "0.0000001", "completion": "0.000002"})
ROUTER = or_model("openrouter/free", {"prompt": "0", "completion": "0"})
RERANK = or_model("vendor/lyria-preview", {"prompt": "0", "completion": "0", "request": "0.08"})
MISSING = or_model("vendor/no-pricing:free", {})
REGIONAL = or_model("vendor/other:free", {"prompt": "0", "completion": "0"})


def _system(tmp_path, models):
    adapter = FakeAdapter("openrouter", models=models)
    return make_system(tmp_path, adapters={"openrouter": adapter},
                       overrides={"providers": {"openrouter": {"verify_endpoints": False}}}), adapter


def test_discovery_admits_only_verifiable_free_models(tmp_path):
    system, _ = _system(tmp_path, [GOOD, PAID, ROUTER, RERANK, MISSING])
    report = system.discovery.run(verify_endpoints=False)
    assert report["providers"]["openrouter"]["eligible"] == 1
    eligible = [m["pk"] for m in system.registry.models(eligible_only=True)]
    assert eligible == ["openrouter:vendor/good-model:free"]
    classes = {m["pk"]: m["price_class"] for m in system.registry.models(active_only=True)}
    assert classes["openrouter:vendor/paid-model"] == "PAID"
    assert classes["openrouter:vendor/lyria-preview"] == "PAID"
    assert classes["openrouter:openrouter/free"] == "UNKNOWN"
    assert classes["openrouter:vendor/no-pricing:free"] == "UNKNOWN"


def test_discovery_is_idempotent_and_detects_changes(tmp_path):
    system, adapter = _system(tmp_path, [GOOD])
    first = system.discovery.run(verify_endpoints=False)
    assert len(first["new"]) == 1
    second = system.discovery.run(verify_endpoints=False)
    assert second["new"] == [] and second["changed"] == []
    adapter._models = []                        # model withdrawn upstream
    third = system.discovery.run(verify_endpoints=False)
    assert third["removed"] == ["openrouter:vendor/good-model:free"]
    assert system.registry.models(eligible_only=True) == []


def test_dry_run_does_not_write(tmp_path):
    system, _ = _system(tmp_path, [GOOD])
    report = system.discovery.run(verify_endpoints=False, dry_run=True)
    assert report["providers"]["openrouter"]["eligible"] == 1
    assert system.registry.models(active_only=False) == []


def test_provider_failure_is_recorded_not_raised(tmp_path):
    class Boom(FakeAdapter):
        def discover(self):
            from mirl.errors import ProviderError
            raise ProviderError("network", "simulated outage")

    system = make_system(tmp_path, adapters={"openrouter": Boom("openrouter")})
    report = Discovery(system.cfg, system.registry, system.audit,
                       adapters={"openrouter": Boom("openrouter")}).run()
    assert report["errors"] and report["errors"][0]["provider"] == "openrouter"
    assert report["providers"]["openrouter"]["discovered"] == 0
