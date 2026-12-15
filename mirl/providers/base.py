"""Provider adapter interface + a stdlib-only HTTP transport.

No third-party HTTP library: on a constrained Windows box, fewer dependencies is
fewer ways to break. `urllib` is sufficient for JSON request/response.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..errors import ProviderError
from ..util import redact


@dataclass
class ChatResult:
    text: str
    model: str
    provider: str
    latency_ms: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8", errors="replace"))
        except ValueError:
            return None

    def text_snippet(self, n: int = 400) -> str:
        return redact(self.body.decode("utf-8", errors="replace")[:n])


class HttpTransport:
    def __init__(self, default_timeout: float = 60.0, user_agent: str = "mirl/0.1 (+local)"):
        self.default_timeout = default_timeout
        self.user_agent = user_agent

    def request(self, method: str, url: str, headers: dict[str, str] | None = None,
                json_body: Any = None, timeout: float | None = None) -> HttpResponse:
        data = None
        hdrs = {"User-Agent": self.user_agent}
        if headers:
            hdrs.update(headers)
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.default_timeout) as resp:
                return HttpResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
        except urllib.error.HTTPError as exc:            # 4xx/5xx, body preserved
            body = b""
            try:
                body = exc.read()
            except Exception:                            # pragma: no cover
                pass
            return HttpResponse(exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            raise ProviderError("network", f"transport error: {redact(str(exc))}") from exc


def parse_retry_after(headers: dict[str, str]) -> float | None:
    for key in ("retry-after", "x-ratelimit-reset"):
        val = headers.get(key)
        if not val:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        # x-ratelimit-reset is sometimes an absolute epoch, sometimes seconds.
        if num > 1e9:
            return max(0.0, num - time.time())
        return max(0.0, num)
    return None


class ProviderAdapter(Protocol):
    name: str

    def discover(self) -> list[dict]: ...
    def chat(self, model_id: str, messages: list[dict], *, max_tokens: int, temperature: float,
             seed: int | None = None, tools: list[dict] | None = None,
             timeout: float | None = None) -> ChatResult: ...
    def health(self) -> dict: ...
