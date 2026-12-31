"""Synapse desktop launcher, loopback API and CLI entry point.

Preserved at the repository root so existing commands (``python synapse.py ...``
and ``start-synapse.cmd``) continue working without extra setup or ``pip install``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import synapse_core.cli.client as _cli
import synapse_core.providers.http as _http
import synapse_core.web.lock as _lock
import synapse_core.web.routes as _routes
import synapse_core.web.server as _server

ROOT = Path(__file__).resolve().parent
PORT = int(os.getenv("SYNAPSE_PORT", "8787"))
BASE = f"http://127.0.0.1:{PORT}"
DATA = Path(os.getenv("SYNAPSE_DATA", ROOT / ".synapse"))
ASSETS = _routes.ASSETS
LocalServer = _server.LocalServer


class Handler(_server.Handler):
    root_dir = ROOT


@contextmanager
def workspace_lock():
    """Only the owning service may recover interrupted tasks in this database."""
    with _lock.workspace_lock(DATA):
        yield


def serve(open_page: bool) -> None:
    _server.serve(open_page, port=PORT, data_dir=DATA)


def main(argv: list[str]) -> int:
    if argv == ["stop"]:
        try:
            print(json.dumps(_http.request_json(BASE + "/api/stop", {})))
        except (OSError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if argv[:1] == ["serve"]:
        parser = argparse.ArgumentParser(description="启动 Synapse 本地控制台")
        parser.add_argument("--open", action="store_true", help="打开浏览器")
        serve(parser.parse_args(argv[1:]).open)
        return 0
    return _cli.main(argv, BASE)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
