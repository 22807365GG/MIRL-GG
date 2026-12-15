"""Shared test doubles. No network is touched by any test in this suite."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mirl.config import DEFAULTS
from mirl.errors import ProviderError
from mirl.providers.base import ChatResult
from mirl.system import System


class FakeAdapter:
    """Scriptable adapter: `script` is a list of ('ok', text) / ('err', kind) per call."""

    def __init__(self, name: str, script: list[tuple[str, Any]] | None = None,
                 models: list[dict] | None = None):
        self.name = name
        self.script = list(script or [])
        self.calls: list[dict] = []
        self._models = models or []

    def discover(self) -> list[dict]:
        return list(self._models)

    def chat(self, model_id: str, messages: list[dict], *, max_tokens: int = 256,
             temperature: float = 0.0, seed: int | None = None,
             tools: list[dict] | None = None, timeout: float | None = None) -> ChatResult:
        self.calls.append({"model_id": model_id, "messages": messages, "tools": tools,
                           "max_tokens": max_tokens})
        action = self.script.pop(0) if self.script else ("ok", "ok")
        kind, value = action
        if kind == "err":
            raise ProviderError(str(value), f"scripted failure for {model_id}",
                                provider=self.name, model=model_id, status=429 if value == "rate_limited" else 500)
        return ChatResult(text=str(value), model=model_id, provider=self.name, latency_ms=120.0,
                          prompt_tokens=10, completion_tokens=5, tool_calls=[],
                          finish_reason="stop")

    def health(self) -> dict:
        return {"ok": True, "provider": self.name}


def make_system(tmp_path: Path, adapters: dict[str, Any] | None = None,
                overrides: dict | None = None) -> System:
    cfg_data = json.loads(json.dumps(DEFAULTS))
    cfg_data["providers"]["ollama"]["base_url"] = "http://127.0.0.1:9"      # never used in tests
    cfg_data = _deep(cfg_data, overrides or {})
    home = Path(tmp_path)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps(cfg_data), encoding="utf-8")
    from mirl.system import build_system
    return build_system(home, adapters=adapters if adapters is not None else {})


def _deep(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep(out[k], v)
        else:
            out[k] = v
    return out


def add_model(system: System, pk: str, *, eligible: bool = True, price_class: str = "FREE",
              ctx: int = 262144, tools: bool = True, reasons: list[str] | None = None) -> None:
    provider, _, model_id = pk.partition(":")
    system.registry.upsert_model({
        "pk": pk, "provider": provider, "model_id": model_id, "display_name": model_id,
        "context_length": ctx, "max_completion": 8192, "supports_tools": tools,
        "price_class": price_class, "price_detail": {}, "eligible": eligible,
        "reasons": reasons or [], "meta": {},
    })


def add_bench(system: System, pk: str, task_class: str, scores: list[float],
              latency_ms: float = 500.0) -> None:
    for i, s in enumerate(scores):
        system.registry.bench_record({
            "run_id": "test-run", "pk": pk, "task_id": f"t{i}", "task_class": task_class,
            "repeat_idx": i, "ok": s >= 0.5, "score": s, "latency_ms": latency_ms,
            "prompt_tokens": 10, "completion_tokens": 5, "error_kind": None, "raw_path": None,
        })


def or_model(model_id: str, pricing: dict, *, ctx: int = 200000, params: list[str] | None = None,
             expiry: str | None = None) -> dict:
    """Build an OpenRouter-shaped discovery record (matches the live /models payload)."""
    return {
        "pk": f"openrouter:{model_id}", "provider": "openrouter", "model_id": model_id,
        "display_name": model_id, "context_length": ctx,
        "max_completion": 8192, "supports_tools": "tools" in (params or ["tools"]),
        "pricing": pricing, "per_request_limits": None, "expiration_date": expiry,
        "meta": {"supported_parameters": params or ["tools"], "top_provider": {}, "architecture": {}},
    }
