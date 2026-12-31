"""Shared pure-stdlib utilities for Synapse core and experiments."""

from synapse_core.common.json_utils import atomic_write_json, parse_json_list, parse_json_obj
from synapse_core.common.net import is_loopback_url
from synapse_core.common.paths import (
    FILE_HEADER_RE,
    HEADER_SUFFIX_RE,
    LINE_RANGE_RE,
    clean_path_list,
    extract_context_files,
    get_data_dir,
    get_repo_root,
    normalize_rel_path,
    sha256_file,
    sha256_text,
)
from synapse_core.common.sqlite_utils import (
    cursor_dicts,
    cursor_one_dict,
    fetch_dicts,
    table_columns,
    table_exists,
)
from synapse_core.common.text import append_reason, strip_matching_quotes, truncate_text
from synapse_core.common.time_utils import parse_iso_ts, today_utc, utc_now

__all__ = [
    "FILE_HEADER_RE",
    "HEADER_SUFFIX_RE",
    "LINE_RANGE_RE",
    "append_reason",
    "atomic_write_json",
    "clean_path_list",
    "cursor_dicts",
    "cursor_one_dict",
    "extract_context_files",
    "fetch_dicts",
    "get_data_dir",
    "get_repo_root",
    "is_loopback_url",
    "normalize_rel_path",
    "parse_iso_ts",
    "parse_json_list",
    "parse_json_obj",
    "sha256_file",
    "sha256_text",
    "strip_matching_quotes",
    "table_columns",
    "table_exists",
    "today_utc",
    "truncate_text",
    "utc_now",
]
