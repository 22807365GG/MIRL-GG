"""Ollama adapter.

Verified endpoints (docs.ollama.com/api, checked 2026-12-15):
  GET  /api/tags     list local models
  POST /api/show     model details + `capabilities` (e.g. ["completion","tools"])
  GET  /api/ps       currently loaded models (with expires_at)
  GET  /api/version  server version  -> cheapest liveness probe
  POST /api/chat     chat; supports options.num_ctx and top-level keep_alive
The user's server is bound to 127.0.0.1:11436 (non-default), so base_url is config.
"""
from __future__ import annotations

import time
from typing import Any

from ..errors import ProviderError
from ..util import redact
from .base import ChatResult, HttpResponse, HttpTransport, parse_retry_after


class OllamaAdapter:
    name = "ollama"

    def __init__(self, spec: dict[str, Any], *, transport: HttpTransport | None = None):
        self.base_url = str(spec.get("base_url", "http://127.0.0.1:11434")).rstrip("/")
        self.timeout = float(spec.get("request_timeout_s", 180))
        self.num_ctx = int(spec.get("num_ctx", 4096))
        self.keep_alive = str(spec.get("keep_alive", "5m"))
        self.hide = set(spec.get("hide_models") or [])
        self.http = transport or HttpTransport(default_timeout=self.timeout)

    # ---- internals ---------------------------------------------------- #
    def _req(self, method: str, path: str, body: Any = None,
             timeout: float | None = None) -> HttpResponse:
        url = f"{self.base_url}{path}"
        resp = self.http.request(method, url, json_body=body, timeout=timeout or self.timeout)
        if resp.status >= 400:
            kind = "unavailable" if resp.status >= 500 else "bad_request"
            raise ProviderError(kind, f"ollama {path} -> HTTP {resp.status}: {resp.text_snippet(200)}",
                                status=resp.status, provider=self.name,
                                retry_after=parse_retry_after(resp.headers))
        return resp

    # ---- discovery ---------------------------------------------------- #
    def discover(self) -> list[dict]:
        payload = self._req("GET", "/api/tags").json() or {}
        out: list[dict] = []
        for m in payload.get("models", []):
            model_id = m.get("model") or m.get("name")
            if not model_id or model_id in self.hide:
                continue
            details = m.get("details") or {}
            info = self._show(model_id)
            model_info = (info or {}).get("model_info") or {}
            caps = (info or {}).get("capabilities") or []
            ctx = self._extract_context(model_info) or self.num_ctx
            out.append({
                "pk": f"{self.name}:{model_id}",
                "provider": self.name,
                "model_id": model_id,
                "display_name": f"{model_id} ({details.get('parameter_size', '?')} {details.get('quantization_level', '')})".strip(),
                "context_length": self.num_ctx,
                "max_completion": None,
                "supports_tools": ("tools" in caps) or ("tools" in ((info or {}).get("parameters") or "")),
                "price_class": "FREE",        # local silicon, zero marginal cost
                "price_detail": {"kind": "local", "usd_per_mtok": 0.0},
                "eligible": True,
                "reasons": [],
                "meta": {
                    "size_bytes": m.get("size"),
                    "family": details.get("family"),
                    "parameter_size": details.get("parameter_size"),
                    "quantization": details.get("quantization_level"),
                    "capabilities": caps,
                    "model_context_length": ctx,
                    "configured_context_length": self.num_ctx,
                    "num_ctx": self.num_ctx,
                },
            })
        return out

    def _show(self, model_id: str) -> dict | None:
        try:
            return self._req("POST", "/api/show", {"model": model_id}, timeout=30).json()
        except ProviderError:
            return None

    @staticmethod
    def _extract_context(model_info: dict) -> int | None:
        # Ollama exposes "<arch>.context_length" per model (e.g. "qwen3.context_length").
        for key, val in model_info.items():
            if key.endswith(".context_length") and isinstance(val, int):
                return val
        return None

    # ---- inference ---------------------------------------------------- #
    def chat(self, model_id: str, messages: list[dict], *, max_tokens: int = 256,
             temperature: float = 0.0, seed: int | None = None, tools: list[dict] | None = None,
             timeout: float | None = None) -> ChatResult:
        body: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
                "num_predict": int(max_tokens),
                "temperature": float(temperature),
            },
        }
        if seed is not None:
            body["options"]["seed"] = int(seed)
        if tools:
            body["tools"] = tools
        started = time.perf_counter()
        try:
            resp = self._req("POST", "/api/chat", body, timeout=timeout or self.timeout)
        except ProviderError as exc:
            exc.provider, exc.model = self.name, model_id
            raise
        latency_ms = (time.perf_counter() - started) * 1000.0
        data = resp.json() or {}
        if data.get("error"):
            raise ProviderError("unavailable", redact(str(data["error"])), provider=self.name, model=model_id)
        msg = data.get("message") or {}
        return ChatResult(
            text=msg.get("content") or "",
            model=model_id, provider=self.name, latency_ms=latency_ms,
            prompt_tokens=data.get("prompt_eval_count"), completion_tokens=data.get("eval_count"),
            tool_calls=msg.get("tool_calls") or [],
            finish_reason=data.get("done_reason"),
            raw=data,
        )

    # ---- health ------------------------------------------------------- #
    def health(self) -> dict:
        try:
            payload = self._req("GET", "/api/version", timeout=10).json() or {}
            ps = self._req("GET", "/api/ps", timeout=10).json() or {}
            loaded = [{"model": m.get("model") or m.get("name"), "expires_at": m.get("expires_at")}
                      for m in ps.get("models", [])]
            return {"ok": True, "provider": self.name, "version": payload.get("version"), "loaded": loaded}
        except ProviderError as exc:
            return {"ok": False, "provider": self.name, "error": exc.as_dict()}
