"""Offline end-to-end tests for the Unsloth mini proxy.

Runs the real proxy process against tests/mock_upstream.py, so no Unsloth
instance, GPU, or API key is needed. Every test uses a throwaway index path;
the production index at ~/.unsloth/studio/unsloth_api_index.json is never
touched.

Usage:
    python tests/run_offline_tests.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROXY = ROOT / "unsloth_mini_proxy.py"
MOCK = ROOT / "tests" / "mock_upstream.py"
MODELS = ROOT / "tests" / "mock_models.json"
PY = sys.executable
KEY = "offline-test-key"

_passed = 0
_failed: list[str] = []


def check(condition: bool, label: str, detail: str = "") -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}" + (f" -- {detail}" if detail else ""))


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def http(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 5,
    headers: dict | None = None,
) -> tuple[int | None, bytes]:
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception as exc:
        return None, str(exc).encode()


def wait_for(url: str, timeout: float = 15, headers: dict | None = None) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, _ = http(url, timeout=2, headers=headers)
        if status == 200:
            return True
        time.sleep(0.2)
    return False


def wait_models(port: int, count: int, timeout: float = 20) -> list[str]:
    deadline = time.time() + timeout
    last: list[str] = []
    while time.time() < deadline:
        status, raw = http(f"http://127.0.0.1:{port}/__proxy/status", timeout=2)
        if status == 200:
            data = json.loads(raw)
            last = data.get("models", [])
            if data.get("model_count") == count and not data.get("refreshing"):
                return last
        time.sleep(0.25)
    return last


def wait_status(port: int, predicate, timeout: float = 20) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        status, raw = http(f"http://127.0.0.1:{port}/__proxy/status", timeout=2)
        if status == 200:
            last = json.loads(raw)
            if predicate(last):
                return last
        time.sleep(0.25)
    return last


def start_mock(port: int, *, delay: float = 0, fail: int = 0, key: str = KEY) -> subprocess.Popen:
    env = os.environ.copy()
    env.update(
        {
            "MOCK_PORT": str(port),
            "MOCK_MODELS": str(MODELS),
            "MOCK_REQUIRE_KEY": key,
            "MOCK_MODELS_DELAY": str(delay),
            "MOCK_FAIL_MODELS": str(fail),
        }
    )
    proc = subprocess.Popen(
        [PY, str(MOCK)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    if not wait_for(
        f"http://127.0.0.1:{port}/api/liveness",
        timeout=10,
        headers={"Authorization": f"Bearer {key}"},
    ):
        proc.terminate()
        raise RuntimeError(f"mock upstream did not start on {port}")
    return proc


def start_proxy(
    port: int,
    upstream: int,
    index: Path,
    log: Path,
    *,
    retry: int = 2,
    refresh_on_start: bool = True,
    timeout: int = 20,
    proxy_timeout: int = 10,
) -> subprocess.Popen:
    env = os.environ.copy()
    env.update(
        {
            "UNSLOTH_PROXY_HOST": "127.0.0.1",
            "UNSLOTH_PROXY_PORT": str(port),
            "UNSLOTH_UPSTREAM": f"http://127.0.0.1:{upstream}",
            "UNSLOTH_PROXY_URL": f"http://127.0.0.1:{port}",
            "UNSLOTH_INDEX_PATH": str(index),
            "UNSLOTH_LOG_PATH": str(log),
            "UNSLOTH_API_KEY": KEY,
            "UNSLOTH_INDEX_TIMEOUT": str(timeout),
            "UNSLOTH_PROXY_TIMEOUT": str(proxy_timeout),
            "UNSLOTH_REFRESH_RETRY": str(retry),
            "UNSLOTH_REFRESH_ON_START": "1" if refresh_on_start else "0",
        }
    )
    proc = subprocess.Popen(
        [PY, str(PROXY), "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    if not wait_for(f"http://127.0.0.1:{port}/health", timeout=15):
        proc.terminate()
        raise RuntimeError(f"proxy did not start on {port}")
    return proc


def stop(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class HangHandler(BaseHTTPRequestHandler):
    """Accepts connections but never answers, like a stuck Unsloth backend."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        time.sleep(30)


def start_hang_upstream(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), HangHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_refresh_and_proxy(tmp: Path) -> None:
    print("\n[1] refresh from mock, index, chat, messages, responses, streaming")
    mock_port = free_port()
    proxy_port = free_port()
    mock = start_mock(mock_port)
    proxy = None
    try:
        index = tmp / "index-1.json"
        proxy = start_proxy(proxy_port, mock_port, index, tmp / "proxy-1.log")

        models = wait_models(proxy_port, 2, timeout=20)
        check(sorted(models) == ["test/model-1", "test/model-2"], "initial refresh fills both models", str(models))
        check(index.exists(), "index file written")

        status, raw = http(f"http://127.0.0.1:{proxy_port}/v1/models")
        body = json.loads(raw)
        check(status == 200 and len(body.get("data", [])) == 2, "GET /v1/models is instant and complete")
        check(body["data"][0].get("context_length", 0) > 0, "models carry context_length")

        status, raw = http(f"http://127.0.0.1:{proxy_port}/health")
        health = json.loads(raw)
        check(
            status == 200 and health.get("models") == 2 and health.get("status") == "ok",
            "GET /health reports the index size",
            str(health),
        )

        status, raw = http(f"http://127.0.0.1:{proxy_port}/__proxy/status")
        status_body = json.loads(raw)
        check(
            status_body.get("api_key_configured") is True
            and status_body.get("proxy_timeout") == 10,
            "/__proxy/status exposes effective settings",
            str(status_body),
        )

        status, raw = http(f"http://127.0.0.1:{proxy_port}/v1/models/test/model-2")
        check(status == 200 and json.loads(raw).get("id") == "test/model-2", "GET /v1/models/{id}")

        status, raw = http(f"http://127.0.0.1:{proxy_port}/v1/models/test/does-not-exist")
        check(status == 404, "unknown model id returns 404")

        status, raw = http(
            f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
            method="POST",
            payload={"model": "test/model-1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
        check(status == 200 and b"OK" in raw, "POST /v1/chat/completions", raw[:200].decode("utf-8", "replace"))

        status, raw = http(
            f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
            method="POST",
            payload={"model": "test/model-1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer client-placeholder-key"},
        )
        check(
            status == 200 and b"OK" in raw,
            "proxy replaces a placeholder client key with UNSLOTH_API_KEY",
            raw[:200].decode("utf-8", "replace"),
        )

        status, raw = http(
            f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
            method="POST",
            payload={
                "model": "test/model-1",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={"Authorization": f"Bearer {KEY}"},
            timeout=10,
        )
        check(status == 200 and b"data:" in raw and b"OK" in raw, "streaming chat is passed through")

        status, raw = http(
            f"http://127.0.0.1:{proxy_port}/v1/messages",
            method="POST",
            payload={"model": "test/model-1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"x-api-key": KEY},
        )
        check(status == 200 and b"msg-test" in raw, "POST /v1/messages with x-api-key")

        status, raw = http(
            f"http://127.0.0.1:{proxy_port}/v1/responses",
            method="POST",
            payload={"model": "test/model-1", "input": "hi"},
            headers={"Authorization": f"Bearer {KEY}"},
        )
        check(status == 200 and b"resp-test" in raw, "POST /v1/responses")

        status, raw = http(
            f"http://127.0.0.1:{proxy_port}/__proxy/load?model=test/model-2", method="POST"
        )
        check(status == 200 and b"loaded" in raw, "POST /__proxy/load")

        status, raw = http(f"http://127.0.0.1:{proxy_port}/__proxy/refresh", method="POST")
        check(status in (200, 202), "POST /__proxy/refresh starts a refresh")
        models = wait_models(proxy_port, 2, timeout=20)
        check(sorted(models) == ["test/model-1", "test/model-2"], "refresh keeps the index consistent")
    finally:
        stop(proxy)
        stop(mock)


def test_cached_index_offline(tmp: Path) -> None:
    print("\n[2] cached index is served while upstream is down")
    dead = free_port()
    proxy_port = free_port()
    index = tmp / "index-cached.json"
    index.write_text(
        json.dumps(
            {
                "schema": 1,
                "updated_at": "2026-01-01T00:00:00+00:00",
                "source": "test",
                "models": [
                    {"id": "cached/model-a", "object": "model", "context_length": 8192},
                    {"id": "cached/model-b", "object": "model", "context_length": 4096},
                ],
            }
        ),
        encoding="utf-8",
    )
    proxy = start_proxy(proxy_port, dead, index, tmp / "proxy-2.log", retry=2, timeout=5)
    try:
        started = time.time()
        status, raw = http(f"http://127.0.0.1:{proxy_port}/v1/models", timeout=3)
        elapsed = time.time() - started
        body = json.loads(raw) if status == 200 else {}
        ids = [m.get("id") for m in body.get("data", [])]
        check(status == 200 and ids == ["cached/model-a", "cached/model-b"], "cached models are served offline", str(ids))
        check(elapsed < 2.0, "cached response is instant", f"{elapsed:.2f}s")
    finally:
        stop(proxy)


def test_instant_start_with_hung_upstream(tmp: Path) -> None:
    print("\n[3] proxy binds instantly while upstream accepts but never answers")
    hang_port = free_port()
    proxy_port = free_port()
    hang = start_hang_upstream(hang_port)
    proxy = None
    try:
        index = tmp / "index-hung.json"
        started = time.time()
        proxy = start_proxy(
            proxy_port,
            hang_port,
            index,
            tmp / "proxy-hung.log",
            retry=0,
            timeout=5,
            proxy_timeout=1,
        )
        elapsed = time.time() - started
        check(elapsed < 3.0, "proxy binds before the upstream answers", f"{elapsed:.2f}s")
        status, raw = http(f"http://127.0.0.1:{proxy_port}/v1/models", timeout=2)
        ids = [m.get("id") for m in json.loads(raw).get("data", [])] if status == 200 else []
        check(status == 200 and len(ids) == 1, "fallback model is served while upstream hangs", str(ids))
        status, raw = http(f"http://127.0.0.1:{proxy_port}/__proxy/status", timeout=2)
        state = json.loads(raw) if status == 200 else {}
        check(state.get("model_count") == 1, "status works while a refresh is stuck", str(state))
        request_started = time.time()
        status, raw = http(f"http://127.0.0.1:{proxy_port}/api/liveness", timeout=5)
        request_elapsed = time.time() - request_started
        check(
            status == 504 and request_elapsed < 3.0,
            "a hung upstream request ends with 504 after UNSLOTH_PROXY_TIMEOUT",
            f"status={status}, {request_elapsed:.2f}s, {raw[:120]!r}",
        )
    finally:
        stop(proxy)
        hang.shutdown()
        hang.server_close()


def test_restart_same_port(tmp: Path) -> None:
    print("\n[4] immediate restart on the same port")
    dead = free_port()
    proxy_port = free_port()
    index = tmp / "index-restart.json"
    first = start_proxy(
        proxy_port,
        dead,
        index,
        tmp / "proxy-restart-1.log",
        retry=0,
        timeout=2,
        refresh_on_start=False,
    )
    stop(first)
    second = None
    try:
        second = start_proxy(
            proxy_port,
            dead,
            index,
            tmp / "proxy-restart-2.log",
            retry=0,
            timeout=2,
            refresh_on_start=False,
        )
        status, _raw = http(f"http://127.0.0.1:{proxy_port}/health", timeout=3)
        check(status == 200, "proxy rebinds the same port immediately")
    finally:
        stop(second)


def test_retry_after_upstream_starts(tmp: Path) -> None:
    print("\n[5] failed refresh retries until Unsloth comes up")
    mock_port = free_port()
    proxy_port = free_port()
    index = tmp / "index-retry.json"
    proxy = start_proxy(proxy_port, mock_port, index, tmp / "proxy-3.log", retry=2, timeout=10)
    mock = None
    try:
        status, raw = http(f"http://127.0.0.1:{proxy_port}/v1/models", timeout=3)
        check(status == 200 and len(json.loads(raw).get("data", [])) >= 1, "fallback model is served before upstream exists")

        mock = start_mock(mock_port)
        models = wait_models(proxy_port, 2, timeout=25)
        check(sorted(models) == ["test/model-1", "test/model-2"], "retry fills the index after upstream starts", str(models))
    finally:
        stop(proxy)
        stop(mock)


def test_cli_refresh_without_proxy(tmp: Path) -> None:
    print("\n[6] CLI refresh works with the proxy stopped")
    mock_port = free_port()
    dead = free_port()
    mock = start_mock(mock_port)
    try:
        index = tmp / "index-cli.json"
        env = os.environ.copy()
        env.update(
            {
                "UNSLOTH_PROXY_URL": f"http://127.0.0.1:{dead}",
                "UNSLOTH_UPSTREAM": f"http://127.0.0.1:{mock_port}",
                "UNSLOTH_INDEX_PATH": str(index),
                "UNSLOTH_LOG_PATH": str(tmp / "proxy-4.log"),
                "UNSLOTH_API_KEY": KEY,
                "UNSLOTH_INDEX_TIMEOUT": "10",
            }
        )
        result = subprocess.run(
            [PY, str(PROXY), "refresh"],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        check(result.returncode == 0, "refresh exits 0", result.stderr + result.stdout)
        check("index updated: 2 models" in result.stdout, "refresh reports 2 models", result.stdout)
        data = json.loads(index.read_text(encoding="utf-8"))
        check(len(data.get("models", [])) == 2, "CLI wrote the index")
    finally:
        stop(mock)


def main() -> int:
    if not PROXY.exists() or not MOCK.exists():
        print(f"missing files: {PROXY} / {MOCK}")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="unsloth-proxy-tests-"))
    print(f"workspace: {tmp}")
    print(f"python: {PY}")
    try:
        test_refresh_and_proxy(tmp)
        test_cached_index_offline(tmp)
        test_instant_start_with_hung_upstream(tmp)
        test_restart_same_port(tmp)
        test_retry_after_upstream_starts(tmp)
        test_cli_refresh_without_proxy(tmp)
    finally:
        print(f"\nartifacts kept in {tmp}")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for item in _failed:
            print(f"  - {item}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
