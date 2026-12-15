"""The financial firewall must be paranoid. These tests encode the traps that were
observed in the live OpenRouter catalogue on 2026-12-15."""
from __future__ import annotations

from mirl.eligibility import FREE, PAID, UNKNOWN, admit, classify_pricing

POLICY = {"allow_unknown_pricing": False, "allow_local": True}


def test_zero_prices_are_free():
    cls, reasons, detail = classify_pricing({"prompt": "0", "completion": "0"})
    assert cls == FREE and reasons == []


def test_negative_price_is_dynamic_router_not_free():
    cls, reasons, _ = classify_pricing({"prompt": "-1", "completion": "-1"})
    assert cls == UNKNOWN
    assert any("negative_or_dynamic_price" in r for r in reasons)


def test_per_request_charge_makes_a_zero_token_model_paid():
    # google/lyria-*-preview: prompt/completion "0" but pricing.request 0.08 (live, 2026-12-15)
    cls, reasons, _ = classify_pricing({"prompt": "0", "completion": "0", "request": "0.08"})
    assert cls == PAID
    assert any("nonzero_price" in r for r in reasons)


def test_unknown_pricing_key_with_value_is_paid():
    cls, _, _ = classify_pricing({"prompt": "0", "completion": "0", "web_search": "0.01"})
    assert cls == PAID


def test_unparseable_price_is_unknown():
    cls, reasons, _ = classify_pricing({"prompt": "free", "completion": "0"})
    assert cls == UNKNOWN
    assert any("unparseable" in r for r in reasons)


def test_missing_pricing_object_is_unknown():
    assert classify_pricing(None)[0] == UNKNOWN
    assert classify_pricing({})[0] == UNKNOWN


def test_incomplete_pricing_is_unknown():
    assert classify_pricing({"prompt": "0"})[0] == UNKNOWN


def test_metadata_keys_do_not_poison_free_models():
    cls, _, _ = classify_pricing({"prompt": "0", "completion": "0", "discount": 0.5})
    assert cls == FREE


def test_free_suffix_required_by_default():
    rec = {"pk": "openrouter:vendor/model", "provider": "openrouter",
           "model_id": "vendor/model", "pricing": {"prompt": "0", "completion": "0"}}
    out = admit(rec, POLICY, require_free_suffix=True)
    assert out["price_class"] == UNKNOWN and out["eligible"] is False
    assert "free_suffix_required" in out["reasons"]


def test_zero_priced_router_is_not_admitted():
    rec = {"pk": "openrouter:openrouter/free", "provider": "openrouter",
           "model_id": "openrouter/free", "pricing": {"prompt": "0", "completion": "0"}}
    out = admit(rec, POLICY, require_free_suffix=True)
    assert out["eligible"] is False


def test_free_variant_admitted():
    rec = {"pk": "openrouter:z-ai/glm-5.3:free", "provider": "openrouter",
           "model_id": "z-ai/glm-5.3:free", "pricing": {"prompt": "0", "completion": "0"}}
    out = admit(rec, POLICY)
    assert out["price_class"] == FREE and out["eligible"] is True


def test_paid_variant_never_admitted_even_with_unknown_allowed():
    rec = {"pk": "openrouter:z-ai/glm-5.3", "provider": "openrouter",
           "model_id": "z-ai/glm-5.3", "pricing": {"prompt": "0.0000000697", "completion": "0.0000014"}}
    out = admit(rec, {"allow_unknown_pricing": True})
    assert out["price_class"] == PAID and out["eligible"] is False
    assert "paid_model_excluded" in out["reasons"]


def test_endpoint_without_zero_priced_route_is_excluded():
    rec = {"pk": "openrouter:v/m:free", "provider": "openrouter", "model_id": "v/m:free",
           "pricing": {"prompt": "0", "completion": "0"}}
    out = admit(rec, POLICY, endpoint_summary={"n_endpoints": 3, "n_zero_priced": 0,
                                               "best_uptime_30m": 100})
    assert out["eligible"] is False
    assert "not_all_endpoints_provably_zero_priced" in out["reasons"]


def test_expired_model_excluded():
    rec = {"pk": "openrouter:v/m:free", "provider": "openrouter", "model_id": "v/m:free",
           "pricing": {"prompt": "0", "completion": "0"},
           "expiration_date": "2020-01-01T00:00:00Z"}
    out = admit(rec, POLICY)
    assert out["eligible"] is False and "expired" in out["reasons"]


def test_uptime_floor_excludes_flaky_endpoint():
    rec = {"pk": "openrouter:v/m:free", "provider": "openrouter", "model_id": "v/m:free",
           "pricing": {"prompt": "0", "completion": "0"}}
    out = admit(rec, POLICY, endpoint_summary={"n_zero_priced": 1, "best_uptime_30m": 40},
                min_uptime_pct=90)
    assert out["eligible"] is False


def test_local_ollama_is_free_and_eligible():
    rec = {"pk": "ollama:heretic-obliterated:standalone", "provider": "ollama",
           "model_id": "heretic-obliterated:standalone", "pricing": {}}
    out = admit(rec, POLICY)
    assert out["price_class"] == FREE and out["eligible"] is True


def test_mixed_free_and_paid_endpoints_are_not_admitted():
    rec = {"pk": "openrouter:vendor/mixed:free", "provider": "openrouter",
           "model_id": "vendor/mixed:free", "pricing": {"prompt": "0", "completion": "0"}}
    out = admit(rec, {"allow_unknown_pricing": False},
                endpoint_summary={"n_endpoints": 2, "n_zero_priced": 1})
    assert out["eligible"] is False
    assert out["price_class"] == "UNKNOWN"
    assert "not_all_endpoints_provably_zero_priced" in out["reasons"]
