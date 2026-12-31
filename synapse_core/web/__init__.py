"""Synapse loopback web server, HTTP route handlers, and workspace lock."""

from synapse_core.web.lock import workspace_lock
from synapse_core.web.routes import ASSETS
from synapse_core.web.server import BASE, DATA, PORT, ROOT, Handler, LocalServer, serve

__all__ = [
    "ASSETS",
    "BASE",
    "DATA",
    "Handler",
    "LocalServer",
    "PORT",
    "ROOT",
    "serve",
    "workspace_lock",
]
