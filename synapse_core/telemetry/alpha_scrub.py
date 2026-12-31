"""Privacy scrubbing, anonymous install identity, hardware profiling, and alpha settings."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path

import synapse_core.telemetry.telemetry_core as telemetry
from synapse_core.common import (
    parse_iso_ts as _parse_ts,
    table_exists as _table_exists,
)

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


def _detect_nvidia_gpu(timeout: float = 2.0, *, run_fn=None) -> tuple[str | None, float | None]:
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
        proc = (run_fn or subprocess.run)(cmd, **kwargs)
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


def hardware_profile(*, run_fn=None) -> dict:
    """Collect ONLY non-identifying hardware specs (no serials, paths, hostnames, or usernames)."""
    sys_name = (platform.system() or "Unknown").strip()
    rel = (platform.release() or "").strip()
    if sys_name.lower() == "linux" and "-" in rel:
        rel = rel.split("-", 1)[0]
    os_name = f"{sys_name} {rel}".strip() if rel else sys_name
    os_name = _scrub_string(os_name, max_len=64)

    cpu_cores = os.cpu_count()
    ram_gb = _detect_ram_gb()
    gpu_name, gpu_vram_gb = _detect_nvidia_gpu(timeout=2.0, run_fn=run_fn)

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


