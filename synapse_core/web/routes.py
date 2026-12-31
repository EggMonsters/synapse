"""HTTP route dispatchers for the Synapse loopback web dashboard and JSON API."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import synapse_core.core.service as service_mod

ASSETS: dict[str, tuple[str, str]] = {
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


def qget(qs: dict[str, list[str]], name: str, default: str | None = None) -> str | None:
    vals = qs.get(name)
    return vals[0].strip() if vals and vals[0].strip() else default


def qint(
    qs: dict[str, list[str]],
    name: str,
    default: int | None = None,
    lo: int | None = None,
    hi: int | None = None,
) -> int | None:
    raw = qget(qs, name)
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


def parse_analytics_filters(qs: dict[str, list[str]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("project", "model", "kind", "strategy", "experiment"):
        val = qget(qs, key)
        if val is not None:
            out[key] = val
    days = qint(qs, "days", None, lo=0, hi=3650)
    if days is not None and days > 0:
        out["days"] = days
    return out


def _handle_get_state(handler: Any, qs: dict[str, list[str]], engine: Any) -> None:
    since_ver = qint(qs, "since_version", None, lo=0)
    wait_raw = qget(qs, "wait")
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
    inm = (handler.headers.get("If-None-Match") or "").strip()
    inm_tags = [t.strip() for t in inm.split(",")] if inm else []
    if inm and (inm == etag or etag in inm_tags or inm == "*"):
        handler.send(304, b"", mime="application/json", headers={"ETag": etag})
        return
    handler.send(200, state_bytes, mime="application/json", headers={"ETag": etag})


def handle_get(handler: Any, path: str, qs: dict[str, list[str]], engine: Any, root: Path) -> bool:
    """Dispatch GET endpoints; return True when handled."""
    service = service_mod.TaskService(engine)
    if path == "/favicon.ico":
        handler.send(204)
        return True
    if path in ASSETS:
        name, mime = ASSETS[path]
        handler.send(200, (root / "web" / name).read_bytes(), mime)
        return True
    if path == "/api/state":
        _handle_get_state(handler, qs, engine)
        return True
    if path == "/api/perf":
        sample_raw = (qget(qs, "sample", "1") or "1").lower()
        handler.send(200, engine.perf_snapshot(sample_hw=sample_raw not in ("0", "false", "no")))
        return True
    if path == "/api/providers":
        handler.send(200, service.get_public_providers())
        return True
    if path == "/api/analytics":
        handler.send(200, engine.analytics(parse_analytics_filters(qs)))
        return True
    if path == "/api/analytics/export":
        fmt = (qget(qs, "format", "json") or "json").lower()
        mime, filename, payload = engine.export_analytics(fmt=fmt, filters=parse_analytics_filters(qs))
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
        handler.send(200, payload, mime=mime, headers={"Content-Disposition": f'attachment; filename="{safe_name}"'})
        return True
    if path == "/api/escalations":
        items = engine.list_escalations(status=qget(qs, "status"), project=qget(qs, "project"), limit=qint(qs, "limit", 50, lo=1, hi=500))
        handler.send(200, {"escalations": items, "open_count": sum(1 for item in items if item.get("status") == "open")})
        return True
    if path == "/api/events":
        events = engine.recent_events(
            limit=qint(qs, "limit", 50, lo=1, hi=500),
            task_id=qint(qs, "task_id", None, lo=1),
            level=qget(qs, "level"),
            event_type=qget(qs, "event_type"),
        )
        handler.send(200, {"events": events})
        return True
    if path == "/api/plans":
        proj = qget(qs, "project")
        plans = engine.list_plans(project=proj, status=qget(qs, "status"), level=qget(qs, "level"))
        requests = engine.list_plan_requests(status=qget(qs, "request_status", "open"), project=proj)
        handler.send(200, {"plans": plans, "requests": requests})
        return True
    if path == "/api/plans/buffer":
        handler.send(
            200,
            engine.buffer_status(
                project=qget(qs, "project"),
                target=qint(qs, "target", 10, lo=0, hi=500),
                low_watermark=qint(qs, "low_watermark", 3, lo=0, hi=500),
            ),
        )
        return True
    if path == "/api/adrs":
        handler.send(200, {"adrs": engine.list_adrs(project=qget(qs, "project"), limit=qint(qs, "limit", 100, lo=1, hi=500))})
        return True
    if path == "/api/alpha/settings":
        handler.send(200, service.get_alpha_settings())
        return True
    if path == "/api/research/packages":
        handler.send(200, service.list_research_packages(install_id=qget(qs, "install_id"), limit=qint(qs, "limit", 200, lo=1, hi=1000)))
        return True
    if path == "/api/research/analytics":
        rfilters = {
            k: v
            for k in ("install_id", "gpu", "model", "framework_version", "kind", "scheduling_mode", "experiment")
            if (v := qget(qs, k)) is not None
        }
        handler.send(200, service.research_analytics(rfilters))
        return True
    if match := re.fullmatch(r"/api/tasks/([0-9]{1,15})", path):
        handler.send(200, service.get_task(int(match[1])))
        return True
    return False


def _handle_post_plans_and_recovery(handler: Any, path: str, data: dict[str, Any], engine: Any) -> bool:
    if path == "/api/plans/import":
        blueprint = data.get("blueprint") if isinstance(data.get("blueprint"), dict) else data
        handler.send(
            201,
            engine.import_plan(
                blueprint,
                supersede_previous=bool(data.get("supersede_previous", True)),
                close_open_requests=bool(data.get("close_open_requests", True)),
            ),
        )
        return True
    if path == "/api/plans/replenish":
        project = data.get("project")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("请指定 project")
        target = data.get("target", 10)
        low_wm = data.get("low_watermark", 3)
        if type(target) is not int or type(low_wm) is not int or target < 0 or low_wm < 0:
            raise ValueError("target 与 low_watermark 必须为非负整数")
        handler.send(200, engine.replenish_plan(project.strip(), target=target, low_watermark=low_wm, reason=data.get("reason")))
        return True
    if path == "/api/adrs":
        handler.send(201, engine.add_adr(data))
        return True
    if path == "/api/recovery/run":
        handler.send(
            200,
            engine.recover(
                prune_orphans=bool(data.get("prune_orphans", False)),
                interrupted_action=str(data.get("interrupted_action") or "failed"),
            ),
        )
        return True
    if path == "/api/recovery/invalidate":
        changed_files = data.get("changed_files")
        if not changed_files:
            raise ValueError("请提供 changed_files 列表")
        handler.send(
            200,
            engine.invalidate(
                changed_files,
                apply=bool(data.get("apply", False)),
                project=data.get("project") or None,
                reason=data.get("reason") or None,
            ),
        )
        return True
    if match := re.fullmatch(r"/api/escalations/([0-9]{1,15})/resolve", path):
        handler.send(
            200,
            engine.resolve_escalation(
                int(match[1]),
                data.get("resolution", ""),
                status=str(data.get("status") or "resolved"),
                resume_tasks=bool(data.get("resume_tasks", False)),
            ),
        )
        return True
    return False


def _handle_post_alpha_and_research(handler: Any, path: str, data: dict[str, Any], service: service_mod.TaskService) -> bool:
    if path == "/api/alpha/settings":
        handler.send(200, service.update_alpha_settings(data))
        return True
    if path == "/api/alpha/clear":
        handler.send(200, service.clear_alpha_data(include_experiments=bool(data.get("include_experiments", False))))
        return True
    if path == "/api/alpha/preview":
        handler.send(200, service.preview_alpha_export(data))
        return True
    if path == "/api/alpha/export":
        filename, zip_bytes = service.export_alpha_zip(data)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
        handler.send(200, zip_bytes, mime="application/zip", headers={"Content-Disposition": f'attachment; filename="{safe_name}"'})
        return True
    if path == "/api/research/import":
        res = service.import_research_package(data)
        handler.send(200 if res.get("ok") else 400, res)
        return True
    if path == "/api/research/delete":
        handler.send(200, service.delete_research_data(data))
        return True
    return False


def handle_post(handler: Any, path: str, data: dict[str, Any], engine: Any) -> bool:
    """Dispatch POST endpoints; return True when handled."""
    service = service_mod.TaskService(engine)
    if path == "/api/tasks":
        handler.send(201, engine.submit(data))
        return True
    if path == "/api/lab":
        handler.send(201, engine.benchmark(data))
        return True
    if path == "/api/providers/models":
        handler.send(200, service.list_provider_models(data))
        return True
    if path == "/api/providers/test":
        handler.send(200, service.test_provider(data))
        return True
    if match := re.fullmatch(r"/api/providers/(save|select|delete)", path):
        handler.send(200, service.change_provider(match[1], data))
        return True
    if _handle_post_plans_and_recovery(handler, path, data, engine):
        return True
    if _handle_post_alpha_and_research(handler, path, data, service):
        return True
    if path == "/api/stop":
        service.can_stop()
        handler.send(200, {"ok": True})
        handler.server.shutdown()
        return True
    if match := re.fullmatch(r"/api/tasks/([0-9]{1,15})/([a-z]+)", path):
        handler.send(200, engine.action(int(match[1]), match[2], data))
        return True
    return False
