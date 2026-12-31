"""Loopback-only threaded HTTP server with same-origin enforcement and CSP headers."""

from __future__ import annotations

import json
import os
import socket
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import synapse_core.core.engine as engine_mod
import synapse_core.providers.http as http_mod
import synapse_core.web.lock as lock_mod
import synapse_core.web.routes as routes_mod
from synapse_core.common import get_data_dir, get_repo_root

ROOT = get_repo_root()
PORT = int(os.getenv("SYNAPSE_PORT", "8787"))
BASE = f"http://127.0.0.1:{PORT}"
DATA = get_data_dir()
ASSETS = routes_mod.ASSETS


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    root_dir: Path = ROOT

    def log_message(self, fmt: str, *args: Any) -> None:
        if args:
            req = str(args[0])
            if req.startswith(("GET /api/state ", "GET /api/state?", "GET /api/perf ", "GET /api/perf?")):
                return
        super().log_message(fmt, *args)

    def send(
        self,
        status: int,
        value: Any = None,
        mime: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> None:
        if status in (204, 304) or value is None:
            payload = b""
        else:
            payload = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self._last_status = int(status)
        self._last_resp_bytes = len(payload)
        self.send_response(status)
        if status not in (204, 304):
            ct = mime + "; charset=utf-8" if (mime.startswith("text/") or mime == "application/json") else mime
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        for hk, hv in (headers or {}).items():
            self.send_header(hk, hv)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _read_json_body(self, path: str) -> dict[str, Any]:
        size = int(self.headers.get("Content-Length", "0"))
        if path == "/api/research/import":
            max_size = 35_000_000
        elif path == "/api/plans/import":
            max_size = 512000
        else:
            max_size = 150000
        if self.headers.get_content_type() != "application/json" or not 0 < size <= max_size:
            raise ValueError(f"需要 JSON 请求体，最大 {max_size // 1000} KB")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("需要 JSON 对象")
        return data

    def dispatch(self) -> None:
        req_start = time.perf_counter()
        self._last_status = 500
        self._last_resp_bytes = 0
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)
        engine = self.server.engine  # type: ignore[attr-defined]

        try:
            port = getattr(self.server, "server_port", PORT)
            host = self.headers.get("Host")
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get(
                "Origin", f"http://{host}"
            ) != f"http://{host}":
                self.send(403, {"error": "仅允许本机同源访问"})
                return

            try:
                if self.command == "GET":
                    handled = routes_mod.handle_get(self, path, qs, engine, self.root_dir)
                else:
                    data = self._read_json_body(path)
                    handled = routes_mod.handle_post(self, path, data, engine)
                if not handled:
                    self.send(404, {"error": "路径不存在"})
            except (ValueError, OverflowError, RecursionError) as exc:
                self.send(400, {"error": str(exc)})
            except KeyError as exc:
                msg = str(exc.args[0]) if exc.args else "任务不存在"
                self.send(404, {"error": msg})
        finally:
            perf = getattr(engine, "perf", None)
            if perf is not None:
                elapsed_ms = (time.perf_counter() - req_start) * 1000.0
                perf.record_http(
                    self.command,
                    path,
                    self._last_status,
                    elapsed_ms,
                    self._last_resp_bytes,
                    not_modified=(self._last_status == 304),
                )

    do_GET = do_POST = dispatch


def serve(open_page: bool, *, port: int = PORT, data_dir: Path | None = None) -> None:
    """Start the Synapse loopback HTTP server and background workers."""
    base_url = f"http://127.0.0.1:{port}"
    target_data = data_dir or DATA
    try:
        server = LocalServer(("127.0.0.1", port), Handler)
    except OSError:
        try:
            state = http_mod.request_json(base_url + "/api/state", timeout=3)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f"无法启动 Synapse，请检查端口 {port}") from exc
        if not {"tasks", "profiles", "model", "jev"}.issubset(state):
            raise RuntimeError(f"端口 {port} 已被占用")
        print(f"Synapse 已在运行 {base_url}")
        if open_page:
            webbrowser.open(base_url)
        return
    with server, lock_mod.workspace_lock(target_data):
        engine = engine_mod.Engine(target_data / "tasks.sqlite3")
        server.engine = engine  # type: ignore[attr-defined]
        engine.start()
        print(f"Synapse  {base_url}   Ctrl+C 停止服务", flush=True)
        if open_page:
            webbrowser.open(base_url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            engine.stop()
