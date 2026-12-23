"""CLI entry point for the sts2-mcp MCP server."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Literal, cast

from .config import ServerConfig
from .server import configure_stderr_logging, create_server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sts2-mcp",
        description="Slay the Spire 2 MCP Server (communicates with Sts2McpBridge over localhost HTTP).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="MCP transport mode (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("STS2_MCP_SERVER_HOST", "127.0.0.1"),
        help="Bind host for streamable-http / sse transport (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("STS2_MCP_SERVER_PORT", "8000")),
        help="Bind port for streamable-http / sse transport (default: 8000).",
    )
    parser.add_argument(
        "--bridge-url",
        default=None,
        help="Override STS2 bridge base URL (default: $STS2_MCP_BRIDGE_URL or http://127.0.0.1:15526).",
    )
    parser.add_argument(
        "--game-dir",
        default=None,
        help="Override Slay the Spire 2 install directory.",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=os.environ.get("STS2_MCP_LOG_LEVEL", "WARNING").upper(),
        help="Stderr log verbosity (default: WARNING).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    log_level = cast(Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], args.log_level)
    configure_stderr_logging(log_level)

    kwargs: dict[str, Any] = {}
    if args.bridge_url:
        kwargs["bridge_url"] = args.bridge_url
    if args.game_dir:
        kwargs["game_dir"] = Path(args.game_dir)

    config = ServerConfig(**kwargs)
    server = create_server(config, log_level=log_level)

    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
