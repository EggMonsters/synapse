"""TaskService: unified business facade consumed by Web UI routes and programmatic callers."""

from __future__ import annotations

import base64
import binascii
from typing import Any

import synapse_core.providers.config as provider_config
import synapse_core.storage.task_repository as task_repo
import synapse_core.telemetry.alpha_research as alpha_research


class TaskService:
    """Decouples HTTP/CLI handlers from direct SQLite queries and provider/research internals."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def get_task(self, task_id: int) -> dict[str, Any]:
        with self.engine.connect() as db:
            return task_repo.get_task(db, task_id)

    def get_public_providers(self) -> dict[str, Any]:
        with self.engine.connect() as db:
            config = provider_config.load(db)
        return provider_config.public(config)

    def list_provider_models(self, data: dict[str, Any]) -> dict[str, list[str]]:
        with self.engine.connect() as db:
            config = provider_config.load(db)
        return provider_config.list_models(config, data)

    def test_provider(self, data: dict[str, Any]) -> dict[str, str]:
        with self.engine.connect() as db:
            config = provider_config.load(db)
        return provider_config.test(config, data)

    def change_provider(self, action: str, data: dict[str, Any]) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            result = provider_config.change(db, action, data)
        self.engine.notify_providers_changed()
        return result

    def can_stop(self) -> None:
        with self.engine.connect(True) as db:
            if db.execute("SELECT 1 FROM tasks WHERE status='running'").fetchone():
                raise ValueError("有任务正在运行，请先等待或取消该任务")
            self.engine.stopping.set()

    def get_alpha_settings(self) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            settings = alpha_research.get_alpha_settings(db)
        settings["hardware"] = alpha_research.hardware_profile()
        return settings

    def update_alpha_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            settings = alpha_research.set_alpha_settings(db, data)
        settings["hardware"] = alpha_research.hardware_profile()
        return settings

    def clear_alpha_data(self, *, include_experiments: bool = False) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            deleted = alpha_research.delete_collected_data(db, include_experiments=include_experiments)
        return {"ok": True, "deleted": deleted}

    def preview_alpha_export(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.engine.connect(True) as db:
            pv = alpha_research.preview_export(
                db,
                categories=data.get("categories"),
                project=data.get("project") or None,
                days=data.get("days"),
                experiment=data.get("experiment") or None,
                incremental=bool(data.get("incremental", False)),
            )
        grouped: dict[str, list[dict[str, Any]]] = {}
        rtype_to_cat = {
            "task": "tasks", "attempt": "attempts", "telemetry": "telemetry",
            "experiment": "experiments", "escalation": "escalations",
        }
        for row in pv.get("sample_records") or []:
            cat = rtype_to_cat.get(str(row.get("record_type") or ""), "tasks")
            grouped.setdefault(cat, []).append(row)
        pv["samples"] = grouped
        return pv

    def export_alpha_zip(self, data: dict[str, Any]) -> tuple[str, bytes]:
        with self.engine.connect(True) as db:
            filename, zip_bytes, _manifest = alpha_research.export_zip_package(
                db,
                categories=data.get("categories"),
                project=data.get("project") or None,
                days=data.get("days"),
                experiment=data.get("experiment") or None,
                incremental=bool(data.get("incremental", False)),
                mark_exported=bool(data.get("mark_exported", True)),
            )
        return filename, zip_bytes

    def _research_store(self) -> alpha_research.ResearchStore:
        return alpha_research.ResearchStore(self.engine.path.parent / "research.sqlite3")

    def list_research_packages(self, *, install_id: str | None = None, limit: int = 200) -> dict[str, Any]:
        pkgs = self._research_store().list_packages(install_id=install_id, limit=limit)
        return {"packages": pkgs}

    def research_analytics(self, filters: dict[str, Any]) -> dict[str, Any]:
        return self._research_store().analyze(filters)

    def import_research_package(self, data: dict[str, Any]) -> dict[str, Any]:
        b64 = data.get("content_base64")
        if not isinstance(b64, str) or not b64.strip():
            raise ValueError("请提供 content_base64 字段")
        try:
            raw_zip = base64.b64decode(b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("content_base64 不是有效的 Base64 编码") from exc
        return self._research_store().import_zip_bytes(raw_zip, source_name=str(data.get("filename") or ""))

    def delete_research_data(self, data: dict[str, Any]) -> dict[str, Any]:
        store = self._research_store()
        if data.get("package_id"):
            res = store.delete_package(str(data["package_id"]))
        elif data.get("install_id"):
            res = store.delete_tester(str(data["install_id"]))
        elif data.get("experiment"):
            res = store.delete_experiment(str(data["experiment"]))
        else:
            raise ValueError("请指定 package_id、install_id 或 experiment")
        return {"ok": True, **res}
