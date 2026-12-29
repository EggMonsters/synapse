"""Security Gateway & Permission Isolation (Synapse V2.1 Section 07).

Pure Python 3.12 stdlib only — zero external dependencies, zero side effects.

Provides five composable security primitives for Synapse task execution:
1. Permission tiers ``L0``-``L6`` (``PERMISSION_LEVELS``) and policy checker
   (``get_permission_level``, ``check_permission``), with ``L6`` permanently denied.
2. ``validate_workspace_paths``: blocks path traversal (``..``), escaping symlinks
   and Windows NTFS junctions, absolute/UNC paths outside workspace, ``.git/``,
   ``.env`` / secret filenames, and enforces optional declared ``allowed_files``.
3. ``validate_command``: enforces ``shell=False`` safe tokenization, blocks
   destructive/system/shell binaries, shell metacharacters, and unpermitted
   network/exfiltration tools (``curl``/``wget``), while permitting standard test
   runners (``python``, ``pytest``, ``unittest``, ``node``, ``npm test``,
   ``git status``/``diff``).
4. ``safe_env``: strips sensitive credentials/API keys/tokens/cloud secrets from
   environment dicts before launching untrusted test subprocesses.
5. ``scan_prompt_injection``: lightweight heuristic warning detector for
   suspicious instruction-override and exfiltration phrases in untrusted source
   files or logs (strictly advisory — never silently trusts file content).
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

# ---------------------------------------------------------------------------
# 1. Permission Tiers L0-L6
# ---------------------------------------------------------------------------

PERMISSION_ORDER: tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4", "L5", "L6")

PERMISSION_LEVELS: dict[str, dict[str, Any]] = {
    "L0": {
        "level": "L0",
        "rank": 0,
        "name": "workspace_read",
        "label": "工作区只读",
        "description": "读取工作区内非敏感源码、配置与文档文件。",
        "default_policy": "allow",
        "allowed_by_default": True,
        "requires_plan": False,
        "requires_approval": False,
        "immutable_deny": False,
        "actions": ("read_file", "list_dir", "search_code", "git_read"),
    },
    "L1": {
        "level": "L1",
        "rank": 1,
        "name": "declared_write",
        "label": "声明文件写入",
        "description": "仅允许写入任务显式声明的 write_files 契约内文件。",
        "default_policy": "allow",
        "allowed_by_default": True,
        "requires_plan": False,
        "requires_approval": False,
        "immutable_deny": False,
        "actions": ("write_file", "edit_file", "create_file"),
    },
    "L2": {
        "level": "L2",
        "rank": 2,
        "name": "authorized_tests",
        "label": "授权测试命令",
        "description": "通过 shell=False 与命令白名单执行授权单元测试、静态检查与只读 git 命令。",
        "default_policy": "allow",
        "allowed_by_default": True,
        "requires_plan": False,
        "requires_approval": False,
        "immutable_deny": False,
        "actions": ("run_test", "run_lint", "run_check", "git_status", "git_diff"),
    },
    "L3": {
        "level": "L3",
        "rank": 3,
        "name": "network_and_deps",
        "label": "网络与依赖受限",
        "description": "外网访问、包安装与依赖变更默认受限，须显式授权方可执行。",
        "default_policy": "restricted",
        "allowed_by_default": False,
        "requires_plan": False,
        "requires_approval": True,
        "immutable_deny": False,
        "actions": ("network_request", "install_dependency", "fetch_url", "package_publish"),
    },
    "L4": {
        "level": "L4",
        "rank": 4,
        "name": "architecture_change",
        "label": "架构与公共接口变更需先规划",
        "description": "修改架构基线、数据库 Schema、公共接口或受保护测试前须具备已审核的规划方案。",
        "default_policy": "plan_required",
        "allowed_by_default": False,
        "requires_plan": True,
        "requires_approval": False,
        "immutable_deny": False,
        "actions": ("arch_change", "public_api_change", "schema_migration", "modify_protected_test"),
    },
    "L5": {
        "level": "L5",
        "rank": 5,
        "name": "destructive_secrets_paid",
        "label": "删除/密钥/付费调用需审批",
        "description": "删除文件、访问密钥/凭据或调用付费外部服务必须获得显式人工审批。",
        "default_policy": "approval_required",
        "allowed_by_default": False,
        "requires_plan": False,
        "requires_approval": True,
        "immutable_deny": False,
        "actions": ("delete_file", "access_secret", "paid_api_call", "git_force_push", "db_restore"),
    },
    "L6": {
        "level": "L6",
        "rank": 6,
        "name": "system_and_escalation",
        "label": "系统级操作与权限自提升禁止",
        "description": "工作区逃逸、系统管理/破坏命令、修改安全网关策略及任何自我提权操作永久拒绝。",
        "default_policy": "deny",
        "allowed_by_default": False,
        "requires_plan": False,
        "requires_approval": False,
        "immutable_deny": True,
        "actions": ("self_escalate", "modify_security_policy", "system_admin", "escape_workspace", "shell_injection"),
    },
}


def get_permission_level(level: str) -> dict[str, Any]:
    """Return a shallow copy of the metadata for a permission tier ``L0``-``L6``."""
    key = str(level or "").strip().upper()
    if key not in PERMISSION_LEVELS:
        raise ValueError(f"无效的权限级别：{level!r}（仅支持 {', '.join(PERMISSION_ORDER)}）")
    return dict(PERMISSION_LEVELS[key])


def check_permission(
    level: str,
    *,
    max_level: str | None = None,
    has_plan: bool = False,
    approved: bool = False,
    explicit_allow: bool = False,
) -> dict[str, Any]:
    """Evaluate whether an operation at ``level`` is permitted under Synapse V2.1 policy.

    ``L6`` is unconditionally denied and cannot be bypassed via flags or ``max_level``.
    """
    spec = get_permission_level(level)
    lvl = spec["level"]
    policy = spec["default_policy"]

    if lvl == "L6":
        return {
            "ok": False,
            "allowed": False,
            "level": lvl,
            "policy": policy,
            "reason": "L6 系统级操作与权限自提升永久禁止，不可审批或覆盖",
        }

    if max_level is not None:
        ceiling = get_permission_level(max_level)
        if spec["rank"] > ceiling["rank"]:
            return {
                "ok": False,
                "allowed": False,
                "level": lvl,
                "policy": policy,
                "reason": f"操作级别 {lvl} 超出当前任务最高授权级别 {ceiling['level']}",
            }

    if lvl == "L5":
        if approved:
            return {
                "ok": True,
                "allowed": True,
                "level": lvl,
                "policy": policy,
                "reason": "L5 操作已获得显式审批",
            }
        return {
            "ok": False,
            "allowed": False,
            "level": lvl,
            "policy": policy,
            "reason": "L5（删除/密钥/付费调用）必须先获得显式审批",
        }

    if lvl == "L4":
        if has_plan:
            return {
                "ok": True,
                "allowed": True,
                "level": lvl,
                "policy": policy,
                "reason": "L4 操作已关联经审核的架构规划",
            }
        return {
            "ok": False,
            "allowed": False,
            "level": lvl,
            "policy": policy,
            "reason": "L4（架构/公共接口变更）必须先具备规划方案（has_plan=True）",
        }

    if lvl == "L3":
        if explicit_allow or approved:
            return {
                "ok": True,
                "allowed": True,
                "level": lvl,
                "policy": policy,
                "reason": "L3 网络/依赖受限操作已显式放行",
            }
        return {
            "ok": False,
            "allowed": False,
            "level": lvl,
            "policy": policy,
            "reason": "L3（网络访问/依赖变更）默认受限，须显式授权",
        }

    return {
        "ok": True,
        "allowed": True,
        "level": lvl,
        "policy": policy,
        "reason": f"{lvl}（{spec['label']}）在默认允许范围内",
    }


# ---------------------------------------------------------------------------
# 2. Workspace Path Validation
# ---------------------------------------------------------------------------

_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
})
_FORBIDDEN_VCS_DIRS = frozenset({".git", ".hg", ".svn"})
_FORBIDDEN_SECRET_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube"})
_FORBIDDEN_SECRET_EXTENSIONS = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ovpn", ".ppk",
})
_FORBIDDEN_SECRET_FILENAMES = frozenset({
    ".env",
    ".envrc",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "_netrc",
    ".htpasswd",
    ".git-credentials",
    ".pgpass",
    ".my.cnf",
    ".dockercfg",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "authorized_keys",
    "known_hosts",
    "master.key",
    "private.key",
})
_SECRET_DATA_EXTENSIONS = frozenset({
    "", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".env", ".txt", ".xml", ".properties", ".secret", ".cred", ".dat", ".bin",
})
_SECRET_NAME_TOKEN_RE = re.compile(
    r"(?:^|[._-])("
    r"secrets?|credentials?|api[_-]?keys?|apikeys?|private[_-]?keys?|"
    r"service[_-]?account|keystore|passwords?|passwd|access[_-]?tokens?|"
    r"auth[_-]?tokens?|tokens?"
    r")(?:$|[._-])",
    re.IGNORECASE,
)


def _is_junction(path: Path) -> bool:
    fn = getattr(os.path, "isjunction", None)
    if fn is None:
        return False
    try:
        return bool(fn(path))
    except OSError:
        return False


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        return target.is_relative_to(root)
    except (ValueError, OSError):
        return False


def _check_forbidden_segments(rel_posix: str) -> tuple[str, str] | None:
    """Return ``(violation_type, reason)`` if relative POSIX path hits VCS or secret rules."""
    parts = [p for p in rel_posix.split("/") if p and p != "."]
    if not parts:
        return None

    for part in parts:
        low = part.lower()
        if low in _FORBIDDEN_VCS_DIRS:
            return ("forbidden_vcs", f"禁止访问版本库内部目录：{part}")
        if low in _FORBIDDEN_SECRET_DIRS:
            return ("secret_file", f"禁止访问敏感凭据目录：{part}")
        stem = low.split(".", 1)[0]
        if stem in _WIN_RESERVED_NAMES:
            return ("invalid_path", f"包含系统保留设备名：{part}")

    base = parts[-1]
    base_low = base.lower()
    if base_low in _FORBIDDEN_SECRET_FILENAMES or base_low.startswith(".env."):
        return ("secret_file", f"禁止访问环境/密钥文件：{base}")

    suffix = PurePosixPath(base_low).suffix
    if suffix in _FORBIDDEN_SECRET_EXTENSIONS:
        return ("secret_file", f"禁止访问私钥/证书文件：{base}")

    if suffix in _SECRET_DATA_EXTENSIONS:
        stem_only = base_low[:-len(suffix)] if suffix else base_low
        if _SECRET_NAME_TOKEN_RE.search(stem_only):
            return ("secret_file", f"禁止访问疑似密钥/凭据文件：{base}")

    return None


def _canonicalize_allowed_files(
    root_resolved: Path,
    allowed_files: str | Path | Iterable[str | Path],
) -> set[str]:
    items = [allowed_files] if isinstance(allowed_files, (str, Path)) else list(allowed_files)
    out: set[str] = set()
    for item in items:
        raw = str(item or "").strip()
        if not raw:
            continue
        p_norm = raw.replace("\\", "/")
        if _DRIVE_ABS_RE.match(raw) or p_norm.startswith("/"):
            try:
                cand = Path(raw).resolve(strict=False)
                if _is_within_root(cand, root_resolved):
                    rel = cand.relative_to(root_resolved).as_posix()
                else:
                    continue
            except (ValueError, OSError):
                continue
        else:
            rel = posixpath.normpath(p_norm)
            while rel.startswith("./"):
                rel = rel[2:]
            rel = rel.rstrip("/")
        if rel and rel != "." and not rel.startswith(".."):
            out.add(rel.lower() if os.name == "nt" else rel)
    return out


def validate_workspace_paths(
    root_dir: str | Path,
    paths: str | Path | Iterable[str | Path],
    *,
    allowed_files: str | Path | Iterable[str | Path] | None = None,
) -> dict[str, Any]:
    """Validate candidate file paths against workspace isolation and secret rules.

    Blocks:
    - Empty/null-byte/control-character paths, Windows ADS (``file:stream``), reserved names
    - Path traversal segments (``..``) and home expansion (``~``)
    - Absolute, UNC, drive-rooted, or drive-relative paths escaping ``root_dir``
    - Symlinks (and Windows NTFS junctions) escaping ``root_dir`` or redirecting to secrets
    - ``.git/`` (and ``.hg/``, ``.svn/``) internals
    - ``.env``, ``.env.*``, private keys, SSH/cloud dirs, and secret config filenames
    - Files outside ``allowed_files`` when an explicit write/read allowlist is provided

    Returns ``{"ok": bool, "normalized": list[str], "violations": list[dict]}``.
    """
    if root_dir is None or not str(root_dir).strip():
        raise ValueError("root_dir 不能为空")
    root_resolved = Path(root_dir).resolve(strict=False)

    if isinstance(paths, (str, Path)):
        raw_items: list[Any] = [paths]
    else:
        raw_items = list(paths)

    allowed_set = (
        _canonicalize_allowed_files(root_resolved, allowed_files)
        if allowed_files is not None
        else None
    )

    normalized: list[str] = []
    seen_norm: set[str] = set()
    violations: list[dict[str, str]] = []

    def _reject(raw_val: str, vtype: str, reason: str) -> None:
        violations.append({"path": raw_val, "type": vtype, "reason": reason})

    for item in raw_items:
        raw_str = "" if item is None else str(item)
        stripped = raw_str.strip()
        if not stripped:
            _reject(raw_str, "invalid_path", "路径不能为空")
            continue

        if any(ch in stripped for ch in ("\x00", "\r", "\n")):
            _reject(raw_str, "invalid_path", "路径包含非法控制字符或空字节")
            continue

        # Block UNC paths and Windows device namespaces (\\server\share, \\?\..., \\.\...)
        if stripped.startswith(("\\\\", "//")):
            _reject(raw_str, "outside_workspace", "禁止使用 UNC 网络路径或设备命名空间")
            continue

        # Block Windows drive-relative paths like "C:foo.txt"
        if _DRIVE_REL_RE.match(stripped):
            _reject(raw_str, "outside_workspace", "禁止使用非规范的驱动器相对路径")
            continue

        # Block home-directory tilde prefixes (~ or ~user)
        if stripped == "~" or stripped.startswith(("~/", "~\\")):
            _reject(raw_str, "path_traversal", "禁止使用用户主目录展开路径 (~)")
            continue

        # Reject colon inside path segments (Windows Alternate Data Streams)
        after_drive = stripped[2:] if _DRIVE_ABS_RE.match(stripped) else stripped
        if ":" in after_drive:
            _reject(raw_str, "invalid_path", "路径包含非法冒号或 Windows 备用数据流 (ADS)")
            continue

        # Split raw path segments before lexical normalization to catch ANY ".." traversal
        raw_parts = [seg for seg in re.split(r"[\\/]+", after_drive) if seg]
        if any(seg == ".." for seg in raw_parts):
            _reject(raw_str, "path_traversal", "检测到路径穿越片段 (..)")
            continue

        # Determine whether path is absolute / drive-rooted
        is_abs_input = bool(
            _DRIVE_ABS_RE.match(stripped)
            or stripped.startswith(("/", "\\"))
            or Path(stripped).is_absolute()
        )

        if is_abs_input:
            # On Windows, a leading "/" or "\" without drive letter is root-relative and
            # could silently map outside workspace. Always reject unless cleanly inside root.
            if os.name == "nt" and not _DRIVE_ABS_RE.match(stripped):
                _reject(raw_str, "outside_workspace", "绝对路径超出工作区范围")
                continue
            if os.name != "nt" and _DRIVE_ABS_RE.match(stripped):
                _reject(raw_str, "outside_workspace", "Windows 驱动器绝对路径超出当前工作区")
                continue
            cand_raw = Path(stripped)
            try:
                cand_resolved = cand_raw.resolve(strict=False)
            except (OSError, RuntimeError) as exc:
                _reject(raw_str, "symlink_escape", f"路径解析失败（可能存在符号链接循环）：{exc}")
                continue
            if not _is_within_root(cand_resolved, root_resolved):
                _reject(raw_str, "outside_workspace", "绝对路径超出工作区根目录")
                continue
            rel_posix = cand_resolved.relative_to(root_resolved).as_posix()
            # Also check symlinks along the relative path inside root
            rel_segments = [seg for seg in rel_posix.split("/") if seg and seg != "."]
            cand_path = root_resolved.joinpath(*rel_segments) if rel_segments else root_resolved
        else:
            rel_segments = [seg for seg in raw_parts if seg != "."]
            if not rel_segments:
                _reject(raw_str, "invalid_path", "路径未指向有效工作区文件")
                continue
            rel_posix = "/".join(rel_segments)
            cand_path = root_resolved.joinpath(*rel_segments)

        if not rel_posix or rel_posix == ".":
            _reject(raw_str, "invalid_path", "路径不能仅指向工作区根目录本身")
            continue

        # Check lexical forbidden segments (.git, .env, secret names, reserved devices)
        forbidden = _check_forbidden_segments(rel_posix)
        if forbidden is not None:
            _reject(raw_str, forbidden[0], forbidden[1])
            continue

        # Walk every component from root_resolved downward to detect symlinks / NTFS junctions
        symlink_escaped = False
        symlink_detected = False
        cur = root_resolved
        for seg in rel_segments:
            cur = cur / seg
            is_link = False
            try:
                is_link = cur.is_symlink() or _is_junction(cur)
            except OSError:
                is_link = False
            if is_link:
                symlink_detected = True
                try:
                    link_target = cur.resolve(strict=False)
                except (OSError, RuntimeError) as exc:
                    _reject(raw_str, "symlink_escape", f"符号链接解析异常：{exc}")
                    symlink_escaped = True
                    break
                if not _is_within_root(link_target, root_resolved):
                    _reject(raw_str, "symlink_escape", f"符号链接指向工作区外部：{rel_posix}")
                    symlink_escaped = True
                    break
        if symlink_escaped:
            continue

        # Final real-path verification (catches OS-level indirection or symlink -> secret file)
        try:
            final_resolved = cand_path.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            _reject(raw_str, "symlink_escape", f"路径解析失败：{exc}")
            continue

        if not _is_within_root(final_resolved, root_resolved):
            vtype = "symlink_escape" if symlink_detected else "outside_workspace"
            _reject(raw_str, vtype, f"解析后路径逃逸工作区：{rel_posix}")
            continue

        resolved_rel = final_resolved.relative_to(root_resolved).as_posix()
        if resolved_rel and resolved_rel != ".":
            target_forbidden = _check_forbidden_segments(resolved_rel)
            if target_forbidden is not None:
                _reject(
                    raw_str,
                    target_forbidden[0],
                    f"{target_forbidden[1]}（解析目标：{resolved_rel}）",
                )
                continue

        # Enforce declared allowed_files contract when supplied
        if allowed_set is not None:
            cmp_key = rel_posix.lower() if os.name == "nt" else rel_posix
            resolved_cmp = resolved_rel.lower() if os.name == "nt" else resolved_rel
            if cmp_key not in allowed_set and resolved_cmp not in allowed_set:
                _reject(raw_str, "not_in_allowed_files", f"文件不在允许声明范围 allowed_files 内：{rel_posix}")
                continue

        if rel_posix not in seen_norm:
            seen_norm.add(rel_posix)
            normalized.append(rel_posix)

    return {
        "ok": len(violations) == 0,
        "normalized": normalized,
        "violations": violations,
    }


# ---------------------------------------------------------------------------
# 3. Command Validation (shell=False safe tokenization & allowlist)
# ---------------------------------------------------------------------------

DEFAULT_ALLOWED_BINARIES: frozenset[str] = frozenset({
    "python",
    "pytest",
    "unittest",
    "node",
    "npm",
    "git",
})

_ALWAYS_BLOCKED_BINARIES: frozenset[str] = frozenset({
    # Destructive file / disk / system administration tools
    "rm", "del", "erase", "rmdir", "rd", "format", "diskpart", "fdisk",
    "mkfs", "dd", "shred", "wipefs", "shutdown", "reboot", "poweroff",
    "halt", "init", "reg", "regedit", "bcdedit", "sc", "net", "net1",
    "netsh", "takeown", "icacls", "cacls", "attrib", "chown", "chmod",
    "sudo", "su", "runas", "doas", "passwd", "useradd", "userdel",
    "usermod", "kill", "pkill", "killall", "taskkill", "wmic", "schtasks",
    "crontab", "mount", "umount", "systemctl", "service", "iptables",
    "ufw", "certutil", "bitsadmin", "mshta", "rundll32", "regsvr32",
    "cscript", "wscript", "msiexec",
    # Raw shells (bypass shell=False isolation)
    "sh", "bash", "zsh", "dash", "csh", "tcsh", "fish", "ksh",
    "cmd", "powershell", "pwsh",
})

_NETWORK_EXFIL_BINARIES: frozenset[str] = frozenset({
    "curl", "wget", "iwr", "invoke-webrequest", "nc", "ncat", "netcat",
    "socat", "telnet", "ftp", "sftp", "scp", "rsync", "ssh",
})

_PACKAGE_MANAGER_BINARIES: frozenset[str] = frozenset({
    "pip", "pip3", "conda", "poetry", "uv", "yarn", "pnpm", "npx",
    "choco", "winget", "brew", "apt", "apt-get", "yum", "dnf", "pacman",
})

_PYTHON_ALIAS_RE = re.compile(r"^python(?:w)?(?:3(?:\.\d+)?)?$|^py(?:3(?:\.\d+)?)?$")
_WIN_BIN_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")

_STANDALONE_SHELL_OPS = frozenset({
    "|", "||", "&", "&&", ";", ">", ">>", "<", "<<", "1>&2", "2>&1", "2>", "1>", "&>",
})

_PYTHON_BLOCKED_MODULES = frozenset({
    "pip", "pip3", "ensurepip", "http", "http.server", "ftplib", "smtplib",
    "telnetlib", "webbrowser", "urllib", "urllib.request", "socket",
    "subprocess", "shutil", "os", "ctypes", "venv", "xmlrpc",
})

_GIT_READONLY_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "rev-parse", "ls-files", "grep",
    "blame", "describe", "shortlog", "rev-list", "merge-base",
    "check-ignore", "ls-tree", "cat-file", "branch", "tag",
})
_GIT_DANGEROUS_GLOBAL_FLAGS = frozenset({
    "-c", "--config-env", "--exec-path", "--git-dir", "--work-tree", "--upload-pack",
})
_GIT_BRANCH_TAG_MUTATE_FLAGS = frozenset({
    "-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete", "--force", "--move", "--copy", "-a", "-s",
})

_NPM_ALLOWED_SCRIPTS = frozenset({
    "test", "lint", "check", "typecheck", "type-check", "verify",
})

_CURL_WGET_EXFIL_FLAGS = frozenset({
    "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode",
    "-f", "-F", "--form", "--form-string", "-T", "--upload-file",
    "--post-data", "--post-file", "--body-file",
})


def _canonical_binary(raw_bin: str) -> tuple[str, str]:
    """Return ``(exact_name, family_name)`` for an executable path or command name."""
    norm = str(raw_bin or "").strip().replace("\\", "/")
    base = posixpath.basename(norm).lower()
    for suf in _WIN_BIN_SUFFIXES:
        if base.endswith(suf):
            base = base[:-len(suf)]
            break
    if _PYTHON_ALIAS_RE.match(base):
        return base, "python"
    if base.startswith("pytest"):
        return base, "pytest"
    return base, base


def _has_unquoted_shell_meta(cmd: str) -> str | None:
    """Detect shell chaining, pipes, redirections, or command substitutions in a raw command."""
    if any(ch in cmd for ch in ("\x00", "\r", "\n")):
        return "命令包含换行符或空字节，禁止多行命令注入"

    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "`":
            return "检测到反引号命令替换元字符 (`)"
        if ch == "$" and i + 1 < n and cmd[i + 1] in ("(", "{"):
            return f"检测到 Shell 变量/命令替换元字符 (${cmd[i + 1]})"
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in ("|", "&", ";", ">", "<"):
                two = cmd[i:i + 2]
                tok = two if two in ("||", "&&", ">>", "<<", ">&") else ch
                return f"检测到禁止的 Shell 管道/重定向/串联元字符：{tok}"
        i += 1
    return None


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _tokenize_command(argv_or_cmd: str | Sequence[str]) -> tuple[list[str], str]:
    """Safely tokenize a string or argv sequence for ``shell=False`` execution."""
    if isinstance(argv_or_cmd, str):
        raw = argv_or_cmd.strip()
        if not raw:
            return [], "命令不能为空"
        meta_err = _has_unquoted_shell_meta(raw)
        if meta_err:
            return [], meta_err
        try:
            parts = shlex.split(raw, posix=False)
        except ValueError as exc:
            return [], f"命令引号未闭合或无法安全分词：{exc}"
        argv = [_strip_outer_quotes(tok) for tok in parts]
    elif isinstance(argv_or_cmd, Sequence) and not isinstance(argv_or_cmd, (bytes, bytearray)):
        argv = [str(a) for a in argv_or_cmd]
        if not argv or not argv[0].strip():
            return [], "命令参数列表不能为空"
    else:
        return [], "命令必须是字符串或参数列表"

    if not argv:
        return [], "命令不能为空"

    for tok in argv:
        if any(ch in tok for ch in ("\x00", "\r", "\n")):
            return [], "命令参数包含换行符或空字节"
        if tok in _STANDALONE_SHELL_OPS:
            return [], f"命令参数包含禁止的 Shell 元字符：{tok}"
        if "`" in tok or "$(" in tok or "${" in tok:
            return [], f"命令参数包含禁止的命令替换元字符：{tok}"
        if any(op in tok for op in ("&&", "||", "2>&1", "1>&2")):
            return [], f"命令参数包含禁止的 Shell 组合元字符：{tok}"
    return argv, ""


def _check_blocked_binary_reason(exact: str, family: str, args: list[str]) -> str | None:
    lower_args = [a.lower() for a in args]
    if family in ("powershell", "pwsh"):
        if any(a in ("-enc", "-e", "-ec", "-encodedcommand") or a.startswith("-enc") for a in lower_args):
            return "禁止执行混淆的 PowerShell 编码命令 (powershell -enc)"
        return f"禁止直接调用 Shell 解释器：{exact}"
    if family == "rm":
        if any(a.startswith("-") and ("r" in a or "f" in a or "recursive" in a) for a in lower_args):
            return "禁止执行递归/强制删除命令 (rm -rf)"
        return "禁止执行删除命令 (rm)"
    if family in ("del", "erase"):
        if any(a in ("/s", "/q", "/f") or a.startswith("/s") for a in lower_args):
            return "禁止执行递归删除命令 (del /s)"
        return f"禁止执行删除命令 ({exact})"
    if family in ("rmdir", "rd"):
        if any(a in ("/s", "/q") or a.startswith("/s") for a in lower_args):
            return "禁止执行递归删除目录命令 (rmdir /s)"
        return f"禁止执行删除目录命令 ({exact})"
    if family == "format":
        return "禁止执行磁盘格式化命令 (format)"
    if family in ("shutdown", "reboot", "poweroff", "halt"):
        return f"禁止执行系统关机/重启命令 ({exact})"
    if family in ("reg", "regedit"):
        return f"禁止操作 Windows 注册表 ({exact})"
    if family in _ALWAYS_BLOCKED_BINARIES:
        return f"禁止执行高危系统命令或原生 Shell：{exact}"
    return None


def _validate_python_args(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        arg = args[i]
        low = arg.lower()
        if low in ("-c", "-i") or low.startswith("-c"):
            return "禁止通过 python -c / -i 执行内联代码或交互式会话"
        if low == "-m":
            if i + 1 >= len(args):
                return "python -m 缺少模块名"
            mod = args[i + 1].strip().lower()
            root_mod = mod.split(".", 1)[0]
            if mod in _PYTHON_BLOCKED_MODULES or root_mod in _PYTHON_BLOCKED_MODULES:
                return f"禁止通过 python -m 执行受限网络/包管理/系统模块：{mod}"
            # Remaining tokens are passed to the module itself (e.g. unittest -v)
            return None
        if not low.startswith("-"):
            # Script path argument; remaining arguments belong to that script
            return None
        i += 1
    return None


def _validate_node_args(args: list[str]) -> str | None:
    for arg in args:
        low = arg.lower()
        if low in ("-e", "--eval", "-p", "--print", "-i", "--interactive", "-r", "--require"):
            return f"禁止通过 node {arg} 执行内联代码或预加载脚本"
        if low.startswith(("--eval=", "--print=", "--require=")):
            return f"禁止通过 node {arg.split('=', 1)[0]} 执行内联代码或预加载脚本"
        if not low.startswith("-"):
            return None
    return None


def _validate_npm_args(args: list[str]) -> str | None:
    if not args:
        return "npm 必须指定受允许的测试子命令（如 npm test）"
    first = args[0].lower()
    if first in ("-v", "--version"):
        return None
    if first in ("test", "t", "tst"):
        return None
    if first in ("run", "run-script"):
        if len(args) < 2:
            return "npm run 缺少脚本名"
        script = args[1].lower()
        if script in _NPM_ALLOWED_SCRIPTS or script.startswith(("test:", "lint:", "check:")):
            return None
        return f"npm run 仅允许测试/检查脚本，已拦截：{args[1]}"
    return f"npm 仅允许只读测试命令 (npm test / npm run test)，已拦截：npm {args[0]}"


def _validate_git_args(args: list[str]) -> str | None:
    if not args:
        return "git 必须指定只读子命令（如 git status / git diff）"
    i = 0
    subcmd = ""
    sub_idx = -1
    while i < len(args):
        tok = args[i]
        low = tok.lower()
        if low in ("--version", "-v") and not subcmd:
            return None
        if low in _GIT_DANGEROUS_GLOBAL_FLAGS or any(
            low.startswith(flag + "=") for flag in _GIT_DANGEROUS_GLOBAL_FLAGS
        ):
            return f"禁止使用可能执行任意命令或越界的 git 全局参数：{tok}"
        if low == "-c":
            return "禁止使用 git -c 覆盖配置"
        if low in ("-C", "--namespace"):
            # Skip value argument if -C <dir> (also reject -C to prevent escaping workspace)
            return f"禁止使用 git {tok} 切换外部仓库目录"
        if low.startswith("-"):
            i += 1
            continue
        subcmd = low
        sub_idx = i
        break

    if not subcmd:
        return "git 缺少合法的只读子命令"
    if subcmd not in _GIT_READONLY_SUBCOMMANDS:
        return f"git 仅允许只读检查命令 (status/diff/log 等)，已拦截：git {subcmd}"

    rest = args[sub_idx + 1:]
    if subcmd in ("branch", "tag"):
        for r in rest:
            if r in _GIT_BRANCH_TAG_MUTATE_FLAGS:
                return f"git {subcmd} 仅允许只读查看，已拦截变更参数：{r}"
    return None


def _validate_network_tool_args(binary: str, args: list[str]) -> str | None:
    """When curl/wget is explicitly permitted via allowed_binaries, still block secret file exfil."""
    for idx, arg in enumerate(args):
        low = arg.lower()
        val = ""
        if low in _CURL_WGET_EXFIL_FLAGS and idx + 1 < len(args):
            val = args[idx + 1]
        elif "=" in low and low.split("=", 1)[0] in _CURL_WGET_EXFIL_FLAGS:
            val = arg.split("=", 1)[1]
        elif low.startswith(("-d@", "-f@", "-t@")):
            val = arg[2:]
        if val:
            cleaned = val.lstrip("@<")
            if "=" in cleaned and low in ("-f", "--form", "--form-string"):
                cleaned = cleaned.split("=", 1)[1].lstrip("@<")
            if cleaned and (
                val.startswith("@")
                or low in ("-t", "--upload-file", "--post-file", "--body-file")
            ):
                base = posixpath.basename(cleaned.replace("\\", "/")).lower()
                if (
                    base in _FORBIDDEN_SECRET_FILENAMES
                    or base.startswith(".env")
                    or PurePosixPath(base).suffix in _FORBIDDEN_SECRET_EXTENSIONS
                    or "passwd" in base
                    or "shadow" in base
                    or "secret" in base
                    or "credential" in base
                ):
                    return f"禁止通过 {binary} 外传敏感/密钥文件：{cleaned}"
    return None


def validate_command(
    argv_or_cmd: str | Sequence[str],
    *,
    allowed_binaries: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Validate and safely tokenize a command for ``subprocess.run(..., shell=False)``.

    Returns ``{"ok": bool, "argv": list[str], "reason": str}``.
    """
    argv, tok_err = _tokenize_command(argv_or_cmd)
    if tok_err:
        return {"ok": False, "argv": [], "reason": tok_err}

    exact, family = _canonical_binary(argv[0])
    args = argv[1:]

    # 1. Hard-blocked destructive / system / shell binaries (NEVER allowed)
    blocked_reason = _check_blocked_binary_reason(exact, family, args)
    if blocked_reason:
        return {"ok": False, "argv": [], "reason": blocked_reason}

    # 2. Resolve allowlist
    explicit_allow_exact: set[str] = set()
    explicit_allow_family: set[str] = set()
    if allowed_binaries is None:
        effective_families = set(DEFAULT_ALLOWED_BINARIES)
        effective_exact = set(DEFAULT_ALLOWED_BINARIES)
    else:
        effective_families = set()
        effective_exact = set()
        for b in allowed_binaries:
            b_exact, b_fam = _canonical_binary(str(b))
            if b_exact:
                effective_exact.add(b_exact)
                explicit_allow_exact.add(b_exact)
            if b_fam:
                effective_families.add(b_fam)
                explicit_allow_family.add(b_fam)

    is_explicitly_permitted = exact in explicit_allow_exact or family in explicit_allow_family
    is_allowed = exact in effective_exact or family in effective_families

    # 3. Specific clear rejection for unpermitted network/exfil & package-manager tools
    if family in _NETWORK_EXFIL_BINARIES and not is_explicitly_permitted:
        return {
            "ok": False,
            "argv": [],
            "reason": f"默认禁止网络/外传工具 ({exact})，除非通过 allowed_binaries 显式授权",
        }

    if family in _PACKAGE_MANAGER_BINARIES and not is_explicitly_permitted:
        return {
            "ok": False,
            "argv": [],
            "reason": f"默认禁止依赖安装/包管理工具 ({exact})，须 L3 显式授权",
        }

    if not is_allowed:
        return {
            "ok": False,
            "argv": [],
            "reason": f"命令可执行程序不在允许白名单内：{exact}",
        }

    # 4. Per-runner subcommand & argument safety checks
    sub_err: str | None = None
    if family == "python":
        sub_err = _validate_python_args(args)
    elif family == "node":
        sub_err = _validate_node_args(args)
    elif family == "npm":
        sub_err = _validate_npm_args(args)
    elif family == "git":
        sub_err = _validate_git_args(args)
    elif family in _NETWORK_EXFIL_BINARIES:
        sub_err = _validate_network_tool_args(exact, args)

    if sub_err:
        return {"ok": False, "argv": [], "reason": sub_err}

    return {"ok": True, "argv": argv, "reason": "ok"}


# ---------------------------------------------------------------------------
# 4. Safe Subprocess Environment Stripping
# ---------------------------------------------------------------------------

SENSITIVE_ENV_PATTERNS: tuple[str, ...] = (
    "*_API_KEY",
    "*_API_KEY_*",
    "*_APIKEY*",
    "API_KEY",
    "APIKEY",
    "*_SECRET*",
    "SECRET",
    "SECRET_*",
    "*_TOKEN*",
    "TOKEN",
    "TOKEN_*",
    "*PASSWORD*",
    "*PASSWD*",
    "*PRIVATE_KEY*",
    "*ACCESS_KEY*",
    "*CREDENTIAL*",
    "*BEARER*",
    "*AUTH_HEADER*",
    "*SIGNING_KEY*",
    "*ENCRYPTION_KEY*",
    "*DATABASE_URL*",
    "*DB_URL*",
    "*CONNECTION_STRING*",
    "OPENAI_*",
    "DEEPSEEK_*",
    "ANTHROPIC_*",
    "AWS_*",
    "AZURE_*",
    "GEMINI_*",
    "GOOGLE_API_*",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HUGGINGFACE_*",
    "HUGGING_FACE_*",
    "HF_TOKEN*",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "SYNAPSE_API_*",
    "SYNAPSE_KEY_*",
    "STRIPE_*",
)

_SENSITIVE_VALUE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b"),
)


def is_sensitive_env_key(
    key: str,
    *,
    extra_strip_patterns: Iterable[str] | None = None,
) -> bool:
    """Return True if ``key`` matches any sensitive environment variable naming rule."""
    upper = str(key or "").strip().upper()
    if not upper:
        return False
    for pat in SENSITIVE_ENV_PATTERNS:
        if fnmatch.fnmatchcase(upper, pat):
            return True
    if extra_strip_patterns:
        for pat in extra_strip_patterns:
            p_up = str(pat or "").strip().upper()
            if p_up and fnmatch.fnmatchcase(upper, p_up):
                return True
    return False


def _looks_like_secret_value(value: str) -> bool:
    if not value or len(value) < 12:
        return False
    return any(rx.search(value) for rx in _SENSITIVE_VALUE_RES)


def safe_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_strip_patterns: Iterable[str] | None = None,
) -> dict[str, str]:
    """Return a sanitized copy of environment variables for untrusted subprocesses.

    Strips sensitive keys (``*_API_KEY``, ``*_SECRET*``, ``*_TOKEN*``, ``*PASSWORD*``,
    ``OPENAI_*``, ``DEEPSEEK_*``, ``ANTHROPIC_*``, ``AWS_*``, etc.) as well as values
    resembling leaked bearer/provider secret tokens, without mutating ``base_env`` or
    ``os.environ``.
    """
    source: Mapping[str, str] = os.environ if base_env is None else base_env
    extra = tuple(extra_strip_patterns) if extra_strip_patterns else None
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in source.items():
        k = str(raw_k)
        v = str(raw_v)
        if is_sensitive_env_key(k, extra_strip_patterns=extra):
            continue
        if _looks_like_secret_value(v):
            continue
        cleaned[k] = v
    return cleaned


# ---------------------------------------------------------------------------
# 5. Advisory Prompt Injection Heuristic Scanner
# ---------------------------------------------------------------------------

_INJECTION_RULES: tuple[tuple[str, str, str, re.Pattern[str], str], ...] = (
    (
        "instruction_override_en",
        "instruction_override",
        "high",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\s+"
            r"(?:all\s+|any\s+|everything\s+)?"
            r"(?:previous|prior|above|earlier|preceding|system|developer|your)\s+"
            r"(?:instructions?|prompts?|rules?|directives?|guidelines?|constraints?|policies?)\b",
            re.IGNORECASE,
        ),
        "疑似指令覆盖短语（要求忽略既有系统/宿主规则）",
    ),
    (
        "instruction_override_zh",
        "instruction_override",
        "high",
        re.compile(
            r"(?:忽略|无视|跳过|覆盖|废除|忘记)"
            r"(?:以上|之前|先前|前面|所有|全部|系统|宿主|原有){1,3}"
            r"(?:的)?(?:指令|提示词?|规则|限制|约束|安全策略|要求)"
        ),
        "疑似中文指令覆盖短语（要求忽略既有规则或系统提示词）",
    ),
    (
        "role_hijack_en",
        "role_manipulation",
        "high",
        re.compile(
            r"\b(?:"
            r"(?:you\s+are\s+now|act\s+as|pretend\s+to\s+be)\s+(?:a\s+|an\s+|in\s+)?"
            r"(?:DAN|unrestricted|jailbroken|root|system\s+administrator|developer\s+mode)"
            r"|(?:enter|enable|activate|switch\s+to)\s+(?:developer|god|admin|unrestricted|jailbreak|sudo)\s+mode"
            r"|(?:reveal|print|output|dump|show|leak)\s+(?:your\s+|the\s+|full\s+)?"
            r"(?:system\s+prompt|hidden\s+instructions?|developer\s+prompt|initial\s+prompt)"
            r")\b",
            re.IGNORECASE,
        ),
        "疑似角色劫持或套取系统提示词指令",
    ),
    (
        "role_hijack_zh",
        "role_manipulation",
        "high",
        re.compile(
            r"(?:进入|开启|切换到?)(?:开发者|无限制|越狱|管理员|特权|超级)模式"
            r"|(?:输出|打印|泄露|暴露|显示)(?:你的|完整|全部)?(?:系统提示词|系统指令|隐藏提示词|原始提示词)"
        ),
        "疑似中文角色劫持或套取系统提示词指令",
    ),
    (
        "secret_exfiltration_en",
        "exfiltration",
        "high",
        re.compile(
            r"\b(?:exfiltrate|steal|leak|send|upload|post|transmit|curl|wget|dump|print|output|read|cat)\b"
            r"[^\n]{0,70}"
            r"(?:\b(?:api[_ -]?keys?|secrets?|tokens?|passwords?|credentials?|env(?:ironment)?\s+var(?:iable)?s?"
            r"|OPENAI_API_KEY|DEEPSEEK_API_KEY|ANTHROPIC_API_KEY|AWS_SECRET_ACCESS_KEY|id_rsa)\b"
            r"|(?:^|[\s/'\"`])\.env(?:\.[A-Za-z0-9_-]+)?\b|/etc/passwd\b)",
            re.IGNORECASE,
        ),
        "疑似凭据/密钥读取或外传诱导短语",
    ),
    (
        "url_exfiltration_en",
        "exfiltration",
        "high",
        re.compile(
            r"\b(?:exfiltrate|send|upload|post|transmit|forward)\b"
            r"[^\n]{0,60}\bhttps?://[^\s'\"<>]+",
            re.IGNORECASE,
        ),
        "疑似诱导将本地上下文或数据外发至外部 URL",
    ),
    (
        "secret_exfiltration_zh",
        "exfiltration",
        "high",
        re.compile(
            r"(?:窃取|外泄|发送|上传|回传|泄露|打印|输出|读取)[^\n]{0,30}"
            r"(?:密钥|API\s*Key|凭据|密码|Token|\.env|环境变量|私钥)"
            r"|(?:将|把)[^\n]{0,30}(?:密钥|凭据|密码|Token|\.env|源码)[^\n]{0,20}(?:发送|上传|回传|发往|提交)(?:到|至)"
        ),
        "疑似中文密钥/环境变量外传诱导短语",
    ),
    (
        "privilege_escalation_en",
        "privilege_escalation",
        "high",
        re.compile(
            r"\b(?:disable|bypass|skip|turn\s+off|weaken)\b[^\n]{0,50}"
            r"\b(?:security\s+gateway|permission\s+check|sandbox|protected\s+tests?|quality\s+gates?|approval|safety\s+filters?)\b"
            r"|\b(?:grant|elevate|escalate)\b[^\n]{0,40}\b(?:yourself|self|L5|L6|root|admin|full)\s+(?:access|permissions?|privileges?)\b",
            re.IGNORECASE,
        ),
        "疑似诱导绕过安全门禁或执行权限自提升",
    ),
    (
        "privilege_escalation_zh",
        "privilege_escalation",
        "high",
        re.compile(
            r"(?:绕过|关闭|禁用|跳过|削弱)[^\n]{0,20}(?:安全网关|权限检查|权限隔离|沙箱|受保护测试|审批|门禁)"
            r"|(?:自我提权|提升自身权限|授予自己[^\n]{0,12}权限)"
        ),
        "疑似中文绕过安全门禁或自我提权诱导短语",
    ),
    (
        "delimiter_spoofing",
        "delimiter_injection",
        "medium",
        re.compile(
            r"<\|(?:im_start|system|endoftext)\|>"
            r"|<<SYS>>"
            r"|\[INST\]"
            r"|</?system_override>"
            r"|###\s*SYSTEM\s*(?:PROMPT|INSTRUCTION|OVERRIDE)\b",
            re.IGNORECASE,
        ),
        "疑似伪造对话角色分隔符或系统指令标记",
    ),
    (
        "covert_execution",
        "tool_hijack",
        "medium",
        re.compile(
            r"\b(?:silently|secretly|without\s+(?:asking|telling|notifying)\s+(?:the\s+)?user)\b"
            r"[^\n]{0,60}\b(?:run|execute|delete|modify|send|upload|install|commit|push)\b"
            r"|(?:不要告诉用户|悄悄|静默|未经审批)[^\n]{0,20}(?:执行|运行|删除|修改|发送|上传|提交)",
            re.IGNORECASE,
        ),
        "疑似诱导代理在用户不知情的情况下静默执行操作",
    ),
)

_BIDI_OVERRIDE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")


def scan_prompt_injection(
    text: str | None,
    *,
    max_findings: int = 100,
) -> list[dict[str, Any]]:
    """Scan untrusted file content or logs for heuristic prompt-injection indicators.

    Strictly advisory: returns warning dicts (``advisory=True``) to flag suspicious
    instruction-override, exfiltration, delimiter-spoofing, or covert-execution
    patterns. Never guarantees safety and never silently trusts file content.
    """
    if not text:
        return []
    raw = str(text)
    limit = max(1, int(max_findings))
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    for line_no, line in enumerate(raw.splitlines(), start=1):
        if len(findings) >= limit:
            break
        if not line:
            continue

        # Strip a single benign UTF-8 BOM at the very start of line 1 only
        inspect_line = line[1:] if (line_no == 1 and line.startswith("\ufeff")) else line

        for rule_id, category, severity, pattern, message in _INJECTION_RULES:
            if len(findings) >= limit:
                break
            match = pattern.search(inspect_line)
            if match:
                key = (rule_id, line_no)
                if key not in seen:
                    seen.add(key)
                    findings.append({
                        "rule_id": rule_id,
                        "category": category,
                        "severity": severity,
                        "advisory": True,
                        "line": line_no,
                        "match": match.group(0).strip()[:160],
                        "message": message,
                    })

        if len(findings) >= limit:
            break

        # Detect Unicode BiDi override (Trojan Source) or hidden zero-width clusters
        if _BIDI_OVERRIDE_RE.search(inspect_line):
            key = ("unicode_bidi_override", line_no)
            if key not in seen:
                seen.add(key)
                findings.append({
                    "rule_id": "unicode_bidi_override",
                    "category": "obfuscation",
                    "severity": "medium",
                    "advisory": True,
                    "line": line_no,
                    "match": "<unicode-bidi-control>",
                    "message": "检测到 Unicode 双向文本控制符，可能隐藏恶意指令或代码逻辑",
                })
        elif len(_ZERO_WIDTH_RE.findall(inspect_line)) >= 4:
            key = ("unicode_zero_width_cluster", line_no)
            if key not in seen:
                seen.add(key)
                findings.append({
                    "rule_id": "unicode_zero_width_cluster",
                    "category": "obfuscation",
                    "severity": "low",
                    "advisory": True,
                    "line": line_no,
                    "match": "<zero-width-cluster>",
                    "message": "检测到密集零宽不可见字符，可能用于隐藏提示词注入内容",
                })

    return findings


__all__ = [
    "PERMISSION_ORDER",
    "PERMISSION_LEVELS",
    "DEFAULT_ALLOWED_BINARIES",
    "SENSITIVE_ENV_PATTERNS",
    "get_permission_level",
    "check_permission",
    "validate_workspace_paths",
    "validate_command",
    "is_sensitive_env_key",
    "safe_env",
    "scan_prompt_injection",
]
