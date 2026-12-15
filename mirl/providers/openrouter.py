"""OpenRouter adapter (free-tier only).

Verified against live responses on 2026-12-15:
  GET  /api/v1/models                      -> {"data":[ {id, pricing{prompt,completion,request,...},
                                                context_length, supported_parameters, top_provider,
                                                per_request_limits, expiration_date, architecture} ]}
  GET  /api/v1/models/{author}/{slug}/endpoints
                                           -> {"data":{..., "endpoints":[ {provider_name, pricing,
                                                uptime_last_5m/30m/1d, latency_last_30m,
                                                throughput_last_30m, status, ...} ]}}
  POST /api/v1/chat/completions            -> OpenAI-compatible
  GET  /api/v1/key                         -> key quota incl. free_model_daily_requests

Documented limits (openrouter.ai/docs/api_reference/limits): `:free` variants are capped at
20 requests/minute and 50 requests/day for accounts that have bought < 10 credits,
1,000/day at >= 10 credits purchased. 429 carries X-RateLimit-* headers.

Hard rules enforced here:
  * No `models` fallback array is ever sent (a paid entry in it would be billed).
  * A model id that is not verified-free is refused before the HTTP call.
"""
from __future__ import annotations

import time
import urllib.parse
from typing import Any

from ..errors import PolicyViolation, ProviderError
from ..eligibility import FREE, classify_pricing
from ..util import redact
from .base import ChatResult, HttpResponse, HttpTransport, parse_retry_after

FREE_SUFFIX = ":free"


class OpenRouterAdapter:
    name = "openrouter"

    def __init__(self, spec: dict[str, Any], *, api_key: str | None = None,
                 transport: HttpTransport | None = None):
        self.base_url = str(spec.get("base_url", "https://openrouter.ai/api/v1")).rstrip("/")
        self.timeout = float(spec.get("request_timeout_s", 90))
        self.api_key = api_key
        self.http = transport or HttpTransport(default_timeout=self.timeout, user_agent="mirl/0.1")
        self.referer = spec.get("http_referer")
        self.app_title = spec.get("app_title")
        self.verify_endpoints = bool(spec.get("verify_endpoints", True))

    # ---- helpers ------------------------------------------------------ #
    def _headers(self, auth: bool = False) -> dict[str, str]:
        h: dict[str, str] = {"Accept": "application/json"}
        if self.referer:
            h["HTTP-Referer"] = self.referer      # OpenRouter's documented attribution headers
        if self.app_title:
            h["X-Title"] = self.app_title
        if auth:
            if not self.api_key:
                raise ProviderError("auth", "no OpenRouter API key in environment", provider=self.name)
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    @staticmethod
    def urlencode_model(model_id: str) -> str:
        # Colons in `:free` are legal in the path segment (verified live); keep them.
        return urllib.parse.quote(model_id, safe="/:@")


    def _classify_status(self, resp: HttpResponse, model: str) -> ProviderError:
        code = resp.status
        msg = f"HTTP {code}: {resp.text_snippet(240)}"
        if code == 402:
            return ProviderError("payment_required", msg, status=code, provider=self.name, model=model)
        if code in (401, 403):
            return ProviderError("auth", msg, status=code, provider=self.name, model=model)
        if code == 429:
            return ProviderError("rate_limited", msg, status=code, provider=self.name, model=model,
                                 retry_after=parse_retry_after(resp.headers))
        if code == 404:
            return ProviderError("model_gone", msg, status=code, provider=self.name, model=model)
        if code >= 500:
            return ProviderError("unavailable", msg, status=code, provider=self.name, model=model,
                                 retry_after=parse_retry_after(resp.headers))
        return ProviderError("bad_request", msg, status=code, provider=self.name, model=model)

    # ---- discovery ---------------------------------------------------- #
    def discover(self) -> list[dict]:
        """Public catalogue. No key required, no quota consumed."""
        resp = self.http.request("GET", f"{self.base_url}/models", headers=self._headers(False),
                                timeout=45)
        if resp.status >= 400:
            raise self._classify_status(resp, "*catalog*")
        payload = resp.json() or {}
        rows = payload.get("data") or []
        out: list[dict] = []
        for m in rows:
            model_id = m.get("id")
            if not model_id:
                continue
            top = m.get("top_provider") or {}
            params = m.get("supported_parameters") or []
            out.append({
                "pk": f"{self.name}:{model_id}",
                "provider": self.name,
                "model_id": model_id,
                "display_name": m.get("name") or model_id,
                "context_length": m.get("context_length"),
                "max_completion": top.get("max_completion_tokens"),
                "supports_tools": "tools" in params,
                "pricing": m.get("pricing") or {},
                "per_request_limits": m.get("per_request_limits"),
                "expiration_date": m.get("expiration_date"),
                "meta": {
                    "supported_parameters": params,
                    "architecture": m.get("architecture") or {},
                    "top_provider": top,
                    "canonical_slug": m.get("canonical_slug"),
                    "created": m.get("created"),
                },
            })
        return out

    def endpoints(self, model_id: str) -> dict:
        """Per-provider telemetry for one model. Free to call; used as an availability probe."""
        url = f"{self.base_url}/models/{self.urlencode_model(model_id)}/endpoints"
        resp = self.http.request("GET", url, headers=self._headers(False), timeout=30)
        if resp.status >= 400:
            raise self._classify_status(resp, model_id)
        return resp.json() or {}

    def free_endpoint_summary(self, model_id: str) -> dict:
        """Return {n_endpoints, n_zero_priced, best_uptime_30m, min_latency} for a model."""
        data = (self.endpoints(model_id) or {}).get("data") or {}
        eps = data.get("endpoints") or []
        zero = []
        for ep in eps:
            price_class, _, _ = classify_pricing(ep.get("pricing"))
            if price_class == FREE:
                zero.append(ep)
        uptimes = [ep.get("uptime_last_30m") for ep in zero if ep.get("uptime_last_30m") is not None]
        lats = [ep.get("latency_last_30m") for ep in zero if ep.get("latency_last_30m")]
        return {
            "n_endpoints": len(eps),
            "n_zero_priced": len(zero),
            "best_uptime_30m": max(uptimes) if uptimes else None,
            "median_latency_hint": (sorted(lats)[len(lats) // 2] if lats else None),
        }

    def key_status(self) -> dict | None:
        """Documented: GET /api/v1/key -> free_model_daily_requests{used,limit,remaining}."""
        if not self.api_key:
            return None
        resp = self.http.request("GET", f"{self.base_url}/key", headers=self._headers(True), timeout=20)
        if resp.status >= 400:
            raise self._classify_status(resp, "*key*")
        return resp.json()

    def verify_zero_cost(self, model_id: str) -> None:
        """Fresh fail-closed pricing check; metadata calls do not invoke inference."""
        if not model_id.endswith(FREE_SUFFIX):
            raise ProviderError("policy_blocked", f"{model_id}: model id is not a verified :free variant",
                                provider=self.name, model=model_id)
        records = self.discover()
        rec = next((row for row in records if row.get("model_id") == model_id), None)
        if rec is None:
            raise ProviderError("policy_blocked", f"{model_id}: absent from current OpenRouter catalogue",
                                provider=self.name, model=model_id)
        model_price, _, _ = classify_pricing(rec.get("pricing"))
        if model_price != FREE:
            raise ProviderError("policy_blocked", f"{model_id}: current catalogue pricing is {model_price}",
                                provider=self.name, model=model_id)
        payload = self.endpoints(model_id)
        endpoints = (payload.get("data") or {}).get("endpoints") or []
        if not endpoints:
            raise ProviderError("policy_blocked", f"{model_id}: endpoint pricing unavailable",
                                provider=self.name, model=model_id)
        nonfree = []
        for ep in endpoints:
            price_class, reasons, _ = classify_pricing(ep.get("pricing"))
            if price_class != FREE:
                nonfree.append({"provider": ep.get("provider_name") or ep.get("name") or "unknown",
                                "price_class": price_class, "reasons": reasons})
        if nonfree:
            raise ProviderError("policy_blocked",
                                f"{model_id}: one or more selectable endpoints are not provably zero-priced",
                                provider=self.name, model=model_id)

    # ---- inference ---------------------------------------------------- #
    def assert_free(self, model_id: str, allow_ids: set[str] | None = None) -> None:
        """Fail closed. Runs before every paid-capable HTTP call."""
        if model_id.endswith(FREE_SUFFIX):
            return
        if allow_ids and model_id in allow_ids:
            return
        raise PolicyViolation(
            f"Refusing to call '{model_id}': id does not carry the ':free' variant suffix. "
            "MIRL never sends requests that can be billed."
        )

    def chat(self, model_id: str, messages: list[dict], *, max_tokens: int = 256,
             temperature: float = 0.0, seed: int | None = None, tools: list[dict] | None = None,
             timeout: float | None = None, allow_ids: set[str] | None = None) -> ChatResult:
        self.assert_free(model_id, allow_ids)
        body: dict[str, Any] = {
            "model": model_id,                 # single model id; NO `models` fallback array
            "messages": messages,
            "stream": False,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
        }
        if seed is not None:
            body["seed"] = int(seed)
        if tools:
            body["tools"] = tools
        started = time.perf_counter()
        resp = self.http.request("POST", f"{self.base_url}/chat/completions",
                                 headers=self._headers(True), json_body=body,
                                 timeout=timeout or self.timeout)
        latency_ms = (time.perf_counter() - started) * 1000.0
        if resp.status >= 400:
            raise self._classify_status(resp, model_id)
        data = resp.json() or {}
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        usage = data.get("usage") or {}
        tc = msg.get("tool_calls") or []
        return ChatResult(
            text=msg.get("content") or "",
            model=data.get("model") or model_id,
            provider=self.name,
            latency_ms=latency_ms,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            tool_calls=[{"id": t.get("id"), "type": t.get("type", "function"),
                         "function": t.get("function", {})} for t in tc],
            finish_reason=choice.get("finish_reason"),
            raw={"rate_limit_headers": {k: v for k, v in resp.headers.items()
                                        if k.startswith("x-ratelimit")},
                 "id": data.get("id")},
        )

    # ---- health ------------------------------------------------------- #
    def health(self) -> dict:
        out: dict[str, Any] = {"ok": False, "provider": self.name}
        try:
            resp = self.http.request("GET", f"{self.base_url}/models", headers=self._headers(False), timeout=20)
            out["ok"] = resp.status < 400
            out["catalog_status"] = resp.status
        except ProviderError as exc:
            out["error"] = exc.as_dict()
            return out
        try:
            status = self.key_status()
            if status:
                data = status.get("data") or {}
                out["free_model_daily_requests"] = data.get("free_model_daily_requests")
                out["key"] = {"label": data.get("label"), "is_free_tier": data.get("is_free_tier"),
                              "limit": data.get("limit"), "usage": data.get("usage")}
        except ProviderError as exc:
            out["key_error"] = redact(exc.as_dict())
        return out
