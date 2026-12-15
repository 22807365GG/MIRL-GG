"""End-to-end proxy tests: OpenAI wire format, policy enforcement, streaming shim."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from mirl.proxy import serve
from tests.helpers import FakeAdapter, add_bench, add_model, make_system

FREE_A = "openrouter:alpha/model:free"
PAID = "openrouter:gamma/paid-model"


@pytest.fixture()
def live(tmp_path):
    orouter = FakeAdapter("openrouter", script=[("ok", "cloud answer")] * 20)
    system = make_system(tmp_path, adapters={"openrouter": orouter},
                         overrides={"providers": {"openrouter": {"daily_request_budget": 50,
                                                                 "per_minute": 600}}})
    add_model(system, FREE_A)
    add_model(system, PAID, eligible=False, price_class="PAID", reasons=["nonzero_price:prompt"])
    add_bench(system, FREE_A, "chat", [0.9, 0.9])
    httpd = serve(system, port=0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield system, orouter, port
    httpd.shutdown()
    httpd.server_close()


def _post(port: int, path: str, body: dict, timeout: float = 20.0) -> tuple[int, dict]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _get(port: int, path: str) -> tuple[int, dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=20) as resp:
        return resp.status, json.loads(resp.read())


def test_openai_tool_arguments_are_not_double_encoded():
    from mirl.proxy import _openai_message
    raw = '{"location":"Johannesburg"}'
    msg = _openai_message("", [{"id": "call_1", "function": {"name": "get_weather", "arguments": raw}}])
    assert msg["tool_calls"][0]["function"]["arguments"] == raw
    obj = {"location": "Johannesburg"}
    msg2 = _openai_message("", [{"function": {"name": "get_weather", "arguments": obj}}])
    assert json.loads(msg2["tool_calls"][0]["function"]["arguments"]) == obj


def test_models_listing_includes_aliases_and_eligible_models(live):
    _, _, port = live
    status, body = _get(port, "/v1/models")
    assert status == 200
    ids = [m["id"] for m in body["data"]]
    assert "mirl:auto" in ids
    assert FREE_A.split(":", 1)[1] in ids
    assert PAID.split(":", 1)[1] not in ids          # paid model is not advertised


def test_chat_completion_returns_openai_shape(live):
    _, orouter, port = live
    status, body = _post(port, "/v1/chat/completions", {
        "model": "mirl:auto",
        "messages": [{"role": "user", "content": "say something"}],
    })
    assert status == 200
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "cloud answer"
    assert body["mirl"]["selected"] == FREE_A
    assert body["mirl"]["price_class"] == "FREE"
    assert orouter.calls and orouter.calls[0]["model_id"] == "alpha/model:free"


def test_paid_model_request_is_refused_with_403(live):
    _, orouter, port = live
    status, body = _post(port, "/v1/chat/completions", {
        "model": "gamma/paid-model",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert status == 403
    assert body["error"]["code"] == "policy_blocked"
    assert not orouter.calls, "a refused request must never reach the provider"


def test_unknown_model_is_404(live):
    _, _, port = live
    status, body = _post(port, "/v1/chat/completions", {
        "model": "nope/nothing", "messages": [{"role": "user", "content": "hi"}]})
    assert status == 404


def test_streaming_shim_emits_sse(live):
    _, _, port = live
    body = {"model": "mirl:auto", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = resp.read().decode()
    assert payload.startswith("data: ")
    assert "[DONE]" in payload


def test_unimplemented_endpoint_is_explicit(live):
    _, _, port = live
    status, body = _post(port, "/v1/completions", {"model": "mirl:auto", "prompt": "x"})
    assert status == 501
    assert "not implemented" in body["error"]["message"]


def test_healthz_reports_policy(live):
    _, _, port = live
    status, body = _get(port, "/healthz")
    assert status == 200 and body["ok"] is True
    assert body["policy"]["free_only"] is True


def test_local_token_enforced(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRL_LOCAL_TOKEN", "s3cret-token-value")
    orouter = FakeAdapter("openrouter", script=[("ok", "x")] * 5)
    system = make_system(tmp_path, adapters={"openrouter": orouter})
    add_model(system, FREE_A)
    httpd = serve(system, port=0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, body = _post(port, "/v1/chat/completions",
                             {"model": "mirl:auto", "messages": [{"role": "user", "content": "hi"}]})
        assert status == 401
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps({"model": "mirl:auto",
                             "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json", "X-MIRL-Token": "s3cret-token-value"},
            method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            assert resp.status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_malformed_openai_tool_arguments_become_empty_json_object():
    from mirl.proxy import _openai_message
    msg = _openai_message("", [{"function": {"name": "tool", "arguments": "{not-json"}}])
    assert msg["tool_calls"][0]["function"]["arguments"] == "{}"
