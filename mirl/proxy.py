"""OpenAI-compatible local proxy: the seam Hermes talks to.

Why a proxy instead of patching Hermes?
  * Hermes already supports `provider: "custom"` + `base_url` (verified in
    cli-config.yaml.example), and speaks the OpenAI wire format.
  * The proxy keeps Model Intelligence & Routing Layer (MIRL) logic out of Hermes'
    launcher/bootstrap, which the user must not modify.
  * Swapping a model in Hermes is then a no-op: Hermes asks `mirl:auto`, MIRL decides.

Supported: GET /v1/models, POST /v1/chat/completions (stream=false and a minimal SSE
stream), GET /healthz, GET /mirl/status, GET /mirl/plan.
Anything else returns 501 with an explicit message - no silent behaviour.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .classify import parse_model_alias
from .errors import PolicyViolation, ProviderError
from .failover import MirlUnavailable
from .system import System
from .util import redact

MAX_BODY = 8 * 1024 * 1024


class ProxyError(Exception):
    def __init__(self, status: int, message: str, code: str = "mirl_error"):
        super().__init__(message)
        self.status = status
        self.code = code


def _tool_arguments(value: Any) -> str:
    """Return valid OpenAI function arguments without double-encoding JSON strings."""
    if isinstance(value, str):
        try:
            json.loads(value)
            return value
        except (TypeError, ValueError):
            return "{}"
    return json.dumps(value if value is not None else {}, separators=(",", ":"))


def _openai_message(text: str, tool_calls: list[dict] | None = None) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": text or ""}
    if tool_calls:
        msg["tool_calls"] = [
            {"id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}", "type": "function",
             "function": {"name": (tc.get("function") or {}).get("name", ""),
                          "arguments": _tool_arguments((tc.get("function") or {}).get("arguments"))}}
            for tc in tool_calls
        ]
    return msg


class MirlProxy:
    def __init__(self, system: System):
        self.system = system
        cfg = system.cfg
        self.host = str(cfg.get("proxy.host", "127.0.0.1"))
        self.port = int(cfg.get("proxy.port", 11435))
        self.token_env = cfg.get("proxy.token_env")
        self.token = os.environ.get(self.token_env) if self.token_env else None
        if self.token:
            from .util import register_secret
            register_secret(self.token)
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- auth --------------------------------------------------------- #
    def _check_auth(self, headers: dict[str, str]) -> None:
        if not self.token:
            return          # loopback-only default; see docs/security notes
        supplied = headers.get("x-mirl-token")
        if not supplied:
            auth = headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        if not supplied or supplied != self.token:
            raise ProxyError(401, "missing or invalid MIRL local token", "auth_error")

    # ---- routing ------------------------------------------------------ #
    def _resolve_model(self, requested: str) -> tuple[dict, str]:
        """Return (routing_intent, note). Explicit model ids must be eligible."""
        alias = parse_model_alias(requested)
        if alias is not None:
            return alias, "alias"
        # Explicit model id: never trust the client, re-check the firewall.
        for m in self.system.registry.models(eligible_only=True):
            if requested in (m["model_id"], m["pk"]):
                return {"force_model": m["pk"], "local_only": m["provider"] == "ollama",
                        "force_class": None, "auto": False}, "explicit"
        row = None
        for m in self.system.registry.models(active_only=False):
            if requested in (m["model_id"], m["pk"]):
                row = m
                break
        if row is not None:
            raise ProxyError(403,
                             f"model '{requested}' is not free-eligible "
                             f"(price_class={row['price_class']}, reasons={row['reasons']})",
                             "policy_blocked")
        raise ProxyError(404, f"unknown model '{requested}'. Use GET /v1/models.", "model_not_found")

    def chat(self, payload: dict) -> dict:
        requested = str(payload.get("model") or "mirl:auto")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ProxyError(400, "messages[] is required", "invalid_request")
        intent, note = self._resolve_model(requested)

        max_tokens = int(payload.get("max_tokens") or payload.get("max_completion_tokens") or 1024)
        temperature = float(payload.get("temperature", 0.2))
        tools = payload.get("tools")
        stream = bool(payload.get("stream"))

        try:
            if intent.get("force_model"):
                plan = self.system.router.plan(messages, force_class=intent.get("force_class"),
                                               local_only=bool(intent.get("local_only")))
                target = intent["force_model"]
                plan["chain"] = [c for c in plan["chain"] if c["pk"] == target] + \
                                [c for c in plan["chain"] if c["pk"] != target]
                if not any(c["pk"] == target for c in plan["chain"]):
                    raise ProxyError(409, f"model '{target}' is currently unavailable "
                                          f"(cooldown/capability/quota)", "model_unavailable")
            else:
                plan = self.system.router.plan(messages, force_class=intent.get("force_class"),
                                               local_only=bool(intent.get("local_only")))

            outcome = self.system.executor.complete(
                messages, max_tokens=max_tokens, temperature=temperature,
                tools=tools, plan=plan,
            )
        except MirlUnavailable as exc:
            raise ProxyError(503, f"all eligible models failed: {exc}", "all_models_failed") from exc
        except PolicyViolation as exc:
            raise ProxyError(403, str(exc), "policy_blocked") from exc
        except ProviderError as exc:
            raise ProxyError(502, redact(str(exc)), exc.kind) from exc

        res = outcome["result"]
        body = {
            "id": f"chatcmpl-mirl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(__import__("time").time()),
            "model": res.model,
            "choices": [{
                "index": 0,
                "message": _openai_message(res.text, res.tool_calls),
                "finish_reason": res.finish_reason or "stop",
            }],
            "usage": {
                "prompt_tokens": res.prompt_tokens or 0,
                "completion_tokens": res.completion_tokens or 0,
                "total_tokens": (res.prompt_tokens or 0) + (res.completion_tokens or 0),
            },
            "mirl": {
                "task_class": outcome["task_class"],
                "selected": outcome["used"],
                "attempts": outcome["attempts"],
                "price_class": "FREE",
                "model_requested": requested,
                "resolution": note,
            },
        }
        if stream:
            body["_stream"] = True
        return body


def make_handler(proxy: MirlProxy):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MIRL/0.1"
        protocol_version = "HTTP/1.1"

        # ---- plumbing -------------------------------------------------- #
        def log_message(self, fmt: str, *args: Any) -> None:        # noqa: A003
            proxy.system.audit.write("proxy_http", line=redact(fmt % args))

        def _headers(self) -> dict[str, str]:
            return {k.lower(): v for k, v in self.headers.items()}

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, payload: dict) -> None:
            chunk = {
                "id": payload["id"], "object": "chat.completion.chunk",
                "created": payload["created"], "model": payload["model"],
                "choices": [{"index": 0, "delta": payload["choices"][0]["message"],
                             "finish_reason": payload["choices"][0]["finish_reason"]}],
            }
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.close_connection = True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ProxyError(413, "body too large", "invalid_request")
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                raise ProxyError(400, f"invalid JSON: {exc}", "invalid_request") from exc

        def _guard(self, fn):
            try:
                proxy._check_auth(self._headers())
                return fn()
            except ProxyError as exc:
                self._send(exc.status, {"error": {"message": str(exc), "type": exc.code,
                                                  "code": exc.code}})
            except Exception as exc:                                 # pragma: no cover
                proxy.system.audit.write("proxy_unhandled", error=redact(str(exc)))
                self._send(500, {"error": {"message": redact(str(exc)), "type": "internal"}})

        # ---- routes ---------------------------------------------------- #
        def do_GET(self) -> None:                                   # noqa: N802
            self._guard(self._get)

        def do_POST(self) -> None:                                  # noqa: N802
            self._guard(self._post)

        def _get(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send(200, {"ok": True, "service": "mirl", **proxy.system.status()})
                return
            if path == "/mirl/status":
                self._send(200, proxy.system.status())
                return
            if path == "/v1/models":
                data = []
                for alias in proxy.system.cfg.get("proxy.aliases", []):
                    data.append({"id": alias, "object": "model", "owned_by": "mirl",
                                 "mirl_kind": "alias"})
                for m in proxy.system.registry.models(eligible_only=True):
                    data.append({"id": m["model_id"], "object": "model",
                                 "owned_by": m["provider"], "mirl_pk": m["pk"],
                                 "context_length": m["context_length"],
                                 "supports_tools": m["supports_tools"]})
                self._send(200, {"object": "list", "data": data})
                return
            if path == "/mirl/plan":
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                prompt = (qs.get("prompt") or [""])[0]
                self._send(200, proxy.system.router.plan(prompt or "hello"))
                return
            self._send(404, {"error": {"message": f"no route {path}", "type": "not_found"}})

        def _post(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/v1/chat/completions":
                payload = self._read_json()
                body = proxy.chat(payload)
                if body.pop("_stream", False):
                    self._send_sse(body)
                else:
                    self._send(200, body)
                return
            if path in ("/v1/completions", "/v1/embeddings", "/v1/responses"):
                self._send(501, {"error": {"message": f"{path} is not implemented by MIRL. "
                                                      "Use /v1/chat/completions.",
                                           "type": "not_implemented"}})
                return
            self._send(404, {"error": {"message": f"no route {path}", "type": "not_found"}})

    return Handler


def serve(system: System, *, port: int | None = None) -> ThreadingHTTPServer:
    proxy = MirlProxy(system)
    if port is not None:
        proxy.port = int(port)
    httpd = ThreadingHTTPServer((proxy.host, proxy.port), make_handler(proxy))
    proxy.httpd = httpd
    system.audit.write("proxy_start", host=proxy.host, port=proxy.port,
                       auth=bool(proxy.token))
    return httpd


def run_forever(system: System, *, port: int | None = None) -> None:
    httpd = serve(system, port=port)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
