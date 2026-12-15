"""Free-tier eligibility: the financial firewall.

The single most important function in MIRL is `classify_pricing`. It is deliberately
pessimistic: anything it cannot prove is $0 becomes UNKNOWN and is excluded from
free-only routing. Provider marketing, model names and wishful thinking are not evidence.

Sentinels handled explicitly (per OpenRouter's models API docs):
  * "-1"  -> dynamic router (openrouter/auto etc.). Cost depends on the downstream
             model. NEVER free. -> UNKNOWN.
  * "0"   -> free *variant* when the id carries ":free"; a zero-priced preview without
             the suffix has no documented request-cap treatment -> UNKNOWN by default.
  * per-request charges (pricing.request, e.g. rerank/search units) can be non-zero
             even when prompt/completion are "0" -> that model is PAID.
"""
from __future__ import annotations

from typing import Any

from .util import as_float

PRICE_KEYS = (
    "prompt", "completion", "request", "image", "audio",
    "input_cache_read", "input_cache_write", "web_search", "internal_reasoning",
)
# Non-price metadata that may appear inside pricing objects.
PRICE_METADATA_KEYS = {"discount", "overrides", "overrides_updated_at"}

FREE = "FREE"
PAID = "PAID"
UNKNOWN = "UNKNOWN"


def classify_pricing(pricing: Any) -> tuple[str, list[str], dict]:
    """Return (price_class, reasons, detail)."""
    reasons: list[str] = []
    detail: dict[str, Any] = {}
    if not isinstance(pricing, dict) or not pricing:
        return UNKNOWN, ["no_pricing_object"], detail

    saw_prompt = saw_completion = False
    nonzero: list[str] = []
    unparseable: list[str] = []
    negative: list[str] = []

    for key, raw in pricing.items():
        if key in PRICE_METADATA_KEYS:
            continue
        if key not in PRICE_KEYS:
            # Unknown field: if it looks numeric and non-zero we cannot prove $0.
            val = as_float(raw)
            if val is None:
                continue
            detail[key] = val
            if val != 0.0:
                nonzero.append(key)
            continue
        val = as_float(raw)
        detail[key] = raw
        if val is None:
            unparseable.append(key)
            continue
        if key == "prompt":
            saw_prompt = True
        if key == "completion":
            saw_completion = True
        if val < 0:
            negative.append(key)
        elif val > 0:
            nonzero.append(key)

    if negative:
        return UNKNOWN, [f"negative_or_dynamic_price:{','.join(negative)}"], detail
    if unparseable:
        return UNKNOWN, [f"unparseable_price:{','.join(unparseable)}"], detail
    if nonzero:
        return PAID, [f"nonzero_price:{','.join(nonzero)}"], detail
    if not (saw_prompt and saw_completion):
        return UNKNOWN, ["incomplete_pricing"], detail
    return FREE, reasons, detail


def admit(rec: dict, policy: dict, *, require_free_suffix: bool = True,
          endpoint_summary: dict | None = None, min_uptime_pct: float = 0.0,
          allow_free_router: bool = False) -> dict:
    """Annotate a discovered model record with price_class/eligible/reasons.

    `rec` must contain provider/model_id/pk and, for remote providers, a raw `pricing` dict.
    """
    out = dict(rec)
    reasons: list[str] = []
    allow_unknown = bool(policy.get("allow_unknown_pricing", False))

    if rec.get("provider") == "ollama":
        out["price_class"] = FREE
        out["price_detail"] = {"kind": "local", "usd_per_tok": 0.0}
        out["reasons"] = ["local_inference"] if policy.get("allow_local", True) else ["local_disabled"]
        out["eligible"] = bool(policy.get("allow_local", True))
        return out

    price_class, price_reasons, detail = classify_pricing(rec.get("pricing"))
    reasons.extend(price_reasons)

    model_id = str(rec.get("model_id") or "")
    is_free_variant = model_id.endswith(":free")
    is_router = model_id in {"openrouter/free", "openrouter/auto"} or model_id.endswith("/free")

    if price_class == FREE:
        if not is_free_variant:
            if is_router and allow_free_router:
                reasons.append("free_router")
            elif require_free_suffix:
                price_class = UNKNOWN
                reasons.append("free_suffix_required")
        if price_class == FREE and is_free_variant:
            reasons.append("zero_price_free_variant")

    if price_class == PAID:
        reasons.append("paid_model_excluded")
    if price_class == UNKNOWN and allow_unknown:
        reasons.append("unknown_allowed_by_policy")

    expiry = rec.get("expiration_date")
    expired = False
    if expiry:
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
            if dt.tzinfo is None:               # some entries publish naive timestamps
                dt = dt.replace(tzinfo=timezone.utc)
            expired = dt < datetime.now(timezone.utc)
        except ValueError:
            reasons.append("expiry_unparseable")
        if expired:
            reasons.append("expired")

    if endpoint_summary is not None:
        n_endpoints = int(endpoint_summary.get("n_endpoints", 0) or 0)
        n_zero = int(endpoint_summary.get("n_zero_priced", 0) or 0)
        if n_endpoints == 0 or n_zero != n_endpoints:
            price_class = UNKNOWN
            reasons.append("not_all_endpoints_provably_zero_priced")
        uptime = endpoint_summary.get("best_uptime_30m")
        if uptime is not None and min_uptime_pct and uptime < min_uptime_pct:
            reasons.append(f"uptime_below_floor:{uptime}")
        detail["endpoint_summary"] = endpoint_summary

    eligible = (
        price_class == FREE
        or (price_class == UNKNOWN and allow_unknown)
    ) and not expired and not any(r.startswith("uptime_below_floor") for r in reasons)

    out["price_class"] = price_class
    out["price_detail"] = detail
    out["reasons"] = sorted(set(reasons))
    out["eligible"] = bool(eligible)
    return out
