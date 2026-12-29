"""Synapse desktop launcher, loopback API and CLI entry point."""

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
PORT = int(os.getenv("SYNAPSE_PORT", "8787"))
BASE = f"http://127.0.0.1:{PORT}"
DATA = Path(os.getenv("SYNAPSE_DATA", ROOT / ".synapse"))
ASSETS = {
    "/": ("index.html", "text/html"),
    "/index.html": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/providers.js": ("providers.js", "text/javascript"),
    "/providers.css": ("providers.css", "text/css"),
    "/research.js": ("research.js", "text/javascript"),
    "/research.css": ("research.css", "text/css"),
    "/monitor.js": ("monitor.js", "text/javascript"),
    "/monitor.css": ("monitor.css", "text/css"),
}


@contextmanager
def workspace_lock():
    """Only the owning service may recover interrupted tasks in this database."""
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "server.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"已有 Synapse 服务使用 {DATA}") from exc
        yield


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if args:
            req = str(args[0])
            if req.startswith(("GET /api/state ", "GET /api/state?", "GET /api/perf ", "GET /api/perf?")):
                return
        super().log_message(fmt, *args)

    def send(self, status, value=None, mime="application/json", headers=None):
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
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for hk, hv in (headers or {}).items():
            self.send_header(hk, hv)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def dispatch(self):
        import providers

        req_start = time.perf_counter()
        self._last_status = 500
        self._last_resp_bytes = 0
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)
        engine = self.server.engine

        try:
            port = getattr(self.server, "server_port", PORT)
            host = self.headers.get("Host")
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get(
                    "Origin", f"http://{host}") != f"http://{host}":
                return self.send(403, {"error": "仅允许本机同源访问"})

            def qget(name, default=None):
                vals = qs.get(name)
                return vals[0].strip() if vals and vals[0].strip() else default

            def qint(name, default=None, lo=None, hi=None):
                raw = qget(name)
                if raw is None:
                    return default
                try:
                    val = int(raw)
                except ValueError as exc:
                    raise ValueError(f"查询参数 {name} 必须是整数") from exc
                if lo is not None and val < lo:
                    raise ValueError(f"查询参数 {name} 不能小于 {lo}")
                if hi is not None and val > hi:
                    raise ValueError(f"查询参数 {name} 不能大于 {hi}")
                return val

            def analytics_filters():
                out = {}
                for key in ("project", "model", "kind", "strategy", "experiment"):
                    val = qget(key)
                    if val is not None:
                        out[key] = val
                days = qint("days", None, lo=0, hi=3650)
                if days is not None and days > 0:
                    out["days"] = days
                return out

            try:
                if self.command == "GET":
                    if path == "/favicon.ico":
                        return self.send(204)
                    if path in ASSETS:
                        name, mime = ASSETS[path]
                        return self.send(200, (ROOT / "web" / name).read_bytes(), mime)
                    if path == "/api/state":
                        since_ver = qint("since_version", None, lo=0)
                        wait_raw = qget("wait")
                        if since_ver is not None and wait_raw is not None:
                            try:
                                wait_sec = float(wait_raw)
                            except ValueError as exc:
                                raise ValueError("查询参数 wait 必须是数字") from exc
                            if wait_sec < 0 or wait_sec > 10:
                                raise ValueError("查询参数 wait 必须在 0 至 10 秒之间")
                            if wait_sec > 0 and hasattr(engine, "wait_for_state_change"):
                                engine.wait_for_state_change(since_ver, timeout=wait_sec)
                        state_data = engine.state()
                        state_bytes = json.dumps(state_data, ensure_ascii=False).encode("utf-8")
                        etag = '"' + hashlib.sha256(state_bytes).hexdigest()[:24] + '"'
                        inm = (self.headers.get("If-None-Match") or "").strip()
                        inm_tags = [t.strip() for t in inm.split(",")] if inm else []
                        if inm and (inm == etag or etag in inm_tags or inm == "*"):
                            return self.send(304, b"", mime="application/json", headers={"ETag": etag})
                        return self.send(200, state_bytes, mime="application/json", headers={"ETag": etag})
                    if path == "/api/perf":
                        sample_raw = (qget("sample", "1") or "1").lower()
                        sample_hw = sample_raw not in ("0", "false", "no")
                        return self.send(200, engine.perf_snapshot(sample_hw=sample_hw))
                    if path == "/api/providers":
                        with engine.connect() as db:
                            config = providers.load(db)
                        return self.send(200, providers.public(config))
                    if path == "/api/analytics":
                        return self.send(200, engine.analytics(analytics_filters()))
                    if path == "/api/analytics/export":
                        fmt = (qget("format", "json") or "json").lower()
                        mime, filename, payload = engine.export_analytics(fmt=fmt, filters=analytics_filters())
                        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
                        return self.send(
                            200,
                            payload,
                            mime=mime,
                            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
                        )
                    if path == "/api/escalations":
                        items = engine.list_escalations(
                            status=qget("status"),
                            project=qget("project"),
                            limit=qint("limit", 50, lo=1, hi=500),
                        )
                        open_count = sum(1 for item in items if item.get("status") == "open")
                        return self.send(200, {"escalations": items, "open_count": open_count})
                    if path == "/api/events":
                        events = engine.recent_events(
                            limit=qint("limit", 50, lo=1, hi=500),
                            task_id=qint("task_id", None, lo=1),
                            level=qget("level"),
                            event_type=qget("event_type"),
                        )
                        return self.send(200, {"events": events})
                    if path == "/api/plans":
                        proj = qget("project")
                        plans = engine.list_plans(project=proj, status=qget("status"), level=qget("level"))
                        req_status = qget("request_status", "open")
                        requests = engine.list_plan_requests(status=req_status, project=proj)
                        return self.send(200, {"plans": plans, "requests": requests})
                    if path == "/api/plans/buffer":
                        return self.send(
                            200,
                            engine.buffer_status(
                                project=qget("project"),
                                target=qint("target", 10, lo=0, hi=500),
                                low_watermark=qint("low_watermark", 3, lo=0, hi=500),
                            ),
                        )
                    if path == "/api/adrs":
                        adrs = engine.list_adrs(
                            project=qget("project"),
                            limit=qint("limit", 100, lo=1, hi=500),
                        )
                        return self.send(200, {"adrs": adrs})
                    if path == "/api/alpha/settings":
                        import alpha_research
                        with engine.connect(True) as db:
                            settings = alpha_research.get_alpha_settings(db)
                        settings["hardware"] = alpha_research.hardware_profile()
                        return self.send(200, settings)
                    if path == "/api/research/packages":
                        import alpha_research
                        store = alpha_research.ResearchStore(engine.path.parent / "research.sqlite3")
                        pkgs = store.list_packages(
                            install_id=qget("install_id"),
                            limit=qint("limit", 200, lo=1, hi=1000),
                        )
                        return self.send(200, {"packages": pkgs})
                    if path == "/api/research/analytics":
                        import alpha_research
                        store = alpha_research.ResearchStore(engine.path.parent / "research.sqlite3")
                        rfilters = {}
                        for key in ("install_id", "gpu", "model", "framework_version", "kind", "scheduling_mode", "experiment"):
                            val = qget(key)
                            if val is not None:
                                rfilters[key] = val
                        return self.send(200, store.analyze(rfilters))
                    if match := re.fullmatch(r"/api/tasks/([0-9]{1,15})", path):
                        from engine import get_task
                        with engine.connect() as db:
                            return self.send(200, get_task(db, int(match[1])))
                else:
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
                    if path == "/api/tasks":
                        return self.send(201, engine.submit(data))
                    if path == "/api/lab":
                        return self.send(201, engine.benchmark(data))
                    if path == "/api/providers/models":
                        with engine.connect() as db:
                            config = providers.load(db)
                        return self.send(200, providers.list_models(config, data))
                    if path == "/api/providers/test":
                        with engine.connect() as db:
                            config = providers.load(db)
                        return self.send(200, providers.test(config, data))
                    if match := re.fullmatch(r"/api/providers/(save|select|delete)", path):
                        with engine.connect(True) as db:
                            result = providers.change(db, match[1], data)
                        engine.notify_providers_changed()
                        return self.send(200, result)
                    if path == "/api/plans/import":
                        blueprint = data.get("blueprint") if isinstance(data.get("blueprint"), dict) else data
                        supersede = bool(data.get("supersede_previous", True))
                        close_reqs = bool(data.get("close_open_requests", True))
                        return self.send(
                            201,
                            engine.import_plan(
                                blueprint,
                                supersede_previous=supersede,
                                close_open_requests=close_reqs,
                            ),
                        )
                    if path == "/api/plans/replenish":
                        project = data.get("project")
                        if not isinstance(project, str) or not project.strip():
                            raise ValueError("请指定 project")
                        target = data.get("target", 10)
                        low_wm = data.get("low_watermark", 3)
                        if type(target) is not int or type(low_wm) is not int or target < 0 or low_wm < 0:
                            raise ValueError("target 与 low_watermark 必须为非负整数")
                        return self.send(
                            200,
                            engine.replenish_plan(
                                project.strip(),
                                target=target,
                                low_watermark=low_wm,
                                reason=data.get("reason"),
                            ),
                        )
                    if path == "/api/adrs":
                        return self.send(201, engine.add_adr(data))
                    if path == "/api/recovery/run":
                        return self.send(
                            200,
                            engine.recover(
                                prune_orphans=bool(data.get("prune_orphans", False)),
                                interrupted_action=str(data.get("interrupted_action") or "failed"),
                            ),
                        )
                    if path == "/api/recovery/invalidate":
                        changed_files = data.get("changed_files")
                        if not changed_files:
                            raise ValueError("请提供 changed_files 列表")
                        return self.send(
                            200,
                            engine.invalidate(
                                changed_files,
                                apply=bool(data.get("apply", False)),
                                project=data.get("project") or None,
                                reason=data.get("reason") or None,
                            ),
                        )
                    if match := re.fullmatch(r"/api/escalations/([0-9]{1,15})/resolve", path):
                        return self.send(
                            200,
                            engine.resolve_escalation(
                                int(match[1]),
                                data.get("resolution", ""),
                                status=str(data.get("status") or "resolved"),
                                resume_tasks=bool(data.get("resume_tasks", False)),
                            ),
                        )
                    if path == "/api/alpha/settings":
                        import alpha_research
                        with engine.connect(True) as db:
                            settings = alpha_research.set_alpha_settings(db, data)
                        settings["hardware"] = alpha_research.hardware_profile()
                        return self.send(200, settings)
                    if path == "/api/alpha/clear":
                        import alpha_research
                        with engine.connect(True) as db:
                            deleted = alpha_research.delete_collected_data(
                                db, include_experiments=bool(data.get("include_experiments", False))
                            )
                        return self.send(200, {"ok": True, "deleted": deleted})
                    if path == "/api/alpha/preview":
                        import alpha_research
                        with engine.connect(True) as db:
                            pv = alpha_research.preview_export(
                                db,
                                categories=data.get("categories"),
                                project=data.get("project") or None,
                                days=data.get("days"),
                                experiment=data.get("experiment") or None,
                                incremental=bool(data.get("incremental", False)),
                            )
                        grouped = {}
                        rtype_to_cat = {
                            "task": "tasks",
                            "attempt": "attempts",
                            "telemetry": "telemetry",
                            "experiment": "experiments",
                            "escalation": "escalations",
                        }
                        for row in pv.get("sample_records") or []:
                            cat = rtype_to_cat.get(str(row.get("record_type") or ""), "tasks")
                            grouped.setdefault(cat, []).append(row)
                        pv["samples"] = grouped
                        return self.send(200, pv)
                    if path == "/api/alpha/export":
                        import alpha_research
                        with engine.connect(True) as db:
                            filename, zip_bytes, _manifest = alpha_research.export_zip_package(
                                db,
                                categories=data.get("categories"),
                                project=data.get("project") or None,
                                days=data.get("days"),
                                experiment=data.get("experiment") or None,
                                incremental=bool(data.get("incremental", False)),
                                mark_exported=bool(data.get("mark_exported", True)),
                            )
                        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
                        return self.send(
                            200,
                            zip_bytes,
                            mime="application/zip",
                            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
                        )
                    if path == "/api/alpha/upload":
                        import alpha_research
                        with engine.connect(True) as db:
                            res = alpha_research.upload_zip_package(
                                db,
                                upload_url=data.get("upload_url"),
                                upload_token=str(data.get("upload_token") or ""),
                                explicit_consent=data.get("explicit_consent") is True,
                                categories=data.get("categories"),
                                project=data.get("project") or None,
                                days=data.get("days"),
                                experiment=data.get("experiment") or None,
                                incremental=bool(data.get("incremental", False)),
                                mark_exported=bool(data.get("mark_exported", True)),
                            )
                        return self.send(200, res)
                    if path == "/api/research/import":
                        import base64
                        import binascii
                        import alpha_research
                        b64 = data.get("content_base64")
                        if not isinstance(b64, str) or not b64.strip():
                            raise ValueError("请提供 content_base64 字段")
                        try:
                            raw_zip = base64.b64decode(b64, validate=True)
                        except (ValueError, binascii.Error) as exc:
                            raise ValueError("content_base64 不是有效的 Base64 编码") from exc
                        store = alpha_research.ResearchStore(engine.path.parent / "research.sqlite3")
                        res = store.import_zip_bytes(raw_zip, source_name=str(data.get("filename") or ""))
                        if not res.get("ok"):
                            return self.send(400, res)
                        return self.send(200, res)
                    if path == "/api/research/delete":
                        import alpha_research
                        store = alpha_research.ResearchStore(engine.path.parent / "research.sqlite3")
                        if data.get("package_id"):
                            res = store.delete_package(str(data["package_id"]))
                        elif data.get("install_id"):
                            res = store.delete_tester(str(data["install_id"]))
                        elif data.get("experiment"):
                            res = store.delete_experiment(str(data["experiment"]))
                        else:
                            raise ValueError("请指定 package_id、install_id 或 experiment")
                        return self.send(200, {"ok": True, **res})
                    if path == "/api/stop":
                        with engine.connect(True) as db:
                            if db.execute("SELECT 1 FROM tasks WHERE status='running'").fetchone():
                                raise ValueError("有任务正在运行，请先等待或取消该任务")
                            engine.stopping.set()
                        self.send(200, {"ok": True})
                        self.server.shutdown()
                        return
                    if match := re.fullmatch(r"/api/tasks/([0-9]{1,15})/([a-z]+)", path):
                        return self.send(200, engine.action(int(match[1]), match[2], data))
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


def serve(open_page):
    from engine import Engine
    from models import request

    try:
        server = LocalServer(("127.0.0.1", PORT), Handler)
    except OSError:
        try:
            state = request(BASE + "/api/state", timeout=3)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f"无法启动 Synapse，请检查端口 {PORT}") from exc
        if not {"tasks", "profiles", "model", "jev"}.issubset(state):
            raise RuntimeError(f"端口 {PORT} 已被占用")
        print(f"Synapse 已在运行 {BASE}")
        if open_page:
            webbrowser.open(BASE)
        return
    with server, workspace_lock():
        engine = Engine(DATA / "tasks.sqlite3")
        server.engine = engine
        engine.start()
        print(f"Synapse  {BASE}   Ctrl+C 停止服务", flush=True)
        if open_page:
            webbrowser.open(BASE)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            engine.stop()


def main(argv):
    if argv == ["stop"]:
        from models import request
        try:
            print(json.dumps(request(BASE + "/api/stop", {})))
        except (OSError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if argv[:1] == ["serve"]:
        parser = argparse.ArgumentParser(description="启动 Synapse 本地控制台")
        parser.add_argument("--open", action="store_true", help="打开浏览器")
        serve(parser.parse_args(argv[1:]).open)
        return 0
    import client
    return client.main(argv, BASE)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
