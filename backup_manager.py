"""SQLite online backup & checkpoint manager (V2.1 Section 03).

Backups use ``sqlite3.Connection.backup()`` so they are consistent even while
the source database is open and in WAL mode; raw file copies are never used on
a live database.  Every backup ``<stem>-<timestamp>-<label>.sqlite3`` has a
sidecar ``<same name>.json`` holding SHA-256 and metadata.
"""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

SUFFIX = ".sqlite3"
META_SUFFIX = ".json"
_PAGES, _SLEEP = 256, 0.001
_LABEL_RE = re.compile(r"[^A-Za-z0-9_.]+")


class BackupError(ValueError):
    """Backup / restore refused or failed verification."""


def _now():
    return datetime.now(timezone.utc)


def _meta_path(backup_path):
    p = Path(backup_path)
    return p.with_name(p.name + META_SUFFIX)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_label(label):
    cleaned = _LABEL_RE.sub("-", str(label or "auto")).strip("-.")
    return cleaned[:40] or "auto"


def _task_count(path):
    """Number of rows in ``tasks`` or None when the table does not exist."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            return int(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    except sqlite3.Error:
        return None


def _copy(src_conn, dest_path, *, finalize_delete_mode=False):
    with closing(sqlite3.connect(str(dest_path), timeout=30)) as dest:
        src_conn.backup(dest, pages=_PAGES, sleep=_SLEEP)
        if finalize_delete_mode:
            # Self-contained single file: no -wal/-shm sidecars next to a backup.
            dest.execute("PRAGMA journal_mode=DELETE").fetchall()


def _write_json_atomic(path, data):
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _read_meta(backup_path):
    mp = _meta_path(backup_path)
    if not mp.is_file():
        return None
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _entries(backup_dir, stem=None):
    base = Path(backup_dir)
    if not base.is_dir():
        return []
    out = []
    for f in base.iterdir():
        if not (f.is_file() and f.name.endswith(SUFFIX)):
            continue
        if stem is not None and not f.name.startswith(stem + "-"):
            continue
        meta = _read_meta(f)
        created = (meta or {}).get("created") or datetime.fromtimestamp(
            f.stat().st_mtime, timezone.utc).isoformat(timespec="microseconds")
        info = dict(meta or {})
        info.update(path=str(f), name=f.name, created=created, has_metadata=meta is not None)
        info.setdefault("size_bytes", f.stat().st_size)
        out.append(info)
    out.sort(key=lambda e: (e["created"], e["name"]), reverse=True)
    return out


def list_backups(backup_dir):
    """All backups in ``backup_dir`` (``*.sqlite3``), newest first."""
    return _entries(backup_dir)


def _prune(backup_dir, stem, keep):
    removed = []
    if keep is None:
        return removed
    for entry in _entries(backup_dir, stem)[keep:]:
        for p in (Path(entry["path"]), _meta_path(entry["path"])):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        removed.append(entry["name"])
    return removed


def create_backup(db_path, backup_dir=None, keep=10, label="auto"):
    """Hot-backup ``db_path``; returns metadata dict (adds ``path`` and ``pruned``).

    ``keep`` is the number of newest backups of this database to retain
    (``None`` disables pruning).
    """
    src = Path(db_path)
    if not src.is_file():
        raise FileNotFoundError(f"数据库不存在：{src}")
    if keep is not None and (type(keep) is not int or keep < 1):
        raise ValueError("keep 必须是 >= 1 的整数或 None")
    dest_dir = Path(backup_dir) if backup_dir else src.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = _now()
    name = f"{src.stem}-{stamp.strftime('%Y%m%dT%H%M%S%fZ')}-{_clean_label(label)}{SUFFIX}"
    final = dest_dir / name
    n = 1
    while final.exists():  # same-microsecond collision: never overwrite
        n += 1
        final = dest_dir / f"{src.stem}-{stamp.strftime('%Y%m%dT%H%M%S%fZ')}-{_clean_label(label)}-{n}{SUFFIX}"
    part = final.with_name(final.name + ".part")
    try:
        with closing(sqlite3.connect(str(src), timeout=30)) as conn:
            _copy(conn, part, finalize_delete_mode=True)
        part.replace(final)
    finally:
        if part.exists():
            part.unlink()
    meta = {
        "created": stamp.isoformat(timespec="microseconds"),
        "source": str(src.resolve()),
        "label": _clean_label(label),
        "size_bytes": final.stat().st_size,
        "sha256": _sha256(final),
        "task_count": _task_count(final),
    }
    _write_json_atomic(_meta_path(final), meta)
    meta = dict(meta, path=str(final), name=final.name)
    meta["pruned"] = _prune(dest_dir, src.stem, keep)
    return meta


def verify_backup(backup_path):
    """Check sidecar SHA-256/size and ``PRAGMA integrity_check``. Never raises for bad data."""
    path = Path(backup_path)
    result = {"ok": False, "path": str(path), "sha256_ok": False, "integrity_ok": False,
              "integrity": [], "expected_sha256": None, "actual_sha256": None, "errors": []}
    if not path.is_file():
        result["errors"].append("备份文件不存在")
        return result
    meta = _read_meta(path)
    result["actual_sha256"] = _sha256(path)
    if meta is None or not isinstance(meta.get("sha256"), str):
        result["errors"].append("缺少或损坏的元数据 sidecar")
    else:
        result["expected_sha256"] = meta["sha256"]
        result["sha256_ok"] = meta["sha256"] == result["actual_sha256"]
        if not result["sha256_ok"]:
            result["errors"].append("SHA-256 校验不一致")
        if "size_bytes" in meta and meta["size_bytes"] != path.stat().st_size:
            result["sha256_ok"] = False
            result["errors"].append("文件大小与元数据不一致")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            rows = [str(r[0]) for r in db.execute("PRAGMA integrity_check").fetchall()]
        result["integrity"] = rows
        result["integrity_ok"] = rows == ["ok"]
        if not result["integrity_ok"]:
            result["errors"].append("PRAGMA integrity_check 失败")
    except sqlite3.Error as exc:
        result["errors"].append(f"无法打开备份数据库：{exc}")
    result["ok"] = result["sha256_ok"] and result["integrity_ok"]
    return result


def restore_backup(backup_path, target_db_path, *, verify_first=True):
    """Restore ``backup_path`` onto ``target_db_path`` via the online backup API.

    Returns a dict with ``restored``, ``verification`` and ``safety_snapshot``
    (metadata of the pre-restore snapshot, or None when target did not exist).
    """
    bak, target = Path(backup_path), Path(target_db_path)
    if not bak.is_file():
        raise FileNotFoundError(f"备份不存在：{bak}")
    if target.exists() and target.resolve() == bak.resolve():
        raise BackupError("不能把备份恢复到它自身")
    verification = None
    if verify_first:
        verification = verify_backup(bak)
        if not verification["ok"]:
            raise BackupError("备份校验失败，已拒绝恢复：" + "；".join(verification["errors"]))
    snapshot, was_wal = None, False
    if target.is_file():
        snapshot = create_backup(target, backup_dir=target.parent / "backups", keep=None, label="pre-restore")
        with closing(sqlite3.connect(str(target), timeout=30)) as db:
            was_wal = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(bak.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as src:
        with closing(sqlite3.connect(str(target), timeout=30)) as dest:
            src.backup(dest, pages=_PAGES, sleep=_SLEEP)
            if was_wal:
                dest.execute("PRAGMA journal_mode=WAL").fetchall()
            rows = [str(r[0]) for r in dest.execute("PRAGMA integrity_check").fetchall()]
    if rows != ["ok"]:
        raise BackupError("恢复后完整性检查失败：" + "; ".join(rows[:5])
                          + (f"（恢复前快照：{snapshot['path']}）" if snapshot else ""))
    return {"restored": True, "backup": str(bak), "target": str(target),
            "verification": verification, "safety_snapshot": snapshot,
            "task_count": _task_count(target)}
