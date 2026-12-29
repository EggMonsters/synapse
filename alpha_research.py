"""Offline Alpha Testing Telemetry Exporter & Researcher Mode Analysis Store.

Pure Python 3.12 stdlib + SQLite + zipfile ONLY.
100% offline: zero network or automatic upload code.

Design invariants:
- Tester identity uses a random anonymous UUIDv4 (`install_id`), never hardware
  serials, MAC addresses, OS usernames, or hostnames.
- Export packages strictly exclude raw source code, API keys/secrets, raw
  prompts/outputs/context/evidence, local absolute paths, and OS usernames.
- Researcher Mode operates on a completely separate SQLite database (e.g.
  `.synapse/research.sqlite3`), never mutating the tester's main queue DB.
- Safe ZIP ingestion enforces zip-slip protection, zip-bomb limits (<= 50 MB
  uncompressed, <= 60 entries), schema version checks, and SHA-256 checksum
  verification before any database write.
"""

from __future__ import annotations

import csv
import ctypes
import hashlib
import io
import json
import os
import platform
import re
import sqlite3
import subprocess
import uuid
import zipfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import solver
import telemetry

SCHEMA_VERSION = "synapse.alpha.v1"
SUPPORTED_SCHEMA_VERSIONS = (SCHEMA_VERSION,)
FRAMEWORK_VERSION = "2.1.0"
STRATEGY_VERSION = "v2.1"

ALL_CATEGORIES = (
    "summary",
    "tasks",
    "attempts",
    "telemetry",
    "experiments",
    "escalations",
)

MAX_ZIP_ENTRIES = 60
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_READ_CHUNK_SIZE = 64 * 1024

CSV_FIELDS = (
    "record_type",
    "original_id",
    "task_id",
    "parent_id",
    "project_hash",
    "kind",
    "scheduling_mode",
    "strategy",
    "strategy_mode",
    "model",
    "worker_tier",
    "experiment",
    "status",
    "ms",
    "tokens",
    "prompt_tokens",
    "cached_tokens",
    "prompt_chars",
    "context_chars",
    "output_chars",
    "jev_used",
    "jev_ms",
    "attempts",
    "cache_hit",
    "high_end_ai",
    "error_type",
    "ts",
)

PRIVACY_ATTESTATION = {
    "offline_only": True,
    "anonymous_install_id": True,
    "project_names_hashed": True,
    "excluded_fields": [
        "raw_source_code",
        "raw_prompts",
        "raw_outputs",
        "raw_context",
        "raw_evidence",
        "raw_task_titles_and_errors",
        "api_keys_and_secrets",
        "local_absolute_paths",
        "os_usernames_and_hostnames",
        "hardware_serials_and_mac_addresses",
    ],
}

_SECRET_KEY_EXACT = frozenset({
    "api_key",
    "apikey",
    "secret",
    "key",
    "password",
    "passwd",
    "authorization",
    "bearer",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer_token",
    "session_token",
    "private_key",
    "client_secret",
    "credential",
    "credentials",
    "cookie",
})

_SECRET_KEY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "private_key",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer_token",
    "session_token",
)

_RAW_SENSITIVE_KEYS = frozenset({
    "prompt",
    "raw_prompt",
    "system_prompt",
    "output",
    "raw_output",
    "context",
    "messages",
    "evidence",
    "source_code",
    "code",
    "diff",
    "patch",
    "read_files",
    "write_files",
    "test_command",
    "report",
    "report_markdown",
    "resolution",
    "cluster_key",
})

_RESERVED_NON_USERNAMES = frozenset({
    "local",
    "remote",
    "rules",
    "sync",
    "async",
    "adaptive",
    "auto",
    "code",
    "fix",
    "plan",
    "review",
    "docs",
    "passed",
    "failed",
    "queued",
    "running",
    "paused",
    "escalated",
    "cancelled",
    "direct",
    "default",
    "none",
    "null",
    "true",
    "false",
    "unknown",
    "windows",
    "linux",
    "darwin",
    "python",
    "synapse",
    "summary",
    "tasks",
    "attempts",
    "telemetry",
    "experiments",
    "escalations",
})

_PATH_STOP = r"""\s"'<>|;,)}\]，。；：！？（）【】"""

_EXTRA_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_KEY]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED_TOKEN]"),
    (
        re.compile(r"(?i)(x-api-key|auth[_-]?token|bearer[_-]?token|session[_-]?token|client[_-]?secret)\s*([:=])\s*['\"]?[^\s'\",;]{6,}['\"]?"),
        r"\1\2[REDACTED]",
    ),
)

_WIN_SEG = rf"[^{_PATH_STOP}\\/]+"
_FILE_URI_RE = re.compile(rf"(?i)file:///[^{_PATH_STOP}]+")
_UNC_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\(?:{_WIN_SEG}(?: {_WIN_SEG}){{0,3}}\\)*{_WIN_SEG}?"
)
_WIN_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\(?:{_WIN_SEG}(?: {_WIN_SEG}){{0,3}}\\)*{_WIN_SEG}?|/(?:{_WIN_SEG}(?: {_WIN_SEG}){{0,3}}/)*{_WIN_SEG}?)"
)
_POSIX_ROOT_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_:/.-])/(?:home|Users|root|tmp|var|etc|opt|usr|mnt|srv|Volumes|private|Applications|Library|workspaces?|projects?|repos?)(?:/[^{_PATH_STOP}]*)?"
)
_POSIX_DEEP_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_:/.-])/(?:[A-Za-z0-9._-]+/){{2,}}[^{_PATH_STOP}]*"
)
_POSIX_FILE_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_:/.-])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z0-9]{{1,8}}\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def now() -> str:
    """Return current UTC ISO-8601 timestamp with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _parse_ts(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _fetch_dicts(db: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    cur = db.execute(sql, params)
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _parse_json_obj(raw, default):
    if isinstance(raw, type(default)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except ValueError:
        return default


def _hash_project(project_name) -> str:
    text = (project_name or "").strip() if isinstance(project_name, str) else ""
    if not text:
        return ""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"proj_{digest}"


def _collect_local_usernames() -> list[str]:
    candidates = []
    try:
        login = os.getlogin()
        if login:
            candidates.append(login)
    except OSError:
        pass
    for env_key in ("USERNAME", "USER", "LOGNAME"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)
    try:
        home_name = Path.home().name
        if home_name:
            candidates.append(home_name)
    except RuntimeError:
        pass

    seen = set()
    cleaned = []
    for raw in candidates:
        name = str(raw).strip()
        low = name.lower()
        if len(name) < 2 or low in _RESERVED_NON_USERNAMES or low in seen:
            continue
        seen.add(low)
        cleaned.append(name)
    # Longest first so partial prefixes don't break longer matches
    cleaned.sort(key=len, reverse=True)
    return cleaned


def _collect_home_prefixes() -> list[str]:
    prefixes = []
    for env_key in ("USERPROFILE", "HOME"):
        val = os.environ.get(env_key)
        if val and len(val.strip()) >= 3:
            prefixes.append(val.strip())
    try:
        home_str = str(Path.home())
        if home_str and len(home_str) >= 3:
            prefixes.append(home_str)
    except RuntimeError:
        pass
    seen = set()
    out = []
    for p in prefixes:
        for variant in (p, p.replace("\\", "/"), p.replace("/", "\\")):
            key = variant.lower()
            if key not in seen:
                seen.add(key)
                out.append(variant)
    out.sort(key=len, reverse=True)
    return out


def _scrub_string(text: str, *, max_len: int | None = None) -> str:
    s = telemetry.redact_text(text)
    for pattern, repl in _EXTRA_SECRET_PATTERNS:
        s = pattern.sub(repl, s)

    # Strip exact home directory prefixes first (handles paths with spaces in username)
    for prefix in _collect_home_prefixes():
        s = re.sub(
            re.escape(prefix) + rf"(?:[\\/][^{_PATH_STOP}]*)?",
            "[PATH]",
            s,
            flags=re.IGNORECASE,
        )

    s = _FILE_URI_RE.sub("[PATH]", s)
    s = _UNC_PATH_RE.sub("[PATH]", s)
    s = _WIN_PATH_RE.sub("[PATH]", s)
    s = _POSIX_ROOT_PATH_RE.sub("[PATH]", s)
    s = _POSIX_DEEP_PATH_RE.sub("[PATH]", s)
    s = _POSIX_FILE_PATH_RE.sub("[PATH]", s)
    s = _EMAIL_RE.sub("[EMAIL]", s)

    for uname in _collect_local_usernames():
        flags = re.IGNORECASE if len(uname) >= 3 else 0
        s = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(uname)}(?![A-Za-z0-9])",
            "[USER]",
            s,
            flags=flags,
        )

    if max_len is not None and len(s) > max_len:
        s = s[:max_len] if max_len <= 3 else s[: max_len - 3] + "..."
    return s


def scrub_paths_and_pii(value, *, strip_raw_fields: bool = False, max_str_len: int | None = None, _depth: int = 0):
    """Recursively strip absolute paths, local usernames, emails, API keys, and raw secrets."""
    if _depth > 10:
        return "[TRUNCATED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_string(value, max_len=max_str_len)
    if isinstance(value, (list, tuple)):
        return [
            scrub_paths_and_pii(
                item,
                strip_raw_fields=strip_raw_fields,
                max_str_len=max_str_len,
                _depth=_depth + 1,
            )
            for item in value
        ]
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_str = str(k)
            key_low = key_str.strip().lower()
            if key_low in _SECRET_KEY_EXACT or any(tok in key_low for tok in _SECRET_KEY_SUBSTRINGS):
                cleaned[key_str] = "[REDACTED]"
                continue
            if strip_raw_fields and key_low in _RAW_SENSITIVE_KEYS:
                continue
            cleaned[key_str] = scrub_paths_and_pii(
                v,
                strip_raw_fields=strip_raw_fields,
                max_str_len=max_str_len,
                _depth=_depth + 1,
            )
        return cleaned
    return _scrub_string(str(value), max_len=max_str_len)


# ---------------------------------------------------------------------------
# 1. Identity, Privacy & Hardware
# ---------------------------------------------------------------------------


def _parse_bool(val, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    low = str(val).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


DEFAULT_UPLOAD_URL = ""


def validate_upload_url(url: str) -> str:
    """Validate optional manual upload URL (HTTPS mandatory for non-loopback hosts)."""
    from urllib.parse import urlsplit
    import ipaddress

    if not isinstance(url, str):
        raise ValueError("upload_url 必须是字符串")
    cleaned = url.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 512 or any(ord(c) < 32 for c in cleaned):
        raise ValueError("upload_url 格式无效或超长")
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").strip().lower()
    if not host or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("upload_url 必须为合法 URL 且不得包含内嵌凭据")
    is_loopback = host == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if parsed.scheme == "https":
        return cleaned
    if parsed.scheme == "http" and is_loopback:
        return cleaned
    raise ValueError("远端上传地址必须使用 HTTPS（仅本机回环测试允许 HTTP）")


def init_alpha(db: sqlite3.Connection) -> dict:
    """Create `alpha_meta` table and seed anonymous random `install_id` (idempotent)."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS alpha_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    row = db.execute("SELECT value FROM alpha_meta WHERE key='install_id'").fetchone()
    if row is None or not (row[0] or "").strip():
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('install_id', ?)",
            (uuid.uuid4().hex,),
        )
    defaults = (
        ("tester_alias", ""),
        ("collection_enabled", "1"),
        ("last_export_ts", ""),
        ("upload_url", DEFAULT_UPLOAD_URL),
    )
    for k, v in defaults:
        db.execute(
            "INSERT OR IGNORE INTO alpha_meta (key, value) VALUES (?, ?)",
            (k, v),
        )
    return _read_alpha_settings(db)


def _read_alpha_settings(db: sqlite3.Connection) -> dict:
    rows = db.execute("SELECT key, value FROM alpha_meta").fetchall()
    kv = {str(r[0]): ("" if r[1] is None else str(r[1])) for r in rows}
    return {
        "install_id": kv.get("install_id", ""),
        "tester_alias": kv.get("tester_alias", ""),
        "collection_enabled": _parse_bool(kv.get("collection_enabled", "1"), default=True),
        "last_export_ts": kv.get("last_export_ts", ""),
        "upload_url": kv.get("upload_url") or DEFAULT_UPLOAD_URL,
    }


def get_alpha_settings(db: sqlite3.Connection) -> dict:
    """Return alpha identity and privacy settings, initializing `alpha_meta` if needed."""
    if not _table_exists(db, "alpha_meta"):
        return init_alpha(db)
    settings = _read_alpha_settings(db)
    if not settings["install_id"]:
        return init_alpha(db)
    return settings


def set_alpha_settings(db: sqlite3.Connection, patch: dict) -> dict:
    """Update writable alpha settings (`tester_alias`, `collection_enabled`, `last_export_ts`).

    `install_id` is strictly read-only and cannot be modified via `patch`.
    """
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 dict")
    init_alpha(db)

    if "tester_alias" in patch:
        raw_alias = patch["tester_alias"]
        if raw_alias is None:
            clean_alias = ""
        elif isinstance(raw_alias, str):
            clean_alias = _scrub_string(raw_alias, max_len=48).strip()
        else:
            raise ValueError("tester_alias 必须是字符串")
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('tester_alias', ?)",
            (clean_alias,),
        )

    if "collection_enabled" in patch:
        enabled = _parse_bool(patch["collection_enabled"], default=True)
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('collection_enabled', ?)",
            ("1" if enabled else "0",),
        )

    if "last_export_ts" in patch:
        raw_ts = patch["last_export_ts"]
        if raw_ts is None or raw_ts == "":
            clean_ts = ""
        elif isinstance(raw_ts, str):
            if _parse_ts(raw_ts) is None:
                raise ValueError("last_export_ts 必须是有效的 ISO-8601 时间戳或空字符串")
            clean_ts = raw_ts.strip()[:48]
        else:
            raise ValueError("last_export_ts 必须是字符串")
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('last_export_ts', ?)",
            (clean_ts,),
        )

    if "upload_url" in patch:
        raw_url = patch["upload_url"]
        clean_url = DEFAULT_UPLOAD_URL if raw_url in (None, "") else validate_upload_url(raw_url)
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('upload_url', ?)",
            (clean_url,),
        )

    return _read_alpha_settings(db)


def _detect_ram_gb() -> float | None:
    """Detect total physical RAM in GB using Win32 GlobalMemoryStatusEx or /proc/meminfo."""
    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                if stat.ullTotalPhys > 0:
                    return round(stat.ullTotalPhys / (1024 ** 3), 1)
        except Exception:
            pass

    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        kb = int(parts[1])
                        if kb > 0:
                            return round(kb / (1024 * 1024), 1)
    except Exception:
        pass

    if hasattr(os, "sysconf"):
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                return round((pages * page_size) / (1024 ** 3), 1)
        except (ValueError, OSError):
            pass
    return None


def _detect_nvidia_gpu(timeout: float = 2.0) -> tuple[str | None, float | None]:
    """Query ONLY GPU model name and VRAM size via nvidia-smi (no serials/UUIDs/PCI IDs)."""
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,memory.total",
        "--format=csv,noheader,nounits",
    ]
    kwargs = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    try:
        proc = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    if proc.returncode != 0 or not proc.stdout:
        return None, None

    names = []
    vrams_mb = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if not parts or not parts[0]:
            continue
        gname = _scrub_string(parts[0], max_len=100)
        if gname:
            names.append(gname)
        if len(parts) >= 2:
            try:
                mb = float(parts[1])
                if mb > 0:
                    vrams_mb.append(mb)
            except ValueError:
                pass

    if not names:
        return None, None
    if len(names) == 1:
        gpu_name = names[0]
    elif len(set(names)) == 1:
        gpu_name = f"{len(names)}x {names[0]}"
    else:
        gpu_name = ", ".join(names[:4])
    gpu_vram_gb = round(sum(vrams_mb) / 1024.0, 1) if vrams_mb else None
    return gpu_name, gpu_vram_gb


def hardware_profile() -> dict:
    """Collect ONLY non-identifying hardware specs (no serials, paths, hostnames, or usernames)."""
    sys_name = (platform.system() or "Unknown").strip()
    rel = (platform.release() or "").strip()
    if sys_name.lower() == "linux" and "-" in rel:
        rel = rel.split("-", 1)[0]
    os_name = f"{sys_name} {rel}".strip() if rel else sys_name
    os_name = _scrub_string(os_name, max_len=64)

    cpu_cores = os.cpu_count()
    ram_gb = _detect_ram_gb()
    gpu_name, gpu_vram_gb = _detect_nvidia_gpu(timeout=2.0)

    return {
        "os_name": os_name,
        "cpu_cores": int(cpu_cores) if isinstance(cpu_cores, int) and cpu_cores > 0 else None,
        "ram_gb": ram_gb,
        "gpu_name": gpu_name,
        "gpu_vram_gb": gpu_vram_gb,
    }


def delete_collected_data(db: sqlite3.Connection, *, include_experiments: bool = False) -> dict:
    """Wipe collected telemetry_records and reset last_export_ts without harming tasks history."""
    init_alpha(db)
    deleted_telemetry = 0
    if _table_exists(db, "telemetry_records"):
        deleted_telemetry = int(db.execute("DELETE FROM telemetry_records").rowcount or 0)
    deleted_experiments = 0
    if include_experiments and _table_exists(db, "experiments"):
        deleted_experiments = int(db.execute("DELETE FROM experiments").rowcount or 0)
    db.execute("INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('last_export_ts', '')")
    return {
        "ok": True,
        "deleted_telemetry": deleted_telemetry,
        "deleted_experiments": deleted_experiments,
        "last_export_ts_reset": True,
        "tasks_untouched": True,
    }


# ---------------------------------------------------------------------------
# 2. Tester-Side Preview & Standard ZIP Export
# ---------------------------------------------------------------------------


def _normalize_categories(categories) -> tuple[str, ...]:
    if categories is None:
        return ALL_CATEGORIES
    if isinstance(categories, str):
        raw = [c.strip().lower() for c in categories.split(",") if c.strip()]
    elif isinstance(categories, (list, tuple, set, frozenset)):
        raw = [str(c).strip().lower() for c in categories if str(c).strip()]
    else:
        raise ValueError("categories 必须是列表或逗号分隔字符串")
    if not raw:
        raise ValueError("至少需要选择一个导出类别")
    unknown = [c for c in raw if c not in ALL_CATEGORIES]
    if unknown:
        raise ValueError(f"不支持的导出类别：{', '.join(unknown)}")
    selected_set = set(raw)
    return tuple(c for c in ALL_CATEGORIES if c in selected_set)


def _normalize_export_filters(project=None, days=None, experiment=None) -> dict:
    out = {}
    if isinstance(project, str) and project.strip() and project.strip().lower() != "all":
        out["project"] = project.strip()
    if days is not None and days != "":
        try:
            d = int(days)
        except (TypeError, ValueError) as exc:
            raise ValueError("days 必须是正整数") from exc
        if d <= 0:
            raise ValueError("days 必须是正整数")
        out["days"] = d
    if isinstance(experiment, str) and experiment.strip() and experiment.strip().lower() != "all":
        out["experiment"] = experiment.strip()
    return out


def _safe_manifest_filters(raw_filters: dict) -> dict:
    safe = {}
    if "project" in raw_filters:
        safe["project_hash"] = _hash_project(raw_filters["project"])
    if "days" in raw_filters:
        safe["days"] = raw_filters["days"]
    if "experiment" in raw_filters:
        safe["experiment"] = _scrub_string(raw_filters["experiment"], max_len=120)
    return safe


def _load_config_strategy_mode(db: sqlite3.Connection) -> str:
    if not _table_exists(db, "configuration"):
        return ""
    row = db.execute("SELECT data FROM configuration WHERE id=1").fetchone()
    if not row or not row[0]:
        return ""
    cfg = _parse_json_obj(row[0], {})
    val = cfg.get("strategy_mode")
    return _scrub_string(val, max_len=32) if isinstance(val, str) and val.strip() else ""


def _after_since(ts_str: str, since_dt: datetime | None) -> bool:
    if since_dt is None:
        return True
    dt = _parse_ts(ts_str)
    if dt is None:
        return False
    return dt > since_dt


def _within_cutoff(ts_str: str, cutoff_dt: datetime | None) -> bool:
    if cutoff_dt is None:
        return True
    dt = _parse_ts(ts_str)
    if dt is None:
        return False
    return dt >= cutoff_dt


def _worker_tier(worker_id, revision, provider_meta) -> str:
    return "local" if telemetry._is_local_worker(worker_id or "local", revision or "", provider_meta) else "remote"


def _build_export_bundle(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
) -> dict:
    settings = get_alpha_settings(db)
    cats = _normalize_categories(categories)
    raw_filters = _normalize_export_filters(project=project, days=days, experiment=experiment)
    safe_filters = _safe_manifest_filters(raw_filters)

    cutoff_dt = None
    if "days" in raw_filters:
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=raw_filters["days"])

    since_ts = settings["last_export_ts"] if incremental else ""
    since_dt = _parse_ts(since_ts) if (incremental and since_ts) else None

    provider_meta = telemetry._load_provider_meta(db)
    default_strategy_mode = _load_config_strategy_mode(db)

    has_tasks = _table_exists(db, "tasks")
    has_attempts = _table_exists(db, "attempts")
    has_tel = _table_exists(db, "telemetry_records")
    has_exp = _table_exists(db, "experiments")
    has_esc = _table_exists(db, "escalations")

    all_tasks = _fetch_dicts(db, "SELECT * FROM tasks ORDER BY id ASC") if has_tasks else []
    tasks_by_id = {t.get("id"): t for t in all_tasks}
    all_attempts = _fetch_dicts(db, "SELECT * FROM attempts ORDER BY id ASC") if has_attempts else []
    all_tel = _fetch_dicts(db, "SELECT * FROM telemetry_records ORDER BY id ASC") if has_tel else []
    all_exp = _fetch_dicts(db, "SELECT * FROM experiments ORDER BY id ASC") if has_exp else []
    all_esc = _fetch_dicts(db, "SELECT * FROM escalations ORDER BY id ASC") if has_esc else []

    # Build lightweight lookup maps across tables for accurate enrichment
    attempts_count_by_task = Counter()
    for a in all_attempts:
        tid = a.get("task_id")
        if tid is not None:
            attempts_count_by_task[tid] += 1

    tel_by_task = {}
    exp_task_ids = set()
    for r in all_tel:
        tid = r.get("task_id")
        if tid is not None:
            tel_by_task[tid] = r
            if "experiment" in raw_filters and (r.get("experiment") or "") == raw_filters["experiment"]:
                exp_task_ids.add(tid)

    # Filter & sanitize each category
    exported_tasks = []
    exported_attempts = []
    exported_tel = []
    exported_exp = []
    exported_esc = []

    matched_task_ids = set()
    max_exported_dt: datetime | None = None
    max_exported_ts: str = ""

    def _track_ts(ts_val: str):
        nonlocal max_exported_dt, max_exported_ts
        dt = _parse_ts(ts_val)
        if dt is not None and (max_exported_dt is None or dt > max_exported_dt):
            max_exported_dt = dt
            max_exported_ts = ts_val

    for t in all_tasks:
        if "project" in raw_filters and (t.get("project") or "") != raw_filters["project"]:
            continue
        if "experiment" in raw_filters and t.get("id") not in exp_task_ids:
            continue
        eff_ts = (t.get("updated") or t.get("created") or "").strip()
        rec_ts = (t.get("created") or t.get("updated") or "").strip()
        if not _within_cutoff(rec_ts or eff_ts, cutoff_dt):
            continue
        if not _after_since(eff_ts or rec_ts, since_dt):
            continue
        matched_task_ids.add(t.get("id"))
        if "tasks" not in cats:
            continue

        wid = t.get("worker") or "local"
        rev = t.get("revision") or ""
        tier = _worker_tier(wid, rev, provider_meta)
        reason_info = telemetry._classify_reason(t.get("reason") or "")
        tel_ref = tel_by_task.get(t.get("id")) or {}

        jev_used = 1 if (reason_info["jev_used"] or tel_ref.get("jev_used") == 1) else 0
        jev_ms = reason_info["jev_ms"] if reason_info["jev_ms"] is not None else tel_ref.get("jev_ms")
        status = _scrub_string(t.get("status") or "", max_len=32)

        raw_err = t.get("error") or ""
        raw_out = t.get("output") or ""
        if raw_err or status in ("failed", "escalated"):
            err_type = solver.classify_error(raw_err, raw_out)
        else:
            err_type = ""

        att_cnt = max(int(t.get("attempt_no") or 1), int(attempts_count_by_task.get(t.get("id"), 0) or 1))
        strategy_mode = _scrub_string(
            tel_ref.get("strategy_mode") or default_strategy_mode or "",
            max_len=32,
        )
        exp_label = _scrub_string(
            tel_ref.get("experiment") or raw_filters.get("experiment") or "",
            max_len=120,
        )

        rec = {
            "record_type": "task",
            "original_id": int(t["id"]),
            "task_id": int(t["id"]),
            "parent_id": t.get("parent"),
            "project_hash": _hash_project(t.get("project")),
            "kind": _scrub_string(t.get("kind") or "", max_len=32),
            "effort": _scrub_string(t.get("effort") or "", max_len=16),
            "selected_effort": _scrub_string(t.get("selected") or "", max_len=16),
            "scheduling_mode": _scrub_string((t.get("mode") or "").strip().lower(), max_len=32),
            "strategy": _scrub_string(t.get("strategy") or "direct", max_len=64),
            "strategy_mode": strategy_mode,
            "model": _scrub_string(t.get("model") or "", max_len=120),
            "revision": _scrub_string(rev, max_len=64),
            "worker_tier": tier,
            "experiment": exp_label,
            "status": status,
            "lab": 1 if t.get("lab") else 0,
            "scored": 1 if t.get("scored") else 0,
            "ms": max(0, int(t.get("ms") or 0)),
            "tokens": max(0, int(t.get("tokens") or 0)),
            "prompt_tokens": t.get("prompt_tokens"),
            "cached_tokens": t.get("cached_tokens"),
            "prompt_chars": len(t.get("prompt") or ""),
            "context_chars": len(t.get("context") or ""),
            "output_chars": len(raw_out),
            "jev_used": jev_used,
            "jev_fallback": 1 if reason_info["jev_fallback"] else 0,
            "jev_ms": int(jev_ms) if jev_ms is not None else None,
            "decision_cache_hit": 1 if (reason_info["decision_exact"] or reason_info["decision_sim"]) else 0,
            "cache_reordered": 1 if reason_info["cache_reorder"] else 0,
            "attempts": att_cnt,
            "cache_hit": 1 if t.get("cache_hit") else 0,
            "high_end_ai": 0 if tier == "local" else 1,
            "error_type": _scrub_string(err_type, max_len=64),
            "ts": rec_ts,
        }
        exported_tasks.append(rec)
        _track_ts(eff_ts or rec_ts)

    if "attempts" in cats:
        for a in all_attempts:
            tid = a.get("task_id")
            parent_t = tasks_by_id.get(tid) if tid is not None else None
            if "project" in raw_filters:
                if not parent_t or (parent_t.get("project") or "") != raw_filters["project"]:
                    continue
            if "experiment" in raw_filters and tid not in exp_task_ids:
                continue
            rec_ts = (a.get("created") or "").strip()
            if not _within_cutoff(rec_ts, cutoff_dt):
                continue
            if not _after_since(rec_ts, since_dt):
                continue

            wid = a.get("worker") or (parent_t.get("worker") if parent_t else "local") or "local"
            rev = a.get("revision") or (parent_t.get("revision") if parent_t else "") or ""
            tier = _worker_tier(wid, rev, provider_meta)
            tel_ref = tel_by_task.get(tid) or {}
            rec = {
                "record_type": "attempt",
                "original_id": int(a["id"]),
                "task_id": tid,
                "parent_id": parent_t.get("parent") if parent_t else None,
                "project_hash": _hash_project(parent_t.get("project")) if parent_t else "",
                "kind": _scrub_string(parent_t.get("kind") or "", max_len=32) if parent_t else "",
                "scheduling_mode": _scrub_string((parent_t.get("mode") or "").strip().lower(), max_len=32) if parent_t else "",
                "strategy": _scrub_string(a.get("strategy") or "direct", max_len=64),
                "strategy_mode": _scrub_string(tel_ref.get("strategy_mode") or default_strategy_mode or "", max_len=32),
                "model": _scrub_string(a.get("model") or "", max_len=120),
                "revision": _scrub_string(rev, max_len=64),
                "worker_tier": tier,
                "experiment": _scrub_string(tel_ref.get("experiment") or raw_filters.get("experiment") or "", max_len=120),
                "status": _scrub_string(a.get("status") or "", max_len=32),
                "ms": a.get("ms"),
                "tokens": a.get("tokens"),
                "prompt_tokens": None,
                "cached_tokens": None,
                "prompt_chars": None,
                "context_chars": None,
                "output_chars": None,
                "jev_used": None,
                "jev_ms": None,
                "attempts": int(a.get("attempt_no") or 1),
                "checks_passed": a.get("checks_passed"),
                "checks_total": a.get("checks_total"),
                "tests_passed": a.get("tests_passed"),
                "tests_total": a.get("tests_total"),
                "cache_hit": 0,
                "high_end_ai": 0 if tier == "local" else 1,
                "error_type": _scrub_string(a.get("error_type") or "", max_len=64),
                "ts": rec_ts,
            }
            exported_attempts.append(rec)
            _track_ts(rec_ts)

    if "telemetry" in cats:
        for r in all_tel:
            if "project" in raw_filters and (r.get("project") or "") != raw_filters["project"]:
                continue
            if "experiment" in raw_filters and (r.get("experiment") or "") != raw_filters["experiment"]:
                continue
            rec_ts = (r.get("ts") or "").strip()
            if not _within_cutoff(rec_ts, cutoff_dt):
                continue
            if not _after_since(rec_ts, since_dt):
                continue

            safe_r = telemetry.sanitize_record(r)
            tid = safe_r.get("task_id")
            parent_t = tasks_by_id.get(tid) if tid is not None else None
            wid = safe_r.get("worker") or "local"
            rev = safe_r.get("revision") or ""
            tier = _worker_tier(wid, rev, provider_meta)

            in_tok = safe_r.get("input_tokens")
            out_tok = safe_r.get("output_tokens")
            total_tok = (in_tok or 0) + (out_tok or 0) if (in_tok is not None or out_tok is not None) else None

            rec = {
                "record_type": "telemetry",
                "original_id": int(r["id"]),
                "event_type": _scrub_string(safe_r.get("event_type") or "", max_len=64),
                "task_id": tid,
                "parent_id": safe_r.get("parent_id"),
                "project_hash": _hash_project(r.get("project")),
                "kind": _scrub_string(safe_r.get("kind") or "", max_len=32),
                "scheduling_mode": _scrub_string((parent_t.get("mode") or "").strip().lower(), max_len=32) if parent_t else "",
                "strategy": _scrub_string(safe_r.get("strategy") or "", max_len=64),
                "strategy_mode": _scrub_string(safe_r.get("strategy_mode") or "", max_len=32),
                "model": _scrub_string(safe_r.get("model") or "", max_len=120),
                "revision": _scrub_string(rev, max_len=64),
                "worker_tier": tier,
                "experiment": _scrub_string(safe_r.get("experiment") or "", max_len=120),
                "status": _scrub_string(safe_r.get("status") or "", max_len=32),
                "ms": safe_r.get("duration_ms"),
                "queue_wait_ms": safe_r.get("queue_wait_ms"),
                "tokens": total_tok,
                "prompt_tokens": in_tok,
                "output_tokens": out_tok,
                "cached_tokens": safe_r.get("cached_tokens"),
                "prompt_chars": None,
                "context_chars": None,
                "output_chars": None,
                "jev_used": safe_r.get("jev_used"),
                "jev_ms": safe_r.get("jev_ms"),
                "attempts": safe_r.get("attempt_no"),
                "tests_passed": safe_r.get("tests_passed"),
                "tests_total": safe_r.get("tests_total"),
                "lines_changed": safe_r.get("lines_changed"),
                "progress_detected": safe_r.get("progress_detected"),
                "cache_hit": safe_r.get("cache_hit"),
                "high_end_ai": safe_r.get("high_end_ai"),
                "error_type": _scrub_string(safe_r.get("error_type") or "", max_len=64),
                "ts": rec_ts,
            }
            exported_tel.append(rec)
            _track_ts(rec_ts)

    if "experiments" in cats:
        for e in all_exp:
            if "experiment" in raw_filters and (e.get("name") or "") != raw_filters["experiment"]:
                continue
            rec_ts = (e.get("created") or "").strip()
            if not _within_cutoff(rec_ts, cutoff_dt):
                continue
            if not _after_since(rec_ts, since_dt):
                continue
            raw_payload = _parse_json_obj(e.get("payload"), {})
            if "project" in raw_filters:
                exp_proj = raw_payload.get("project") if isinstance(raw_payload, dict) else ""
                if exp_proj and exp_proj != raw_filters["project"]:
                    continue
            safe_payload = scrub_paths_and_pii(
                telemetry.sanitize_payload(raw_payload, strip_raw_text=True, max_str_len=400),
                strip_raw_fields=True,
                max_str_len=400,
            )
            if isinstance(safe_payload, dict) and "project" in safe_payload:
                safe_payload["project_hash"] = _hash_project(safe_payload.pop("project"))
            rec = {
                "record_type": "experiment",
                "original_id": int(e["id"]),
                "task_id": None,
                "parent_id": None,
                "project_hash": _hash_project(raw_payload.get("project")) if isinstance(raw_payload, dict) else "",
                "kind": _scrub_string(e.get("kind") or "", max_len=64),
                "scheduling_mode": "",
                "strategy": "",
                "strategy_mode": "",
                "model": "",
                "worker_tier": "",
                "experiment": _scrub_string(e.get("name") or "", max_len=120),
                "summary": _scrub_string(e.get("summary") or "", max_len=240),
                "payload": safe_payload,
                "status": "recorded",
                "ms": None,
                "tokens": None,
                "prompt_tokens": None,
                "cached_tokens": None,
                "prompt_chars": None,
                "context_chars": None,
                "output_chars": None,
                "jev_used": None,
                "jev_ms": None,
                "attempts": None,
                "cache_hit": None,
                "high_end_ai": None,
                "error_type": "",
                "ts": rec_ts,
            }
            exported_exp.append(rec)
            _track_ts(rec_ts)

    if "escalations" in cats:
        for esc in all_esc:
            if "project" in raw_filters and (esc.get("project") or "") != raw_filters["project"]:
                continue
            esc_task_ids = [
                int(x) for x in _parse_json_obj(esc.get("task_ids"), [])
                if isinstance(x, int) or str(x).isdigit()
            ]
            if "experiment" in raw_filters and not (set(esc_task_ids) & exp_task_ids):
                continue
            eff_ts = (esc.get("updated") or esc.get("created") or "").strip()
            rec_ts = (esc.get("created") or esc.get("updated") or "").strip()
            if not _within_cutoff(rec_ts or eff_ts, cutoff_dt):
                continue
            if not _after_since(eff_ts or rec_ts, since_dt):
                continue

            parsed_rep = _parse_json_obj(esc.get("report"), {})
            prob = parsed_rep.get("problem") if isinstance(parsed_rep, dict) else {}
            if not isinstance(prob, dict):
                prob = {}
            rec = {
                "record_type": "escalation",
                "original_id": int(esc["id"]),
                "task_id": esc_task_ids[0] if esc_task_ids else None,
                "parent_id": None,
                "task_count": len(esc_task_ids),
                "project_hash": _hash_project(esc.get("project")),
                "fingerprint_hash": str(esc.get("fingerprint") or "")[:16],
                "kind": _scrub_string(prob.get("kind") or "", max_len=32),
                "scheduling_mode": "",
                "strategy": "",
                "strategy_mode": "",
                "model": "",
                "worker_tier": "remote",
                "experiment": _scrub_string(raw_filters.get("experiment") or "", max_len=120),
                "status": _scrub_string(esc.get("status") or "open", max_len=32),
                "unblocks_count": int(parsed_rep.get("unblocks_count") or 0) if isinstance(parsed_rep, dict) else 0,
                "ms": None,
                "tokens": None,
                "prompt_tokens": None,
                "cached_tokens": None,
                "prompt_chars": None,
                "context_chars": None,
                "output_chars": None,
                "jev_used": None,
                "jev_ms": None,
                "attempts": None,
                "cache_hit": None,
                "high_end_ai": 1,
                "error_type": _scrub_string(prob.get("error_type") or "", max_len=64),
                "ts": rec_ts,
            }
            exported_esc.append(rec)
            _track_ts(eff_ts or rec_ts)

    all_records = exported_tasks + exported_attempts + exported_tel + exported_exp + exported_esc

    if "summary" in cats:
        raw_summary = telemetry.compute_analytics(db, filters=raw_filters)
        if isinstance(raw_summary.get("filters"), dict) and "project" in raw_summary["filters"]:
            raw_summary["filters"] = dict(raw_summary["filters"])
            raw_summary["filters"]["project_hash"] = _hash_project(raw_summary["filters"].pop("project"))
        if isinstance(raw_summary.get("experiments"), list):
            clean_exps = []
            for item in raw_summary["experiments"]:
                item_copy = dict(item)
                if isinstance(item_copy.get("payload"), dict) and "project" in item_copy["payload"]:
                    p_copy = dict(item_copy["payload"])
                    p_copy["project_hash"] = _hash_project(p_copy.pop("project"))
                    item_copy["payload"] = p_copy
                clean_exps.append(item_copy)
            raw_summary["experiments"] = clean_exps
        safe_summary = scrub_paths_and_pii(raw_summary, strip_raw_fields=True, max_str_len=500)
    else:
        safe_summary = {"included": False, "note": "summary category excluded by tester"}

    counts = {
        "summary": 1 if "summary" in cats else 0,
        "tasks": len(exported_tasks),
        "attempts": len(exported_attempts),
        "telemetry": len(exported_tel),
        "experiments": len(exported_exp),
        "escalations": len(exported_esc),
        "total_records": len(all_records),
    }

    hw = scrub_paths_and_pii(hardware_profile())
    return {
        "settings": settings,
        "categories": list(cats),
        "filters": safe_filters,
        "incremental": bool(incremental),
        "since_ts": since_ts,
        "hardware": hw,
        "counts": counts,
        "summary": safe_summary,
        "records": all_records,
        "max_exported_ts": max_exported_ts,
    }


def _render_records_csv(records: list[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, dialect="excel", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CSV_FIELDS)
    for rec in records:
        row = []
        for col in CSV_FIELDS:
            val = rec.get(col)
            row.append("" if val is None else val)
        writer.writerow(row)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def preview_export(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
) -> dict:
    """Preview sanitized export counts, first 3 sample records, size estimate, and hardware."""
    bundle = _build_export_bundle(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
    )
    summary_bytes = json.dumps(bundle["summary"], ensure_ascii=False).encode("utf-8")
    records_bytes = json.dumps(bundle["records"], ensure_ascii=False).encode("utf-8")
    csv_bytes = _render_records_csv(bundle["records"])
    estimated_bytes = len(summary_bytes) + len(records_bytes) + len(csv_bytes) + 1024

    return {
        "schema_version": SCHEMA_VERSION,
        "framework_version": FRAMEWORK_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "install_id": bundle["settings"]["install_id"],
        "tester_alias": bundle["settings"]["tester_alias"],
        "collection_enabled": bundle["settings"]["collection_enabled"],
        "hardware": bundle["hardware"],
        "categories": bundle["categories"],
        "filters": bundle["filters"],
        "incremental": bundle["incremental"],
        "since_ts": bundle["since_ts"],
        "counts": bundle["counts"],
        "sample_records": bundle["records"][:3],
        "estimated_bytes": estimated_bytes,
        "privacy_attestation": PRIVACY_ATTESTATION,
    }


def export_zip_package(
    db: sqlite3.Connection,
    *,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
    mark_exported: bool = True,
) -> tuple[str, bytes, dict]:
    """Build a sanitized, checksummed offline ZIP package and optionally advance incremental watermark.

    Returns
    -------
    tuple[str, bytes, dict]
        (filename, zip_bytes, manifest)
    """
    bundle = _build_export_bundle(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
    )
    package_id = uuid.uuid4().hex
    created = now()
    install_id = bundle["settings"]["install_id"]

    summary_bytes = json.dumps(bundle["summary"], ensure_ascii=False, indent=2).encode("utf-8")
    records_payload = {
        "schema_version": SCHEMA_VERSION,
        "package_id": package_id,
        "install_id": install_id,
        "records": bundle["records"],
    }
    records_bytes = json.dumps(records_payload, ensure_ascii=False, indent=2).encode("utf-8")
    csv_bytes = _render_records_csv(bundle["records"])

    checksums = {
        "summary.json": hashlib.sha256(summary_bytes).hexdigest(),
        "records.json": hashlib.sha256(records_bytes).hexdigest(),
        "records.csv": hashlib.sha256(csv_bytes).hexdigest(),
    }

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "framework_version": FRAMEWORK_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "package_id": package_id,
        "install_id": install_id,
        "tester_alias": bundle["settings"]["tester_alias"],
        "created": created,
        "filters": bundle["filters"],
        "incremental": bundle["incremental"],
        "since_ts": bundle["since_ts"],
        "hardware": bundle["hardware"],
        "categories": bundle["categories"],
        "counts": bundle["counts"],
        "privacy_attestation": PRIVACY_ATTESTATION,
        "checksums": checksums,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", manifest_bytes)
        zf.writestr("summary.json", summary_bytes)
        zf.writestr("records.json", records_bytes)
        zf.writestr("records.csv", csv_bytes)
    zip_bytes = buf.getvalue()

    if incremental and mark_exported:
        watermark = bundle["max_exported_ts"]
        if not watermark:
            watermark = bundle["since_ts"] or created
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('last_export_ts', ?)",
            (watermark,),
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"synapse-alpha-{install_id[:8]}-{stamp}.zip"
    return filename, zip_bytes, manifest


def upload_zip_package(
    db: sqlite3.Connection,
    *,
    upload_url: str | None = None,
    upload_token: str = "",
    explicit_consent: bool = False,
    categories=None,
    project=None,
    days=None,
    experiment=None,
    incremental: bool = False,
    mark_exported: bool = True,
    timeout: float = 30.0,
) -> dict:
    """Explicit-consent manual HTTPS upload of a sanitized Alpha ZIP package.

    Never called automatically. Only advances the incremental watermark AFTER the
    remote server confirms HTTP 2xx and `ok: true`.
    """
    from urllib.error import HTTPError, URLError
    from urllib.request import ProxyHandler, Request, build_opener

    if explicit_consent is not True:
        raise ValueError("上传前必须获得测试者明确同意（explicit_consent=True），系统禁止自动上传")

    settings = get_alpha_settings(db)
    target_url = validate_upload_url(upload_url if upload_url is not None else settings.get("upload_url", DEFAULT_UPLOAD_URL))
    if not target_url:
        raise ValueError("请指定有效的 HTTPS 上传地址（例如 https://example.com/api/v1/upload）")

    if upload_token and (not isinstance(upload_token, str) or any(ord(c) < 32 for c in upload_token)):
        raise ValueError("upload_token 格式无效")

    # Build ZIP without advancing watermark yet so failed uploads never lose incremental records
    filename, zip_bytes, manifest = export_zip_package(
        db,
        categories=categories,
        project=project,
        days=days,
        experiment=experiment,
        incremental=incremental,
        mark_exported=False,
    )
    if len(zip_bytes) > 25 * 1024 * 1024:
        raise ValueError("脱敏实验包超过 25 MB 上限，请按时间或项目分批导出上传")

    headers = {
        "Content-Type": "application/zip",
        "Accept": "application/json",
        "User-Agent": f"Synapse-Alpha/{FRAMEWORK_VERSION}",
        "X-Synapse-Filename": filename,
        "X-Synapse-Schema": SCHEMA_VERSION,
        "X-Synapse-Package-Id": manifest["package_id"],
    }
    token_clean = (upload_token or "").strip()
    if token_clean:
        headers["Authorization"] = f"Bearer {token_clean}"

    req = Request(target_url, data=zip_bytes, headers=headers, method="POST")
    # For loopback tests bypass system proxy; for external HTTPS honor default opener
    is_local_target = target_url.startswith(("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost"))
    opener = build_opener(ProxyHandler({})) if is_local_target else build_opener()
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status_code = int(resp.status)
            raw_body = resp.read(65536).decode("utf-8", "replace")
    except HTTPError as exc:
        err_body = exc.read(4096).decode("utf-8", "replace").strip()
        detail = err_body
        try:
            parsed_err = json.loads(err_body)
            if isinstance(parsed_err, dict) and parsed_err.get("error"):
                detail = str(parsed_err["error"])
        except Exception:
            pass
        raise ValueError(f"上传被服务器拒绝 (HTTP {exc.code})：{detail or exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ValueError(f"无法连接上传服务器 ({target_url})：{reason}") from exc

    try:
        server_resp = json.loads(raw_body) if raw_body.strip() else {}
    except json.JSONDecodeError:
        server_resp = {"raw": raw_body[:400]}

    if not isinstance(server_resp, dict) or not server_resp.get("ok", status_code in (200, 201)):
        raise ValueError(f"上传服务器返回异常：{server_resp}")

    if incremental and mark_exported:
        watermark = manifest.get("created") or now()
        db.execute(
            "INSERT OR REPLACE INTO alpha_meta (key, value) VALUES ('last_export_ts', ?)",
            (watermark,),
        )

    return {
        "ok": True,
        "status_code": status_code,
        "upload_url": target_url,
        "filename": filename,
        "bytes": len(zip_bytes),
        "package_id": manifest["package_id"],
        "counts": manifest["counts"],
        "server_response": server_resp,
    }


# ---------------------------------------------------------------------------
# 3. Researcher-Side Offline Research Mode (ResearchStore)
# ---------------------------------------------------------------------------


def _validate_zip_member_name(name: str) -> str | None:
    """Return error reason if a ZIP member name is unsafe (zip-slip / absolute / backslash / drive)."""
    if not name or "\x00" in name:
        return "ZIP 条目名无效或包含空字节"
    if "\\" in name:
        return f"检测到非法反斜杠路径（疑似 Zip-Slip）：{name}"
    if name.startswith("/"):
        return f"检测到绝对路径（疑似 Zip-Slip）：{name}"
    if re.match(r"^[A-Za-z]:", name) or ":" in name.split("/", 1)[0]:
        return f"检测到盘符路径（疑似 Zip-Slip）：{name}"
    parts = [p for p in name.split("/") if p != ""]
    if any(p in ("..", ".") for p in parts):
        return f"检测到目录穿越路径（疑似 Zip-Slip）：{name}"
    return None


def _compute_record_uid(install_id: str, record_type: str, original_id, ts: str) -> str:
    payload = f"{install_id}|{record_type}|{original_id}|{ts}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_int_or_none(val) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


class ResearchStore:
    """Offline Researcher Mode SQLite store (isolated from tester's main DB)."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect(write=False) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.connect(write=True) as db:
            self._init_schema(db)

    @contextmanager
    def connect(self, write: bool = False):
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _init_schema(db: sqlite3.Connection):
        db.execute("""
            CREATE TABLE IF NOT EXISTS packages (
                package_id TEXT PRIMARY KEY,
                install_id TEXT,
                tester_alias TEXT,
                schema_version TEXT,
                framework_version TEXT,
                strategy_version TEXT,
                hardware_json TEXT,
                filters_json TEXT,
                counts_json TEXT,
                created TEXT,
                imported_at TEXT,
                source_name TEXT
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS research_records (
                record_uid TEXT PRIMARY KEY,
                package_id TEXT,
                install_id TEXT,
                record_type TEXT,
                project_hash TEXT,
                task_id INTEGER,
                kind TEXT,
                scheduling_mode TEXT,
                strategy TEXT,
                strategy_mode TEXT,
                model TEXT,
                worker_tier TEXT,
                hardware_gpu TEXT,
                framework_version TEXT,
                experiment TEXT,
                status TEXT,
                ms INTEGER,
                tokens INTEGER,
                prompt_tokens INTEGER,
                cached_tokens INTEGER,
                jev_used INTEGER,
                jev_ms INTEGER,
                attempts INTEGER,
                cache_hit INTEGER,
                high_end_ai INTEGER,
                error_type TEXT,
                ts TEXT,
                raw_json TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_pkg ON research_records(package_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_install ON research_records(install_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_type ON research_records(record_type)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_mode ON research_records(scheduling_mode)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_model ON research_records(model)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_gpu ON research_records(hardware_gpu)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_fw ON research_records(framework_version)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_rr_exp ON research_records(experiment)")

    @staticmethod
    def _reject(error: str, *, package_id: str = "", install_id: str = "", warnings=None) -> dict:
        return {
            "ok": False,
            "error": error,
            "package_id": package_id,
            "install_id": install_id,
            "duplicate_package": False,
            "inserted_records": 0,
            "skipped_duplicates": 0,
            "warnings": list(warnings or ()),
        }

    def import_zip_file(self, file_path: str | Path) -> dict:
        """Import an offline Alpha ZIP file from local disk."""
        p = Path(file_path)
        if not p.is_file():
            return self._reject(f"文件不存在：{p.name}")
        return self.import_zip_bytes(p.read_bytes(), source_name=p.name)

    def import_zip_bytes(self, zip_bytes: bytes, source_name: str = "") -> dict:
        """Validate and import an Alpha ZIP package into the isolated ResearchStore DB."""
        if not isinstance(zip_bytes, (bytes, bytearray, memoryview)) or len(zip_bytes) == 0:
            return self._reject("输入不是有效的非空 ZIP 字节流")

        raw_bytes = bytes(zip_bytes)
        buf = io.BytesIO(raw_bytes)
        if not zipfile.is_zipfile(buf):
            return self._reject("文件不是合法的 ZIP 压缩包")
        buf.seek(0)

        members: dict[str, bytes] = {}
        try:
            with zipfile.ZipFile(buf, mode="r") as zf:
                infos = zf.infolist()
                if len(infos) == 0:
                    return self._reject("ZIP 压缩包为空")
                if len(infos) > MAX_ZIP_ENTRIES:
                    return self._reject(
                        f"ZIP 条目数过多（{len(infos)} > {MAX_ZIP_ENTRIES}），疑似 Zip-Bomb，已拒绝导入"
                    )

                declared_total = 0
                for info in infos:
                    err = _validate_zip_member_name(info.filename)
                    if err:
                        return self._reject(err)
                    if info.flag_bits & 0x1:
                        return self._reject("不支持导入加密 ZIP 包")
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        return self._reject(f"ZIP 包含符号链接条目，已拒绝：{info.filename}")
                    declared_total += max(0, int(info.file_size or 0))
                    if declared_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                        return self._reject(
                            f"ZIP 解压体积超过安全上限（50 MB），疑似 Zip-Bomb，已拒绝导入"
                        )

                actual_total = 0
                for info in infos:
                    if info.is_dir():
                        continue
                    out = bytearray()
                    with zf.open(info, "r") as stream:
                        while True:
                            chunk = stream.read(_READ_CHUNK_SIZE)
                            if not chunk:
                                break
                            actual_total += len(chunk)
                            if actual_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                                return self._reject(
                                    "ZIP 实际解压体积超过安全上限（50 MB），疑似 Zip-Bomb，已拒绝导入"
                                )
                            out.extend(chunk)
                    members[info.filename] = bytes(out)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, OSError, ValueError) as exc:
            return self._reject(f"ZIP 解析失败：{exc}")

        if "manifest.json" not in members:
            return self._reject("缺少必需文件 manifest.json")
        try:
            manifest = json.loads(members["manifest.json"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return self._reject(f"manifest.json 不是合法的 UTF-8 JSON：{exc}")
        if not isinstance(manifest, dict):
            return self._reject("manifest.json 顶层必须是 JSON 对象")

        schema_version = str(manifest.get("schema_version") or "").strip()
        if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            return self._reject(
                f"不支持的 schema_version：{schema_version or '(空)'}，仅支持 {', '.join(SUPPORTED_SCHEMA_VERSIONS)}"
            )

        package_id = _scrub_string(str(manifest.get("package_id") or "").strip(), max_len=64)
        install_id = _scrub_string(str(manifest.get("install_id") or "").strip(), max_len=64)
        if not package_id or not install_id:
            return self._reject("manifest.json 缺少有效的 package_id 或 install_id")

        checksums = manifest.get("checksums")
        if not isinstance(checksums, dict) or not checksums:
            return self._reject("manifest.json 缺少有效的 checksums 校验表")
        if "records.json" not in checksums:
            return self._reject("manifest.json 校验表缺少 records.json 摘要")

        for member_name, expected_sha in checksums.items():
            if not isinstance(member_name, str) or not isinstance(expected_sha, str):
                return self._reject("manifest.json checksums 格式无效", package_id=package_id, install_id=install_id)
            if member_name not in members:
                return self._reject(
                    f"校验表声明的成员缺失：{member_name}",
                    package_id=package_id,
                    install_id=install_id,
                )
            actual_sha = hashlib.sha256(members[member_name]).hexdigest()
            if actual_sha.lower() != expected_sha.strip().lower():
                return self._reject(
                    f"文件 {member_name} SHA-256 校验不匹配（疑似损坏或被篡改）",
                    package_id=package_id,
                    install_id=install_id,
                )

        if "records.json" not in members:
            return self._reject("缺少必需文件 records.json", package_id=package_id, install_id=install_id)
        try:
            records_obj = json.loads(members["records.json"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return self._reject(f"records.json 解析失败：{exc}", package_id=package_id, install_id=install_id)

        if isinstance(records_obj, dict):
            records_list = records_obj.get("records")
        elif isinstance(records_obj, list):
            records_list = records_obj
        else:
            records_list = None
        if not isinstance(records_list, list):
            return self._reject("records.json 缺少有效的 records 数组", package_id=package_id, install_id=install_id)

        if "summary.json" in members:
            try:
                json.loads(members["summary.json"].decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                return self._reject(f"summary.json 解析失败：{exc}", package_id=package_id, install_id=install_id)

        hw = scrub_paths_and_pii(manifest.get("hardware") if isinstance(manifest.get("hardware"), dict) else {})
        gpu_label = _scrub_string(str(hw.get("gpu_name") or "").strip(), max_len=100) or "none"
        fw_ver = _scrub_string(str(manifest.get("framework_version") or "").strip(), max_len=32)
        strat_ver = _scrub_string(str(manifest.get("strategy_version") or "").strip(), max_len=32)
        tester_alias = _scrub_string(str(manifest.get("tester_alias") or "").strip(), max_len=48)
        filters_obj = scrub_paths_and_pii(manifest.get("filters") if isinstance(manifest.get("filters"), dict) else {})
        counts_obj = scrub_paths_and_pii(manifest.get("counts") if isinstance(manifest.get("counts"), dict) else {})
        created = _scrub_string(str(manifest.get("created") or "").strip(), max_len=48)
        clean_source = Path(str(source_name)).name[:120] if source_name else ""

        warnings = []
        inserted = 0
        skipped = 0

        with self.connect(write=True) as db:
            exists = db.execute("SELECT 1 FROM packages WHERE package_id=?", (package_id,)).fetchone()
            if exists is not None:
                return {
                    "ok": True,
                    "error": "",
                    "package_id": package_id,
                    "install_id": install_id,
                    "duplicate_package": True,
                    "inserted_records": 0,
                    "skipped_duplicates": len(records_list),
                    "warnings": ["该 package_id 已导入过，已跳过重复导入"],
                }

            db.execute(
                """
                INSERT INTO packages (
                    package_id, install_id, tester_alias, schema_version,
                    framework_version, strategy_version, hardware_json,
                    filters_json, counts_json, created, imported_at, source_name
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    package_id,
                    install_id,
                    tester_alias,
                    schema_version,
                    fw_ver,
                    strat_ver,
                    json.dumps(hw, ensure_ascii=False, sort_keys=True),
                    json.dumps(filters_obj, ensure_ascii=False, sort_keys=True),
                    json.dumps(counts_obj, ensure_ascii=False, sort_keys=True),
                    created,
                    now(),
                    clean_source,
                ),
            )

            for idx, item in enumerate(records_list):
                if not isinstance(item, dict):
                    warnings.append(f"跳过第 {idx} 条非对象记录")
                    continue
                safe_item = scrub_paths_and_pii(item, strip_raw_fields=True, max_str_len=500)
                rec_type = _scrub_string(str(safe_item.get("record_type") or "unknown").strip().lower(), max_len=32)
                orig_id = safe_item.get("original_id")
                if orig_id is None or orig_id == "":
                    orig_id = safe_item.get("id")
                if orig_id is None or orig_id == "":
                    orig_id = safe_item.get("task_id")
                if orig_id is None or orig_id == "":
                    orig_id = hashlib.sha256(
                        json.dumps(safe_item, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    ).hexdigest()[:16]
                ts_val = _scrub_string(str(safe_item.get("ts") or "").strip(), max_len=48)
                uid = _compute_record_uid(install_id, rec_type, orig_id, ts_val)

                cur = db.execute(
                    """
                    INSERT OR IGNORE INTO research_records (
                        record_uid, package_id, install_id, record_type, project_hash,
                        task_id, kind, scheduling_mode, strategy, strategy_mode,
                        model, worker_tier, hardware_gpu, framework_version,
                        experiment, status, ms, tokens, prompt_tokens, cached_tokens,
                        jev_used, jev_ms, attempts, cache_hit, high_end_ai,
                        error_type, ts, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        uid,
                        package_id,
                        install_id,
                        rec_type,
                        _scrub_string(str(safe_item.get("project_hash") or ""), max_len=64),
                        _safe_int_or_none(safe_item.get("task_id")),
                        _scrub_string(str(safe_item.get("kind") or ""), max_len=32),
                        _scrub_string(str(safe_item.get("scheduling_mode") or "").strip().lower(), max_len=32),
                        _scrub_string(str(safe_item.get("strategy") or ""), max_len=64),
                        _scrub_string(str(safe_item.get("strategy_mode") or ""), max_len=32),
                        _scrub_string(str(safe_item.get("model") or ""), max_len=120),
                        _scrub_string(str(safe_item.get("worker_tier") or ""), max_len=32),
                        gpu_label,
                        fw_ver,
                        _scrub_string(str(safe_item.get("experiment") or ""), max_len=120),
                        _scrub_string(str(safe_item.get("status") or ""), max_len=32),
                        _safe_int_or_none(safe_item.get("ms")),
                        _safe_int_or_none(safe_item.get("tokens")),
                        _safe_int_or_none(safe_item.get("prompt_tokens")),
                        _safe_int_or_none(safe_item.get("cached_tokens")),
                        _safe_int_or_none(safe_item.get("jev_used")),
                        _safe_int_or_none(safe_item.get("jev_ms")),
                        _safe_int_or_none(safe_item.get("attempts")),
                        _safe_int_or_none(safe_item.get("cache_hit")),
                        _safe_int_or_none(safe_item.get("high_end_ai")),
                        _scrub_string(str(safe_item.get("error_type") or ""), max_len=64),
                        ts_val,
                        json.dumps(safe_item, ensure_ascii=False, sort_keys=True),
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    skipped += 1

        if skipped > 0:
            warnings.append(f"自动去重跳过 {skipped} 条重叠记录")

        return {
            "ok": True,
            "error": "",
            "package_id": package_id,
            "install_id": install_id,
            "duplicate_package": False,
            "inserted_records": inserted,
            "skipped_duplicates": skipped,
            "warnings": warnings,
        }

    def list_packages(self, install_id: str | None = None, limit: int = 200) -> list[dict]:
        """List imported Alpha packages, newest first."""
        lim = max(1, min(int(limit or 200), 1000))
        with self.connect() as db:
            if install_id:
                rows = _fetch_dicts(
                    db,
                    "SELECT * FROM packages WHERE install_id=? ORDER BY imported_at DESC, package_id DESC LIMIT ?",
                    (install_id.strip(), lim),
                )
            else:
                rows = _fetch_dicts(
                    db,
                    "SELECT * FROM packages ORDER BY imported_at DESC, package_id DESC LIMIT ?",
                    (lim,),
                )
        out = []
        for r in rows:
            out.append({
                "package_id": r["package_id"],
                "install_id": r["install_id"],
                "tester_alias": r["tester_alias"] or "",
                "schema_version": r["schema_version"] or "",
                "framework_version": r["framework_version"] or "",
                "strategy_version": r["strategy_version"] or "",
                "hardware": _parse_json_obj(r.get("hardware_json"), {}),
                "filters": _parse_json_obj(r.get("filters_json"), {}),
                "counts": _parse_json_obj(r.get("counts_json"), {}),
                "created": r["created"] or "",
                "imported_at": r["imported_at"] or "",
                "source_name": r["source_name"] or "",
            })
        return out

    def delete_package(self, package_id: str) -> dict:
        """Delete one imported package and all its records."""
        pid = (package_id or "").strip()
        if not pid:
            raise ValueError("package_id 不能为空")
        with self.connect(write=True) as db:
            del_rec = int(db.execute("DELETE FROM research_records WHERE package_id=?", (pid,)).rowcount or 0)
            del_pkg = int(db.execute("DELETE FROM packages WHERE package_id=?", (pid,)).rowcount or 0)
        return {
            "ok": True,
            "package_id": pid,
            "deleted_packages": del_pkg,
            "deleted_records": del_rec,
        }

    def delete_tester(self, install_id: str) -> dict:
        """Delete all packages and records associated with one anonymous tester `install_id`."""
        iid = (install_id or "").strip()
        if not iid:
            raise ValueError("install_id 不能为空")
        with self.connect(write=True) as db:
            del_rec = int(db.execute("DELETE FROM research_records WHERE install_id=?", (iid,)).rowcount or 0)
            del_pkg = int(db.execute("DELETE FROM packages WHERE install_id=?", (iid,)).rowcount or 0)
        return {
            "ok": True,
            "install_id": iid,
            "deleted_packages": del_pkg,
            "deleted_records": del_rec,
        }

    def delete_experiment(self, experiment: str) -> dict:
        """Delete all research records matching `experiment` (and prune empty experiment-scoped packages)."""
        exp = (experiment or "").strip()
        if not exp:
            raise ValueError("experiment 不能为空")
        with self.connect(write=True) as db:
            del_rec = int(db.execute("DELETE FROM research_records WHERE experiment=?", (exp,)).rowcount or 0)
            # Prune packages whose filter targeted this experiment and now have 0 records
            del_pkg = 0
            pkgs = _fetch_dicts(db, "SELECT package_id, filters_json FROM packages")
            for p in pkgs:
                fobj = _parse_json_obj(p.get("filters_json"), {})
                if fobj.get("experiment") == exp:
                    rem = int(
                        db.execute(
                            "SELECT count(*) FROM research_records WHERE package_id=?",
                            (p["package_id"],),
                        ).fetchone()[0]
                    )
                    if rem == 0:
                        del_pkg += int(
                            db.execute("DELETE FROM packages WHERE package_id=?", (p["package_id"],)).rowcount or 0
                        )
        return {
            "ok": True,
            "experiment": exp,
            "deleted_records": del_rec,
            "deleted_packages": del_pkg,
        }

    @staticmethod
    def _normalize_analyze_filters(filters) -> dict:
        f = filters if isinstance(filters, dict) else {}
        out = {}
        for key in (
            "install_id",
            "gpu",
            "model",
            "framework_version",
            "kind",
            "scheduling_mode",
            "experiment",
        ):
            val = f.get(key)
            if isinstance(val, str):
                val = val.strip()
                if val and val.lower() != "all":
                    out[key] = val.lower() if key == "scheduling_mode" else val
        return out

    def analyze(self, filters: dict | None = None) -> dict:
        """Aggregate cross-tester metrics with filtering and heterogeneity comparability warnings."""
        nf = self._normalize_analyze_filters(filters)
        clauses = []
        params = []
        col_map = {
            "install_id": "install_id",
            "model": "model",
            "framework_version": "framework_version",
            "kind": "kind",
            "scheduling_mode": "scheduling_mode",
            "experiment": "experiment",
        }
        for fk, col in col_map.items():
            if fk in nf:
                clauses.append(f"{col}=?")
                params.append(nf[fk])
        if "gpu" in nf:
            clauses.append("LOWER(hardware_gpu)=LOWER(?)")
            params.append(nf["gpu"])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as db:
            rows = _fetch_dicts(db, f"SELECT * FROM research_records {where} ORDER BY ts ASC, record_uid ASC", tuple(params))
            all_pkgs = _fetch_dicts(db, "SELECT * FROM packages ORDER BY imported_at DESC")

        pkgs_by_id = {p["package_id"]: p for p in all_pkgs}
        matched_pkg_ids = {r["package_id"] for r in rows if r.get("package_id")}
        if not rows and not nf:
            matched_pkgs = all_pkgs
        else:
            matched_pkgs = [pkgs_by_id[pid] for pid in matched_pkg_ids if pid in pkgs_by_id]

        # Separate by record_type to prevent double counting across task/attempt/telemetry
        by_type = defaultdict(list)
        for r in rows:
            by_type[r.get("record_type") or "unknown"].append(r)

        task_rows = by_type["task"]
        attempt_rows = by_type["attempt"]
        tel_rows = by_type["telemetry"]
        esc_rows = by_type["escalation"]
        exp_rows = by_type["experiment"]

        covered_task_keys = {
            (r["install_id"], r["task_id"])
            for r in task_rows
            if r.get("task_id") is not None
        }
        fallback_exec_rows = []
        for r in tel_rows:
            tid = r.get("task_id")
            if tid is not None and (r["install_id"], tid) in covered_task_keys:
                continue
            fallback_exec_rows.append(r)

        exec_rows = task_rows + fallback_exec_rows

        # ---- Overview ----
        total_tasks = len(exec_rows)
        passed = sum(1 for r in exec_rows if (r.get("status") or "") == "passed")
        failed = sum(1 for r in exec_rows if (r.get("status") or "") == "failed")
        review = sum(1 for r in exec_rows if (r.get("status") or "") == "review")
        escalated = sum(1 for r in exec_rows if (r.get("status") or "") == "escalated")
        decided = passed + failed

        fp_eligible = [r for r in exec_rows if (r.get("status") or "") in ("passed", "failed")]
        fp_passed = sum(
            1 for r in fp_eligible
            if (r.get("status") or "") == "passed" and (r.get("attempts") is None or int(r["attempts"]) <= 1)
        )
        local_passed = sum(
            1 for r in exec_rows
            if (r.get("status") or "") == "passed" and (r.get("worker_tier") or "local") == "local"
        )

        lat_samples = []
        total_tokens = 0
        tps_tokens = 0
        tps_ms = 0
        tps_n = 0
        kv_prompt = 0
        kv_cached = 0
        kv_n = 0
        art_hits = 0
        remote_calls = 0
        remote_task_keys = set()

        for r in exec_rows:
            ch = bool(r.get("cache_hit"))
            if ch:
                art_hits += 1
                continue
            ms = int(r.get("ms") or 0)
            tok = int(r.get("tokens") or 0)
            if ms > 0:
                lat_samples.append(ms)
            if tok > 0:
                total_tokens += tok
            if ms > 0 and tok > 0:
                tps_tokens += tok
                tps_ms += ms
                tps_n += 1
            pt = r.get("prompt_tokens")
            ct = r.get("cached_tokens")
            if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
                kv_prompt += pt
                kv_cached += ct
                kv_n += 1
            if (r.get("worker_tier") or "local") != "local" or r.get("high_end_ai") == 1:
                remote_calls += 1
                if r.get("task_id") is not None:
                    remote_task_keys.add((r["install_id"], r["task_id"]))

        # Also incorporate KV samples from telemetry rows if task row didn't carry them
        kv_seen_keys = {
            (r["install_id"], r["task_id"])
            for r in exec_rows
            if not bool(r.get("cache_hit"))
            and isinstance(r.get("prompt_tokens"), int)
            and r["prompt_tokens"] > 0
            and isinstance(r.get("cached_tokens"), int)
            and 0 <= r["cached_tokens"] <= r["prompt_tokens"]
            and r.get("task_id") is not None
        }
        tel_high_end_extra = 0
        for r in tel_rows:
            key = (r["install_id"], r["task_id"]) if r.get("task_id") is not None else None
            if not bool(r.get("cache_hit")) and (key is None or key not in kv_seen_keys):
                pt = r.get("prompt_tokens")
                ct = r.get("cached_tokens")
                if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
                    kv_prompt += pt
                    kv_cached += ct
                    kv_n += 1
                    if key is not None:
                        kv_seen_keys.add(key)
            if r.get("high_end_ai") == 1 and (key is None or key not in remote_task_keys):
                if r not in fallback_exec_rows:
                    tel_high_end_extra += 1

        esc_count = len(esc_rows)
        high_end_total = remote_calls + esc_count + tel_high_end_extra

        if high_end_total > 0:
            hie_value = round(passed / high_end_total, 2)
            hie_note = None
        elif passed > 0:
            hie_value = None
            hie_note = "高端 AI 调用为 0（本机完全独立完成），不进行除零估算"
        else:
            hie_value = None
            hie_note = "暂无已通过任务样本"

        overview = {
            "total_tasks": total_tasks,
            "passed": passed,
            "failed": failed,
            "review": review,
            "escalated": escalated,
            "decided": decided,
            "pass_rate": round(passed / decided, 4) if decided > 0 else None,
            "first_pass_rate": round(fp_passed / len(fp_eligible), 4) if fp_eligible else None,
            "first_pass_n": len(fp_eligible),
            "local_independent_rate": round(local_passed / passed, 4) if passed > 0 else None,
            "avg_ms": round(sum(lat_samples) / len(lat_samples), 1) if lat_samples else None,
            "latency_n": len(lat_samples),
            "total_tokens": total_tokens,
            "avg_tokens_per_sec": round(tps_tokens / (tps_ms / 1000.0), 2) if tps_n > 0 and tps_ms > 0 else None,
            "throughput_n": tps_n,
            "kv_cache": {
                "n": kv_n,
                "prompt_tokens": kv_prompt,
                "cached_tokens": kv_cached,
                "hit_rate": round(kv_cached / kv_prompt, 4) if kv_prompt > 0 else None,
                "status": "measured" if kv_n > 0 else "unavailable",
            },
            "artifact_cache": {
                "hits": art_hits,
                "n": total_tasks,
                "hit_rate": round(art_hits / total_tasks, 4) if total_tasks > 0 else None,
            },
            "high_end_ai_calls": {
                "total": high_end_total,
                "remote_worker_calls": remote_calls,
                "escalations": esc_count,
                "telemetry_flagged_calls": tel_high_end_extra,
                "metric_type": "proxy",
            },
            "hie_proxy": {
                "value": hie_value,
                "passed_tasks": passed,
                "high_end_ai_calls": high_end_total,
                "metric_type": "proxy",
                "formula": "passed_tasks / high_end_ai_calls",
                "note": hie_note,
            },
        }

        # ---- Per-Scheduling Mode (rules / sync / async / adaptive) ----
        mode_groups = defaultdict(list)
        for r in exec_rows:
            m = (r.get("scheduling_mode") or "unknown").strip().lower() or "unknown"
            mode_groups[m].append(r)

        mode_keys = ["rules", "sync", "async", "adaptive"]
        for extra_k in sorted(mode_groups):
            if extra_k not in mode_keys and extra_k != "unknown":
                mode_keys.append(extra_k)
        if "unknown" in mode_groups:
            mode_keys.append("unknown")

        by_scheduling_mode = {}
        for mk in mode_keys:
            grp = mode_groups.get(mk, [])
            mp = sum(1 for r in grp if r.get("status") == "passed")
            mf = sum(1 for r in grp if r.get("status") == "failed")
            md = mp + mf
            m_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
            m_jev_used = sum(1 for r in grp if r.get("jev_used") == 1)
            m_jev_ms = [int(r["jev_ms"]) for r in grp if r.get("jev_ms") is not None and int(r["jev_ms"]) >= 0]
            m_kv_p = 0
            m_kv_c = 0
            m_kv_n = 0
            for r in grp:
                if bool(r.get("cache_hit")):
                    continue
                pt, ct = r.get("prompt_tokens"), r.get("cached_tokens")
                if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
                    m_kv_p += pt
                    m_kv_c += ct
                    m_kv_n += 1
            m_he = sum(1 for r in grp if not bool(r.get("cache_hit")) and ((r.get("worker_tier") or "local") != "local" or r.get("high_end_ai") == 1))
            by_scheduling_mode[mk] = {
                "n": len(grp),
                "passed": mp,
                "failed": mf,
                "decided_n": md,
                "pass_rate": round(mp / md, 4) if md > 0 else None,
                "avg_ms": round(sum(m_ms) / len(m_ms), 1) if m_ms else None,
                "latency_n": len(m_ms),
                "jev_used_count": m_jev_used,
                "jev_avg_ms": round(sum(m_jev_ms) / len(m_jev_ms), 1) if m_jev_ms else None,
                "jev_latency_n": len(m_jev_ms),
                "kv_cache_hit_rate": round(m_kv_c / m_kv_p, 4) if m_kv_p > 0 else None,
                "kv_cache_n": m_kv_n,
                "high_end_ai_calls": m_he,
            }

        # ---- Per-Model ----
        model_groups = defaultdict(list)
        for r in exec_rows:
            model_groups[(r.get("model") or "unknown", r.get("worker_tier") or "local")].append(r)
        by_model = []
        for (mname, tier), grp in model_groups.items():
            mp = sum(1 for r in grp if r.get("status") == "passed")
            mf = sum(1 for r in grp if r.get("status") == "failed")
            md = mp + mf
            m_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
            m_tok = sum(max(0, int(r.get("tokens") or 0)) for r in grp if not bool(r.get("cache_hit")))
            mt_tok = sum(int(r["tokens"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
            mt_ms = sum(int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
            kv_p, kv_c, kv_cnt = 0, 0, 0
            for r in grp:
                if bool(r.get("cache_hit")):
                    continue
                pt, ct = r.get("prompt_tokens"), r.get("cached_tokens")
                if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
                    kv_p += pt
                    kv_c += ct
                    kv_cnt += 1
            by_model.append({
                "model": mname,
                "worker_tier": tier,
                "n": len(grp),
                "passed": mp,
                "failed": mf,
                "decided_n": md,
                "pass_rate": round(mp / md, 4) if md > 0 else None,
                "avg_ms": round(sum(m_ms) / len(m_ms), 1) if m_ms else None,
                "total_tokens": m_tok,
                "avg_tokens_per_sec": round(mt_tok / (mt_ms / 1000.0), 2) if mt_ms > 0 else None,
                "kv_cache_hit_rate": round(kv_c / kv_p, 4) if kv_p > 0 else None,
                "kv_cache_n": kv_cnt,
            })
        by_model.sort(key=lambda x: (-x["n"], x["model"]))

        # ---- Per-Hardware ----
        hw_groups = defaultdict(list)
        for r in exec_rows:
            hw_groups[r.get("hardware_gpu") or "none"].append(r)
        by_hardware = []
        for gpu, grp in hw_groups.items():
            hp = sum(1 for r in grp if r.get("status") == "passed")
            hf = sum(1 for r in grp if r.get("status") == "failed")
            hd = hp + hf
            h_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
            ht_tok = sum(int(r["tokens"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
            ht_ms = sum(int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0 and (r.get("tokens") or 0) > 0)
            kv_p, kv_c, kv_cnt = 0, 0, 0
            for r in grp:
                if bool(r.get("cache_hit")):
                    continue
                pt, ct = r.get("prompt_tokens"), r.get("cached_tokens")
                if isinstance(pt, int) and pt > 0 and isinstance(ct, int) and 0 <= ct <= pt:
                    kv_p += pt
                    kv_c += ct
                    kv_cnt += 1
            by_hardware.append({
                "hardware_gpu": gpu,
                "testers_n": len({r["install_id"] for r in grp if r.get("install_id")}),
                "n": len(grp),
                "passed": hp,
                "failed": hf,
                "decided_n": hd,
                "pass_rate": round(hp / hd, 4) if hd > 0 else None,
                "avg_ms": round(sum(h_ms) / len(h_ms), 1) if h_ms else None,
                "avg_tokens_per_sec": round(ht_tok / (ht_ms / 1000.0), 2) if ht_ms > 0 else None,
                "kv_cache_hit_rate": round(kv_c / kv_p, 4) if kv_p > 0 else None,
                "kv_cache_n": kv_cnt,
            })
        by_hardware.sort(key=lambda x: (-x["n"], x["hardware_gpu"]))

        # ---- Per-Kind ----
        kind_groups = defaultdict(list)
        for r in exec_rows:
            kind_groups[r.get("kind") or "unknown"].append(r)
        by_kind = []
        for kname, grp in kind_groups.items():
            kp = sum(1 for r in grp if r.get("status") == "passed")
            kf = sum(1 for r in grp if r.get("status") == "failed")
            kd = kp + kf
            k_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
            by_kind.append({
                "kind": kname,
                "n": len(grp),
                "passed": kp,
                "failed": kf,
                "decided_n": kd,
                "pass_rate": round(kp / kd, 4) if kd > 0 else None,
                "avg_ms": round(sum(k_ms) / len(k_ms), 1) if k_ms else None,
            })
        by_kind.sort(key=lambda x: (-x["n"], x["kind"]))

        # ---- Per-Strategy ----
        attempt_task_keys = {
            (r["install_id"], r["task_id"])
            for r in attempt_rows
            if r.get("task_id") is not None
        }
        strat_source = list(attempt_rows) + [
            r for r in exec_rows
            if r.get("task_id") is None or (r["install_id"], r["task_id"]) not in attempt_task_keys
        ]
        strat_groups = defaultdict(list)
        for r in strat_source:
            sname = (r.get("strategy") or "direct").strip() or "direct"
            strat_groups[sname].append(r)
        by_strategy = []
        for sname, grp in strat_groups.items():
            sp = sum(1 for r in grp if (r.get("status") or "").lower() in ("passed", "succeeded", "ok"))
            sf = sum(1 for r in grp if (r.get("status") or "").lower() in ("failed", "error", "timeout", "loop_guard", "escalated"))
            sd = sp + sf
            s_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
            s_tok = sum(max(0, int(r.get("tokens") or 0)) for r in grp if not bool(r.get("cache_hit")))
            by_strategy.append({
                "strategy": sname,
                "n": len(grp),
                "succeeded": sp,
                "failed": sf,
                "decided_n": sd,
                "success_rate": round(sp / sd, 4) if sd > 0 else None,
                "avg_ms": round(sum(s_ms) / len(s_ms), 1) if s_ms else None,
                "total_tokens": s_tok,
            })
        by_strategy.sort(key=lambda x: (-x["n"], x["strategy"]))

        # ---- Per-Tester ----
        tester_groups = defaultdict(list)
        for r in exec_rows:
            tester_groups[r.get("install_id") or "unknown"].append(r)
        pkgs_by_tester = defaultdict(list)
        for p in matched_pkgs:
            pkgs_by_tester[p["install_id"]].append(p)
        by_tester = []
        for iid, grp in tester_groups.items():
            tp = sum(1 for r in grp if r.get("status") == "passed")
            tf = sum(1 for r in grp if r.get("status") == "failed")
            td = tp + tf
            t_ms = [int(r["ms"]) for r in grp if not bool(r.get("cache_hit")) and (r.get("ms") or 0) > 0]
            t_pkgs = pkgs_by_tester.get(iid, [])
            alias = t_pkgs[0]["tester_alias"] if t_pkgs else ""
            gpus = sorted({r.get("hardware_gpu") or "none" for r in grp})
            fws = sorted({r.get("framework_version") or "" for r in grp if r.get("framework_version")})
            by_tester.append({
                "install_id": iid,
                "tester_alias": alias,
                "packages_n": len(t_pkgs),
                "hardware_gpus": gpus,
                "framework_versions": fws,
                "n": len(grp),
                "passed": tp,
                "failed": tf,
                "decided_n": td,
                "pass_rate": round(tp / td, 4) if td > 0 else None,
                "avg_ms": round(sum(t_ms) / len(t_ms), 1) if t_ms else None,
            })
        by_tester.sort(key=lambda x: (-x["n"], x["install_id"]))

        # ---- Comparability Notice (Heterogeneous Hardware / Framework / Strategy Versions) ----
        hw_gpus = sorted({r.get("hardware_gpu") or "none" for r in rows}) if rows else []
        hw_sigs = set()
        fw_versions = set()
        strat_versions = set()
        for r in rows:
            if r.get("framework_version"):
                fw_versions.add(r["framework_version"])
        for p in matched_pkgs:
            if p.get("framework_version"):
                fw_versions.add(p["framework_version"])
            if p.get("strategy_version"):
                strat_versions.add(p["strategy_version"])
            hw_obj = _parse_json_obj(p.get("hardware_json"), {})
            hw_sigs.add((
                str(hw_obj.get("gpu_name") or "none"),
                hw_obj.get("cpu_cores"),
                hw_obj.get("ram_gb"),
            ))

        sorted_fw = sorted(fw_versions)
        sorted_strat = sorted(strat_versions)
        het_hw = len(hw_gpus) > 1 or len(hw_sigs) > 1
        het_fw = len(sorted_fw) > 1
        het_strat = len(sorted_strat) > 1

        comp_warnings = []
        if het_hw:
            comp_warnings.append(
                f"当前样本跨多套异构硬件环境（GPU: {', '.join(hw_gpus) or '多配置'}），"
                "直接对比耗时与吞吐存在硬件差异干扰，建议按 gpu 筛选后再做横向对照。"
            )
        if het_fw:
            comp_warnings.append(
                f"当前样本跨多个框架版本（{', '.join(sorted_fw)}），"
                "不同版本调度/策略实现可能存在差异，建议按 framework_version 筛选后对比。"
            )
        if het_strat:
            comp_warnings.append(
                f"当前样本跨多个策略版本（{', '.join(sorted_strat)}），请注意策略变更带来的结果差异。"
            )

        comparability_notice = {
            "comparable": not (het_hw or het_fw or het_strat),
            "heterogeneous_hardware": het_hw,
            "heterogeneous_framework": het_fw,
            "heterogeneous_strategy": het_strat,
            "hardware_gpus": hw_gpus,
            "framework_versions": sorted_fw,
            "strategy_versions": sorted_strat,
            "warnings": comp_warnings,
            "message": " ".join(comp_warnings),
        }

        return {
            "generated_at": now(),
            "filters": nf,
            "package_count": len(matched_pkgs),
            "tester_count": len({r["install_id"] for r in rows if r.get("install_id")}),
            "record_counts": {
                "total": len(rows),
                "task": len(task_rows),
                "attempt": len(attempt_rows),
                "telemetry": len(tel_rows),
                "experiment": len(exp_rows),
                "escalation": len(esc_rows),
            },
            "overview": overview,
            "by_scheduling_mode": by_scheduling_mode,
            "by_model": by_model,
            "by_hardware": by_hardware,
            "by_kind": by_kind,
            "by_strategy": by_strategy,
            "by_tester": by_tester,
            "comparability_notice": comparability_notice,
        }
