"""CLI entry point for sts2-mcp (server runner + `doctor` + `init-config`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Literal, cast

from .config import ServerConfig
from .doctor import format_doctor_report, generate_client_config, run_doctor
from .server import configure_stderr_logging, create_server

SUPPORTED_CLIENTS = ("claude-desktop", "claude-code", "cursor", "vscode", "antigravity")
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _env_server_port(default: int = 8000) -> int:
    raw = os.environ.get("STS2_MCP_SERVER_PORT", "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
        return port if 1 <= port <= 65535 else default
    except ValueError:
        return default


def _normalize_log_level(raw: str) -> str:
    cleaned = raw.strip().upper()
    if cleaned == "WARN":
        return "WARNING"
    return cleaned


def _env_log_level(default: str = "WARNING") -> str:
    norm = _normalize_log_level(os.environ.get("STS2_MCP_LOG_LEVEL", ""))
    return norm if norm in _VALID_LOG_LEVELS else default


def _build_server_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sts2-mcp",
        description=(
            "Slay the Spire 2 MCP Server (communicates with Sts2McpBridge over localhost HTTP). "
            "Subcommands: `sts2-mcp doctor`, `sts2-mcp init-config`."
        ),
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="MCP transport mode (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("STS2_MCP_SERVER_HOST", "").strip() or "127.0.0.1",
        help="Bind host for streamable-http / sse transport (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_env_server_port(8000),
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
        type=_normalize_log_level,
        choices=list(_VALID_LOG_LEVELS),
        default=_env_log_level("WARNING"),
        help="Stderr log verbosity (default: WARNING).",
    )
    return parser


def _build_doctor_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sts2-mcp doctor",
        description="Run read-only preflight checks for Python, .NET, STS2 game dir, bridge mod, inspector, settings, and HTTP bridge.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    parser.add_argument("--bridge-url", default=None, help="Override STS2 bridge base URL.")
    parser.add_argument("--game-dir", default=None, help="Override Slay the Spire 2 install directory.")
    return parser


def _build_init_config_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sts2-mcp init-config",
        description="Generate a sanitized, ready-to-paste MCP client configuration JSON snippet.",
    )
    parser.add_argument(
        "--client",
        choices=SUPPORTED_CLIENTS,
        default="claude-desktop",
        help="Target MCP client format (default: claude-desktop).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport type to configure (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP host when --transport streamable-http.")
    parser.add_argument("--port", type=int, default=8000, help="HTTP port when --transport streamable-http.")
    parser.add_argument("--bridge-url", default=None, help="Override STS2 bridge base URL.")
    parser.add_argument("--game-dir", default=None, help="Override Slay the Spire 2 install directory.")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "doctor":
        ns = _build_doctor_parser().parse_args(raw[1:])
        ns.command = "doctor"
        return ns
    if raw and raw[0] == "init-config":
        ns = _build_init_config_parser().parse_args(raw[1:])
        ns.command = "init-config"
        ns.game_dir_explicit = ns.game_dir is not None
        ns.bridge_url_explicit = ns.bridge_url is not None
        return ns
    ns = _build_server_parser().parse_args(raw)
    ns.command = "serve"
    return ns


def _config_from_args(args: argparse.Namespace) -> ServerConfig:
    kwargs: dict[str, Any] = {}
    if getattr(args, "bridge_url", None):
        kwargs["bridge_url"] = args.bridge_url
    if getattr(args, "game_dir", None):
        kwargs["game_dir"] = Path(args.game_dir)
    return ServerConfig(**kwargs)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)

    if args.command == "doctor":
        config = _config_from_args(args)
        report = run_doctor(config)
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(format_doctor_report(report) + "\n")
        sys.exit(0 if report["ok"] else 1)

    if args.command == "init-config":
        config = _config_from_args(args)
        payload = generate_client_config(
            client=args.client,
            transport=args.transport,
            config=config,
            host=args.host,
            port=args.port,
            include_game_dir=bool(getattr(args, "game_dir_explicit", False)),
            include_bridge_url=bool(getattr(args, "bridge_url_explicit", False)),
        )
        sys.stdout.write(json.dumps(payload["config"], ensure_ascii=False, indent=2) + "\n")
        return

    log_level = cast(Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], args.log_level)
    configure_stderr_logging(log_level)
    config = _config_from_args(args)
    server = create_server(config, log_level=log_level)

    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
