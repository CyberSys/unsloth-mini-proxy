"""Tiny mock of the Unsloth API for testing the proxy without a real model."""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("MOCK_PORT", "8891"))
MODELS_FILE = os.environ.get(
    "MOCK_MODELS", os.path.join(os.path.dirname(__file__), "mock_models.json")
)
REQUIRE_KEY = os.environ.get("MOCK_REQUIRE_KEY", "").strip()
MODELS_DELAY = float(os.environ.get("MOCK_MODELS_DELAY", "0") or 0)
FAIL_MODELS = int(os.environ.get("MOCK_FAIL_MODELS", "0") or 0)

_lock = threading.Lock()
_fail_remaining = FAIL_MODELS
_active_model = None


def models():
    try:
        with open(MODELS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass
    return [
        {"id": "test/model-1", "object": "model", "owned_by": "mock", "context_length": 32768},
        {"id": "test/model-2", "object": "model", "owned_by": "mock", "context_length": 16384},
    ]


def _authorized(handler):
    if not REQUIRE_KEY:
        return True
    auth = handler.headers.get("Authorization", "")
    key = handler.headers.get("x-api-key", "")
    return auth == f"Bearer {REQUIRE_KEY}" or key == REQUIRE_KEY


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _sse(self, events):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for event in events:
            data = f"data: {json.dumps(event)}\n\n".encode()
            self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()
            time.sleep(0.05)
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def do_GET(self):
        global _fail_remaining
        path = self.path.split("?", 1)[0]
        if not _authorized(self):
            self._send(401, {"error": "unauthorized"})
            return
        if path == "/api/liveness":
            self._send(200, {"status": "alive", "service": "mock"})
        elif path == "/api/inference/monitor":
            first = _active_model or models()[0]["id"]
            context = next((m.get("context_length") for m in models() if m["id"] == first), 32768)
            self._send(200, {"status": "ready", "active_model": first, "context_length": context})
        elif path == "/v1/models":
            if MODELS_DELAY:
                time.sleep(MODELS_DELAY)
            with _lock:
                fail = _fail_remaining > 0
                if fail:
                    _fail_remaining -= 1
            if fail:
                self._send(503, {"error": "mock: models temporarily unavailable"})
                return
            self._send(200, {"object": "list", "data": models()})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        global _active_model
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        if not _authorized(self):
            self._send(401, {"error": "unauthorized"})
            return
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        model = payload.get("model") or _active_model or models()[0]["id"]
        stream = bool(payload.get("stream"))
        path = self.path.split("?", 1)[0]
        if path == "/api/inference/load":
            _active_model = payload.get("model_path") or model
            self._send(200, {"status": "loaded", "model": _active_model})
        elif path == "/api/inference/unload":
            _active_model = None
            self._send(200, {"status": "unloaded"})
        elif path == "/v1/chat/completions":
            if stream:
                self._sse(
                    [
                        {
                            "id": "chatcmpl-test",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [
                                {"index": 0, "delta": {"role": "assistant", "content": "OK"}}
                            ],
                        },
                        {
                            "id": "chatcmpl-test",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                    ]
                )
            else:
                self._send(
                    200,
                    {
                        "id": "chatcmpl-test",
                        "object": "chat.completion",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "OK"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )
        elif path == "/v1/responses":
            self._send(
                200,
                {
                    "id": "resp-test",
                    "object": "response",
                    "status": "completed",
                    "model": model,
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "OK"}],
                        }
                    ],
                },
            )
        elif path == "/v1/messages":
            self._send(
                200,
                {
                    "id": "msg-test",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                },
            )
        else:
            self._send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"mock unsloth on 127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
