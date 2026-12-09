"""Unsloth Studio OpenAI-compatible shim with a persistent model index.

Serves GET /v1/models instantly from a local index, refreshes that index from
Unsloth's own /v1/models in the background, overlays the currently loaded
model, proxies chat/completions, responses and messages, and exposes CLI
commands for refresh/list/status/load/unload.

Index: ~/.unsloth/studio/unsloth_api_index.json
Log:   ~/.unsloth/studio/logs/unsloth_api_proxy.log
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "2.3.0"
PROXY_HOST = os.environ.get("UNSLOTH_PROXY_HOST", "0.0.0.0")
PROXY_PORT = int(os.environ.get("UNSLOTH_PROXY_PORT", "8890"))
UPSTREAM = os.environ.get("UNSLOTH_UPSTREAM", "http://127.0.0.1:8888").rstrip("/")
PROXY_URL = os.environ.get("UNSLOTH_PROXY_URL", f"http://127.0.0.1:{PROXY_PORT}").rstrip("/")
REFRESH_TIMEOUT = int(os.environ.get("UNSLOTH_INDEX_TIMEOUT", "1800"))
PROXY_TIMEOUT = int(os.environ.get("UNSLOTH_PROXY_TIMEOUT", "600"))
REFRESH_RETRY = int(os.environ.get("UNSLOTH_REFRESH_RETRY", "90"))
REFRESH_ON_START = os.environ.get("UNSLOTH_REFRESH_ON_START", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

STUDIO_DIR = Path(os.path.expanduser("~/.unsloth/studio"))
INDEX_PATH = Path(os.environ.get("UNSLOTH_INDEX_PATH", str(STUDIO_DIR / "unsloth_api_index.json")))
LOG_PATH = Path(os.environ.get("UNSLOTH_LOG_PATH", str(STUDIO_DIR / "logs" / "unsloth_api_proxy.log")))

DEFAULT_MODEL = os.environ.get("UNSLOTH_DEFAULT_MODEL", "prism-ml/Ternary-Bonsai-2.5-27B-GGUF:Q2_0")
DEFAULT_CONTEXT = int(os.environ.get("UNSLOTH_DEFAULT_CONTEXT", "71168"))

_index_lock = threading.RLock()
_state_lock = threading.Lock()
_retry_event = threading.Event()
_index = {"schema": 1, "updated_at": None, "source": f"{UPSTREAM}/v1/models", "models": []}
_state = {
    "refreshing": False,
    "last_started": None,
    "last_finished": None,
    "last_error": None,
    "last_count": 0,
    "last_duration": None,
    "active_model": None,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(message: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 5 * 1024 * 1024:
                os.replace(LOG_PATH, LOG_PATH.with_name(LOG_PATH.name + ".1"))
        except OSError:
            pass
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def _console(message: str) -> None:
    try:
        print(message, flush=True)
    except Exception:
        pass


def api_key() -> str:
    value = os.environ.get("UNSLOTH_API_KEY", "")
    if value:
        return value
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            i = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                i += 1
                if name == "UNSLOTH_API_KEY":
                    return val
    except Exception:
        pass
    return ""


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    key = api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def http_json(url: str, method: str = "GET", payload=None, timeout: int = 30):
    data = None
    headers = _headers()
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            try:
                return response.status, json.loads(raw.decode("utf-8"))
            except Exception:
                return response.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(body)
        except Exception:
            pass
        return exc.code, body
    except Exception as exc:
        return None, str(exc)


def _load_index() -> None:
    global _index
    if not INDEX_PATH.exists():
        return
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            with _index_lock:
                _index = data
            log(f"index loaded: {len(data['models'])} models")
    except Exception as exc:
        log(f"index load failed: {exc!r}")


def _save_index() -> None:
    with _index_lock:
        snapshot = json.loads(json.dumps(_index))
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_name(INDEX_PATH.name + ".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, INDEX_PATH)


def _normalize_model(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    mid = raw.get("id")
    if not isinstance(mid, str) or not mid.strip():
        return None
    context = raw.get("context_length") or raw.get("max_model_len") or DEFAULT_CONTEXT
    try:
        context_int = int(context)
    except (TypeError, ValueError):
        context_int = DEFAULT_CONTEXT
    return {
        "id": mid,
        "object": "model",
        "created": raw.get("created", 0) or 0,
        "owned_by": raw.get("owned_by", "unsloth") or "unsloth",
        "context_length": context_int,
        "max_model_len": context_int,
    }


def _merge_models(models: list[dict], active_model: str | None = None, context: int | None = None) -> list[dict]:
    merged: dict[str, dict] = {}
    for item in models:
        model = _normalize_model(item)
        if model:
            merged[model["id"]] = model
    if active_model:
        if active_model not in merged:
            model = _normalize_model({"id": active_model, "context_length": context or DEFAULT_CONTEXT})
            if model:
                merged[active_model] = model
        elif context:
            merged[active_model]["context_length"] = int(context)
            merged[active_model]["max_model_len"] = int(context)
    return list(merged.values())


def refresh_active_model() -> str | None:
    status, body = http_json(f"{UPSTREAM}/api/inference/monitor", timeout=3)
    if status == 200 and isinstance(body, dict):
        active = body.get("active_model") or body.get("model")
        context = body.get("context_length")
        if isinstance(active, str) and active:
            with _state_lock:
                _state["active_model"] = active
            with _index_lock:
                ids = {m.get("id") for m in _index.get("models", [])}
            if active not in ids or context:
                with _index_lock:
                    current = list(_index.get("models", []))
                    _index["models"] = _merge_models(current, active, context)
                    if not _index.get("updated_at"):
                        _index["updated_at"] = _now()
                try:
                    _save_index()
                except Exception as exc:
                    log(f"index save failed: {exc!r}")
            return active
    return None


def fetch_upstream_models() -> list[dict]:
    status, body = http_json(f"{UPSTREAM}/v1/models", timeout=REFRESH_TIMEOUT)
    if status != 200:
        raise RuntimeError(f"unsloth /v1/models returned {status}: {str(body)[:300]}")
    if isinstance(body, list):
        data = body
    elif isinstance(body, dict):
        data = body.get("data")
    else:
        data = None
    if not isinstance(data, list) or not data:
        raise RuntimeError("unsloth /v1/models returned an empty model list")
    models = [m for m in (_normalize_model(item) for item in data) if m]
    if not models:
        raise RuntimeError("unsloth /v1/models returned no usable models")
    return models


def refresh_worker() -> None:
    with _state_lock:
        if _state["refreshing"]:
            return
        _state["refreshing"] = True
        _state["last_started"] = _now()
        _state["last_error"] = None
    started = time.time()
    error: str | None = None
    log("index refresh started")
    try:
        active = refresh_active_model()
        models = fetch_upstream_models()
        merged = _merge_models(models, active)
        with _index_lock:
            _index["models"] = merged
            _index["updated_at"] = _now()
            _index["source"] = f"{UPSTREAM}/v1/models"
        _save_index()
        with _state_lock:
            _state["last_count"] = len(merged)
            _state["last_error"] = None
        log(f"index refresh finished: {len(merged)} models in {time.time() - started:.1f}s")
    except Exception as exc:
        error = str(exc)
        with _state_lock:
            _state["last_error"] = error
        log(f"index refresh failed: {exc!r}")
    finally:
        with _state_lock:
            _state["refreshing"] = False
            _state["last_finished"] = _now()
            _state["last_duration"] = round(time.time() - started, 1)
        if error:
            _retry_event.set()
        else:
            _retry_event.clear()


def start_refresh() -> bool:
    with _state_lock:
        if _state["refreshing"]:
            return False
    threading.Thread(target=refresh_worker, name="index-refresh", daemon=True).start()
    return True


def retry_loop() -> None:
    """Keep retrying a failed refresh so a late-starting Unsloth eventually fills the index."""
    while True:
        _retry_event.wait()
        if REFRESH_RETRY <= 0:
            _retry_event.clear()
            continue
        time.sleep(REFRESH_RETRY)
        if not _retry_event.is_set():
            continue
        _retry_event.clear()
        if start_refresh():
            log(f"index refresh retry started after {REFRESH_RETRY}s")


def initial_refresh() -> None:
    if not REFRESH_ON_START:
        log("initial index refresh disabled by UNSLOTH_REFRESH_ON_START")
        return
    # Both probes are short and run in this background thread; the HTTP server
    # is already accepting requests by the time they execute.
    active = refresh_active_model()
    if active:
        log(f"active model from monitor: {active}")
    status, _body = http_json(f"{UPSTREAM}/api/liveness", timeout=3)
    if status != 200:
        log("upstream is not ready; index refresh will retry")
    if start_refresh():
        log("initial index refresh started")
    else:
        log("initial index refresh skipped (already running)")


def model_list() -> list[dict]:
    with _index_lock:
        models = list(_index.get("models", []))
    if not models:
        fallback = _normalize_model({"id": DEFAULT_MODEL})
        models = [fallback] if fallback else []
    return models


def index_status() -> dict:
    with _index_lock:
        models = list(_index.get("models", []))
        updated = _index.get("updated_at")
    with _state_lock:
        state = dict(_state)
    return {
        "version": VERSION,
        "pid": os.getpid(),
        "proxy": PROXY_URL,
        "upstream": UPSTREAM,
        "api_key_configured": bool(api_key()),
        "index_path": str(INDEX_PATH),
        "index_updated_at": updated,
        "model_count": len(models),
        "models": [m.get("id") for m in models],
        "index_timeout": REFRESH_TIMEOUT,
        "proxy_timeout": PROXY_TIMEOUT,
        "refresh_on_start": REFRESH_ON_START,
        "retry_seconds": REFRESH_RETRY,
        **state,
    }


def _is_loopback(addr: str) -> bool:
    return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = f"UnslothShim/{VERSION}"

    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, code: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _control_allowed(self) -> bool:
        if _is_loopback(self.client_address[0]):
            return True
        self._json(403, {"error": "control endpoints are loopback-only"})
        return False

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            self._json(
                200,
                {
                    "status": "ok",
                    "version": VERSION,
                    "models": len(model_list()),
                    "upstream": UPSTREAM,
                },
            )
            return
        if path == "/v1/models":
            self._json(200, {"object": "list", "data": model_list()})
            return
        if path.startswith("/v1/models/"):
            wanted = urllib.parse.unquote(path[len("/v1/models/") :])
            for model in model_list():
                if model.get("id") == wanted:
                    self._json(200, model)
                    return
            self._json(404, {"error": {"message": "model not found", "type": "invalid_request_error"}})
            return
        if path == "/__proxy/status":
            if self._control_allowed():
                self._json(200, index_status())
            return
        if path == "/__proxy/refresh/status":
            if self._control_allowed():
                with _state_lock:
                    self._json(200, dict(_state))
            return
        if path == "/__proxy/refresh":
            if self._control_allowed():
                started = start_refresh()
                self._json(202, {"status": "refreshing", "started": started})
            return
        if path == "/__proxy/load":
            if self._control_allowed():
                model = (query.get("model") or [""])[0]
                if not model:
                    self._json(400, {"error": "model query parameter required"})
                    return
                status, body = http_json(
                    f"{UPSTREAM}/api/inference/load",
                    method="POST",
                    payload={"model_path": model, "max_seq_length": 0, "use_saved_settings": True},
                    timeout=REFRESH_TIMEOUT,
                )
                self._json(status or 502, body if isinstance(body, (dict, list)) else {"result": body})
            return
        if path == "/__proxy/unload":
            if self._control_allowed():
                model = (query.get("model") or [""])[0]
                if not model:
                    with _state_lock:
                        model = _state.get("active_model") or ""
                if not model:
                    self._json(400, {"error": "no active model known; pass ?model="})
                    return
                status, body = http_json(
                    f"{UPSTREAM}/api/inference/unload",
                    method="POST",
                    payload={"model_path": model, "force_cancel_active": True},
                    timeout=REFRESH_TIMEOUT,
                )
                self._json(status or 502, body if isinstance(body, (dict, list)) else {"result": body})
            return
        self._proxy()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/__proxy/"):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.do_GET()
            return
        self._proxy()

    def _upstream_headers(self) -> dict[str, str]:
        key = api_key()
        skip = {
            "host",
            "content-length",
            "connection",
            "accept-encoding",
            "transfer-encoding",
            "expect",
        }
        if key:
            # Never forward a client-side placeholder key: Unsloth expects the
            # real key, and some clients are configured with a dummy one.
            skip.update({"authorization", "x-api-key"})
        headers: dict[str, str] = {}
        for header, value in self.headers.items():
            if header.lower() not in skip:
                headers[header] = value
        if key:
            headers["Authorization"] = f"Bearer {key}"
            headers["x-api-key"] = key
        headers["Connection"] = "close"
        return headers

    def _proxy(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        parsed = urllib.parse.urlsplit(UPSTREAM)
        host = parsed.hostname or "127.0.0.1"
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(
                host, parsed.port or 443, timeout=PROXY_TIMEOUT
            )
        else:
            conn = http.client.HTTPConnection(
                host, parsed.port or 80, timeout=PROXY_TIMEOUT
            )
        headers = self._upstream_headers()
        if body is not None:
            headers["Content-Length"] = str(len(body))
        started = False
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            response = conn.getresponse()
            self.send_response(response.status)
            for header, value in response.getheaders():
                if header.lower() in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                    continue
                self.send_header(header, value)
            content_length = response.getheader("Content-Length")
            if content_length:
                self.send_header("Content-Length", content_length)
            else:
                self.send_header("Connection", "close")
            self._cors()
            self.end_headers()
            started = True
            self.close_connection = True
            while True:
                chunk = response.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except TimeoutError:
            log(
                f"upstream timeout {self.command} "
                f"{urllib.parse.urlsplit(self.path).path} after {PROXY_TIMEOUT}s"
            )
            if not started:
                try:
                    self._json(
                        504,
                        {
                            "error": {
                                "message": (
                                    f"unsloth upstream did not answer within {PROXY_TIMEOUT}s; "
                                    "restart Unsloth or raise UNSLOTH_PROXY_TIMEOUT"
                                ),
                                "type": "proxy_timeout",
                            }
                        },
                    )
                except Exception:
                    pass
        except Exception as exc:
            log(
                f"upstream error {self.command} "
                f"{urllib.parse.urlsplit(self.path).path}: {exc!r}"
            )
            if not started:
                try:
                    self._json(
                        502,
                        {
                            "error": {
                                "message": f"unsloth upstream error: {exc}",
                                "type": "proxy_error",
                            }
                        },
                    )
                except Exception:
                    pass
        finally:
            conn.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # SO_REUSEADDR on Windows lets a second process bind the same port, so it
    # stays off there; on POSIX it makes restarts safe while sockets linger.
    allow_reuse_address = os.name != "nt"


def serve() -> None:
    _load_index()
    if not _index.get("models"):
        with _index_lock:
            fallback = _normalize_model({"id": DEFAULT_MODEL})
            _index["models"] = [fallback] if fallback else []
        try:
            _save_index()
        except Exception as exc:
            log(f"fallback index save failed: {exc!r}")
    try:
        server = Server((PROXY_HOST, PROXY_PORT), Handler)
    except OSError as exc:
        log(f"failed to bind {PROXY_HOST}:{PROXY_PORT}: {exc!r}")
        _console(f"Cannot listen on {PROXY_HOST}:{PROXY_PORT}: {exc}")
        _console("Is another unsloth-proxy instance already running?")
        raise SystemExit(1)
    log(f"listening on http://{PROXY_HOST}:{PROXY_PORT}/v1 -> {UPSTREAM}")
    _console(f"Unsloth shim {VERSION} on http://{PROXY_HOST}:{PROXY_PORT}/v1 -> {UPSTREAM}")
    # Background work starts only after the socket is bound: /health and
    # /v1/models answer immediately even when Unsloth is down or hung.
    threading.Thread(target=retry_loop, name="refresh-retry", daemon=True).start()
    threading.Thread(target=initial_refresh, name="initial-refresh", daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        log("proxy stopped")


def _get_json(url: str, timeout: int = 10):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        return None, str(exc)


def _post_json(url: str, timeout: int = 10):
    request = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return None, str(exc)


def cli_refresh() -> int:
    status, _body = _get_json(f"{PROXY_URL}/__proxy/status")
    if status == 200:
        code, _ = _post_json(f"{PROXY_URL}/__proxy/refresh")
        if code not in (200, 202):
            print(f"refresh failed to start: {code}")
            return 1
        print("refreshing model index (this can take several minutes)...", flush=True)
        started_at = time.time()
        deadline = started_at + REFRESH_TIMEOUT + 120
        next_note = started_at + 30
        while time.time() < deadline:
            code, state = _get_json(f"{PROXY_URL}/__proxy/refresh/status")
            if code == 200 and isinstance(state, dict) and not state.get("refreshing"):
                if state.get("last_error"):
                    print(f"refresh error: {state['last_error']}")
                    return 1
                print(f"index updated: {state.get('last_count', 0)} models")
                return cli_list()
            if isinstance(state, dict) and state.get("refreshing") and time.time() >= next_note:
                print(f"  ... still refreshing ({int(time.time() - started_at)}s)", flush=True)
                next_note = time.time() + 30
            time.sleep(5)
        print("refresh timed out")
        return 1
    print("proxy is not running; refreshing index directly (this can take several minutes)...", flush=True)
    _load_index()
    refresh_worker()
    with _state_lock:
        error = _state.get("last_error")
        count = _state.get("last_count")
    if error:
        print(f"refresh error: {error}")
        return 1
    print(f"index updated: {count} models")
    return cli_list()


def cli_list() -> int:
    status, body = _get_json(f"{PROXY_URL}/v1/models", timeout=15)
    if status == 200 and isinstance(body, dict):
        models = body.get("data", [])
    else:
        _load_index()
        models = _index.get("models", [])
    for model in models:
        print(model.get("id"))
    return 0


def cli_status() -> int:
    status, body = _get_json(f"{PROXY_URL}/__proxy/status")
    if status == 200:
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 0
    _load_index()
    with _index_lock:
        print(
            json.dumps(
                {
                    "proxy": PROXY_URL,
                    "proxy_running": False,
                    "index_path": str(INDEX_PATH),
                    "index_updated_at": _index.get("updated_at"),
                    "model_count": len(_index.get("models", [])),
                    "models": [m.get("id") for m in _index.get("models", [])],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


def cli_load(model: str) -> int:
    status, _body = _get_json(f"{PROXY_URL}/__proxy/status")
    if status != 200:
        print("proxy is not running; start it first with `unsloth-proxy serve`")
        return 1
    url = f"{PROXY_URL}/__proxy/load?model={urllib.parse.quote(model, safe='')}"
    print(f"loading {model} (can take several minutes)...", flush=True)
    request = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=REFRESH_TIMEOUT + 60) as response:
            print(response.read().decode("utf-8", "replace"))
        return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", "replace"))
        return 1
    except Exception as exc:
        print(f"load failed: {exc}")
        return 1


def cli_unload(model: str | None) -> int:
    status, _body = _get_json(f"{PROXY_URL}/__proxy/status")
    if status != 200:
        print("proxy is not running; start it first with `unsloth-proxy serve`")
        return 1
    url = f"{PROXY_URL}/__proxy/unload"
    if model:
        url += f"?model={urllib.parse.quote(model, safe='')}"
    request = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=REFRESH_TIMEOUT + 60) as response:
            print(response.read().decode("utf-8", "replace"))
        return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", "replace"))
        return 1
    except Exception as exc:
        print(f"unload failed: {exc}")
        return 1


def main() -> int:
    args = sys.argv[1:]
    command = args[0].lower() if args else "serve"
    if command in ("serve", "run", "start"):
        serve()
        return 0
    if command == "refresh":
        return cli_refresh()
    if command in ("list", "models"):
        return cli_list()
    if command == "status":
        return cli_status()
    if command == "load":
        if len(args) < 2:
            print("usage: unsloth-proxy load <model-id>")
            return 2
        return cli_load(args[1])
    if command == "unload":
        return cli_unload(args[1] if len(args) > 1 else None)
    if command in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if command in ("-v", "--version", "version"):
        print(VERSION)
        return 0
    print(f"unknown command: {command}\n")
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
