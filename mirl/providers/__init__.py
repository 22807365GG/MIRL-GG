"""Provider adapters. One adapter per wire protocol, not per model."""
from __future__ import annotations

from typing import Any

from ..config import Config
from .base import ChatResult, HttpTransport, HttpResponse, ProviderAdapter
from .ollama import OllamaAdapter
from .openrouter import OpenRouterAdapter

__all__ = ["ChatResult", "HttpResponse", "HttpTransport", "ProviderAdapter",
           "OllamaAdapter", "OpenRouterAdapter", "build_adapters"]


def build_adapters(cfg: Config, *, transport: HttpTransport | None = None) -> dict[str, Any]:
    """Instantiate enabled adapters from config. Keys come from env, never config."""
    adapters: dict[str, Any] = {}
    ollama = cfg.provider("ollama")
    if ollama.get("enabled"):
        adapters["ollama"] = OllamaAdapter(ollama, transport=transport)
    orouter = cfg.provider("openrouter")
    if orouter.get("enabled"):
        adapters["openrouter"] = OpenRouterAdapter(orouter, api_key=cfg.api_key("openrouter"),
                                                   transport=transport)
    return adapters
