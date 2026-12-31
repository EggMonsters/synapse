"""Synapse stdlib CLI client."""

from synapse_core.cli.client import (
    ClientError,
    api_download,
    api_request,
    build_parser,
    main,
    redact_argv,
    redact_secrets,
)

__all__ = [
    "ClientError",
    "api_download",
    "api_request",
    "build_parser",
    "main",
    "redact_argv",
    "redact_secrets",
]
