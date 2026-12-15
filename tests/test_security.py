"""Security + financial invariants: no secrets in logs, no paid path, no inline keys."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mirl.config import load_config
from mirl.util import REDACTED, redact, register_secret
from tests.helpers import add_model, make_system


def test_registered_secret_is_redacted():
    register_secret("sk-or-v1-abcdefghijklmnop")
    assert "sk-or-v1-abcdefghijklmnop" not in redact("Authorization: Bearer sk-or-v1-abcdefghijklmnop")
    assert REDACTED in redact("Bearer sk-or-v1-abcdefghijklmnop")


def test_generic_api_key_patterns_are_redacted():
    assert "sk-1234567890abcdefXYZ" not in redact("key=sk-1234567890abcdefXYZ")


def test_audit_log_never_contains_the_key(tmp_path, monkeypatch):
    key = "sk-or-v1-supersecretvaluenope"
    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    system = make_system(tmp_path, adapters={})
    system.cfg.api_key("openrouter")                    # triggers secret registration
    system.audit.write("test_event", authorization=f"Bearer {key}",
                       nested={"api_key": key, "note": key})
    text = Path(system.cfg.audit_path).read_text(encoding="utf-8")
    assert key not in text
    assert REDACTED in text


def test_config_rejects_inline_api_key(tmp_path):
    home = Path(tmp_path)
    home.mkdir(exist_ok=True)
    (home / "config.json").write_text(json.dumps({
        "providers": {"openrouter": {"api_key": "sk-inline-should-be-refused"}}
    }), encoding="utf-8")
    with pytest.raises(SystemExit):
        load_config(home)


def test_config_refuses_paid_policy(tmp_path):
    home = Path(tmp_path)
    home.mkdir(exist_ok=True)
    (home / "config.json").write_text(json.dumps({"policy": {"free_only": False}}), encoding="utf-8")
    with pytest.raises(SystemExit):
        load_config(home)
    (home / "config.json").write_text(json.dumps({"policy": {"max_spend_usd": 5}}), encoding="utf-8")
    with pytest.raises(SystemExit):
        load_config(home)


def test_openrouter_adapter_refuses_non_free_ids():
    from mirl.errors import PolicyViolation
    from mirl.providers.openrouter import OpenRouterAdapter
    adapter = OpenRouterAdapter({"base_url": "https://openrouter.ai/api/v1"}, api_key="k")
    with pytest.raises(PolicyViolation):
        adapter.assert_free("z-ai/glm-5.3")
    adapter.assert_free("z-ai/glm-5.3:free")            # must not raise


def test_router_never_returns_paid_candidates(tmp_path):
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:vendor/paid", eligible=False, price_class="PAID",
              reasons=["nonzero_price:prompt"])
    add_model(system, "openrouter:vendor/free:free")
    plan = system.router.plan("hello")
    assert [c["pk"] for c in plan["chain"]] == ["openrouter:vendor/free:free"]
    assert plan["policy"]["free_only"] is True


def test_policy_violation_surfaces_when_no_free_model_exists(tmp_path):
    from mirl.failover import MirlUnavailable
    system = make_system(tmp_path, adapters={})
    add_model(system, "openrouter:vendor/paid", eligible=False, price_class="PAID")
    with pytest.raises(MirlUnavailable):
        system.executor.complete([{"role": "user", "content": "hi"}])

def test_windows_maintenance_defaults_to_zero_canaries_and_e_drive():
    root = Path(__file__).resolve().parents[1]
    maintenance = (root / "scripts" / "daily-maintenance.ps1").read_text(encoding="utf-8")
    register = (root / "scripts" / "register-maintenance-task.ps1").read_text(encoding="utf-8")
    assert "[int]$Canaries    = 0" in maintenance
    assert "[int]$Canaries    = 0" in register
    assert maintenance.index("function Get-EligiblePks") < maintenance.index('Write-Log "== maintenance start =="')
    assert "E:\\MIRL\\runtime" in maintenance


def test_ollama_discovery_reports_configured_context_not_model_maximum():
    import json
    from mirl.providers.base import HttpResponse
    from mirl.providers.ollama import OllamaAdapter

    class Transport:
        def request(self, method, url, headers=None, json_body=None, timeout=None):
            if url.endswith("/api/tags"):
                return HttpResponse(200, {}, json.dumps({"models": [{"model": "heretic:latest", "details": {}}]}).encode())
            if url.endswith("/api/show"):
                return HttpResponse(200, {}, json.dumps({"model_info": {"qwen3.context_length": 40960},
                                                          "capabilities": ["completion", "tools"]}).encode())
            raise AssertionError(url)

    adapter = OllamaAdapter({"base_url": "http://127.0.0.1:11436", "num_ctx": 4096}, transport=Transport())
    row = adapter.discover()[0]
    assert row["context_length"] == 4096
    assert row["meta"]["model_context_length"] == 40960



def test_openrouter_has_fresh_zero_cost_preflight_before_inference():
    from mirl.providers.openrouter import OpenRouterAdapter
    source = (Path(__file__).resolve().parents[1] / "mirl" / "failover.py").read_text(encoding="utf-8")
    adapter_source = (Path(__file__).resolve().parents[1] / "mirl" / "providers" / "openrouter.py").read_text(encoding="utf-8")
    assert "adapter.verify_zero_cost(cand[\"model_id\"])" in source
    assert "def verify_zero_cost" in adapter_source
    assert "self.endpoints(model_id)" in adapter_source


def test_openrouter_fresh_price_preflight_accepts_only_fully_zero_priced_endpoints():
    from mirl.providers.base import HttpResponse
    from mirl.providers.openrouter import OpenRouterAdapter

    class Transport:
        def __init__(self, endpoints):
            self.endpoints_payload = endpoints
            self.calls = []

        def request(self, method, url, headers=None, json_body=None, timeout=None):
            self.calls.append((method, url))
            if url.endswith("/models"):
                body = {"data": [{"id": "vendor/free-model:free",
                                  "pricing": {"prompt": "0", "completion": "0"},
                                  "supported_parameters": ["tools"], "top_provider": {}}]}
            elif url.endswith("/models/vendor/free-model:free/endpoints"):
                body = {"data": {"endpoints": self.endpoints_payload}}
            else:
                raise AssertionError(f"unexpected request: {method} {url}")
            return HttpResponse(200, {}, json.dumps(body).encode())

    good = Transport([{"provider_name": "free-host",
                       "pricing": {"prompt": "0", "completion": "0", "request": "0"}}])
    OpenRouterAdapter({}, api_key="not-used-for-metadata", transport=good).verify_zero_cost("vendor/free-model:free")
    assert all(method == "GET" for method, _ in good.calls)

    mixed = Transport([
        {"provider_name": "free-host", "pricing": {"prompt": "0", "completion": "0"}},
        {"provider_name": "paid-host", "pricing": {"prompt": "0.000001", "completion": "0"}},
    ])
    from mirl.errors import ProviderError
    with pytest.raises(ProviderError) as exc:
        OpenRouterAdapter({}, api_key="not-used-for-metadata", transport=mixed).verify_zero_cost("vendor/free-model:free")
    assert exc.value.kind == "policy_blocked"
    assert all(method == "GET" for method, _ in mixed.calls)


def test_openrouter_preflight_rejects_missing_endpoint_pricing():
    from mirl.providers.base import HttpResponse
    from mirl.providers.openrouter import OpenRouterAdapter
    from mirl.errors import ProviderError

    class Transport:
        def request(self, method, url, headers=None, json_body=None, timeout=None):
            if url.endswith("/models"):
                body = {"data": [{"id": "vendor/free-model:free",
                                  "pricing": {"prompt": "0", "completion": "0"},
                                  "supported_parameters": [], "top_provider": {}}]}
            else:
                body = {"data": {"endpoints": [{"provider_name": "unknown", "pricing": {}}]}}
            return HttpResponse(200, {}, json.dumps(body).encode())

    with pytest.raises(ProviderError) as exc:
        OpenRouterAdapter({}, api_key="not-used-for-metadata", transport=Transport()).verify_zero_cost("vendor/free-model:free")
    assert exc.value.kind == "policy_blocked"
