"""A stub Ollama server for offline demos and integration smoke tests.

It implements just enough of the documented Ollama API to exercise MIRL end to end
without a GPU: GET /api/version, GET /api/tags, POST /api/show, GET /api/ps,
POST /api/chat.

Run:  python tools/stub_ollama.py --port 11436
"""
from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = [
    {"name": "heretic-obliterated:standalone", "model": "heretic-obliterated:standalone",
     "size": 2_500_000_000, "digest": "stub",
     "details": {"format": "gguf", "family": "qwen3", "parameter_size": "4.0B",
                 "quantization_level": "Q4_K_M"}},
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):        # keep the demo quiet
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/version":
            self._send({"version": "0.0.0-stub"})
        elif self.path == "/api/tags":
            self._send({"models": MODELS})
        elif self.path == "/api/ps":
            self._send({"models": [{"model": MODELS[0]["model"],
                                   "expires_at": "2099-01-01T00:00:00Z"}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/api/show":
            self._send({
                "details": MODELS[0]["details"],
                "capabilities": ["completion", "tools"],
                "model_info": {"general.architecture": "qwen3", "qwen3.context_length": 4096},
                "parameters": "num_ctx 4096",
            })
        elif self.path == "/api/chat":
            last = (payload.get("messages") or [{}])[-1].get("content", "")
            text = ("ANSWER: 150" if "litres" in last else
                    '{"model": "unit-test", "verdict": "pass", "score": 7}' if "JSON" in last else
                    "local stub answer")
            self._send({
                "model": payload.get("model"), "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "message": {"role": "assistant", "content": text},
                "done": True, "done_reason": "stop",
                "prompt_eval_count": 32, "eval_count": 16,
                "options": payload.get("options"),
            })
        else:
            self._send({"error": "not found"}, 404)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=11436)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"stub ollama on http://{args.host}:{args.port}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
