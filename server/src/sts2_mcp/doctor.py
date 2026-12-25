"""Preflight environment diagnostics (`sts2-mcp doctor`) and MCP client config generator (`init-config`)."""

from __future__ import annotations

import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from . import __protocol_version__, __version__
from .config import DEFAULT_BRIDGE_PORT, ServerConfig


def _pkg_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


def _check_python_env() -> dict[str, Any]:
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    deps = {
        "mcp": _pkg_version("mcp"),
        "httpx": _pkg_version("httpx"),
        "pydantic": _pkg_version("pydantic"),
    }
    missing = [k for k, v in deps.items() if v == "not installed"]
    if missing:
        return {
            "id": "python_env",
            "name": "Python & MCP SDK",
            "status": "fail",
            "message": f"Python {py_ver}; missing packages: {', '.join(missing)}",
            "details": {"python": py_ver, "packages": deps},
            "remediation": "pip install -e ./server",
        }
    return {
        "id": "python_env",
        "name": "Python & MCP SDK",
        "status": "pass",
        "message": f"Python {py_ver}, mcp {deps['mcp']}, httpx {deps['httpx']}, pydantic {deps['pydantic']}",
        "details": {"python": py_ver, "packages": deps, "server_version": __version__, "protocol_version": __protocol_version__},
        "remediation": None,
    }


def _check_dotnet_sdk() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["dotnet", "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        version = proc.stdout.strip()
        if proc.returncode == 0 and version:
            major = int(version.split(".", 1)[0]) if version.split(".", 1)[0].isdigit() else 0
            status = "pass" if major >= 9 else "warn"
            msg = f".NET SDK {version}" if major >= 9 else f".NET SDK {version} detected (.NET 9+ recommended)"
            return {
                "id": "dotnet_sdk",
                "name": ".NET 9 SDK",
                "status": status,
                "message": msg,
                "details": {"version": version},
                "remediation": None if major >= 9 else "Install .NET 9 SDK to build Sts2McpBridge and Sts2Inspector.",
            }
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        pass
    return {
        "id": "dotnet_sdk",
        "name": ".NET 9 SDK",
        "status": "warn",
        "message": "dotnet CLI not found on PATH (needed only to build bridge/inspector/mods).",
        "details": {"version": None},
        "remediation": "Install the .NET 9 SDK and ensure `dotnet` is on PATH.",
    }


def _check_game_dir(config: ServerConfig) -> dict[str, Any]:
    exe_ok = config.game_exe.is_file()
    dll_ok = config.sts2_dll_path.is_file()
    pck_ok = config.base_pck_path.is_file()
    details = {
        "game_dir": str(config.game_dir),
        "game_exe_exists": exe_ok,
        "sts2_dll_exists": dll_ok,
        "base_pck_exists": pck_ok,
    }
    if exe_ok and dll_ok and pck_ok:
        return {
            "id": "game_dir",
            "name": "Slay the Spire 2 Installation",
            "status": "pass",
            "message": f"Found SlayTheSpire2.exe, sts2.dll, and {config.base_pck_path.name} in {config.game_dir}",
            "details": details,
            "remediation": None,
        }
    missing = [name for name, ok in (("SlayTheSpire2.exe", exe_ok), ("sts2.dll", dll_ok), ("SlayTheSpire2.pck", pck_ok)) if not ok]
    return {
        "id": "game_dir",
        "name": "Slay the Spire 2 Installation",
        "status": "fail",
        "message": f"Missing {', '.join(missing)} under {config.game_dir}",
        "details": details,
        "remediation": "Set STS2_GAME_DIR=<STS2_GAME_DIR> pointing to your Slay the Spire 2 install folder.",
    }


def _check_bridge_mod(config: ServerConfig) -> dict[str, Any]:
    mod_dir = config.mods_dir / "Sts2McpBridge"
    dll = mod_dir / "Sts2McpBridge.dll"
    manifest = mod_dir / "Sts2McpBridge.json"
    if not dll.is_file() or not manifest.is_file():
        return {
            "id": "bridge_mod",
            "name": "Sts2McpBridge Mod Deployment",
            "status": "fail",
            "message": f"Bridge mod not deployed under {mod_dir}",
            "details": {"mod_dir": str(mod_dir), "dll_exists": dll.is_file(), "manifest_exists": manifest.is_file()},
            "remediation": "dotnet build ./bridge/Sts2McpBridge.csproj -c Release -p:DeployToGame=true",
        }
    try:
        parsed = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {
            "id": "bridge_mod",
            "name": "Sts2McpBridge Mod Deployment",
            "status": "fail",
            "message": f"Corrupt or unreadable Sts2McpBridge.json in {mod_dir}: {exc}",
            "details": {"mod_dir": str(mod_dir), "manifest": str(manifest)},
            "remediation": "dotnet build ./bridge/Sts2McpBridge.csproj -c Release -p:DeployToGame=true",
        }

    if not isinstance(parsed, dict):
        return {
            "id": "bridge_mod",
            "name": "Sts2McpBridge Mod Deployment",
            "status": "fail",
            "message": f"Invalid Sts2McpBridge.json in {mod_dir} (expected JSON object).",
            "details": {"mod_dir": str(mod_dir), "manifest": str(manifest)},
            "remediation": "dotnet build ./bridge/Sts2McpBridge.csproj -c Release -p:DeployToGame=true",
        }

    raw_version = parsed.get("version")
    manifest_version = str(raw_version).strip() if isinstance(raw_version, str) and raw_version.strip() else None
    if manifest_version is None:
        return {
            "id": "bridge_mod",
            "name": "Sts2McpBridge Mod Deployment",
            "status": "warn",
            "message": f"Deployed Sts2McpBridge in {mod_dir}, but Sts2McpBridge.json is missing 'version'.",
            "details": {"mod_dir": str(mod_dir), "manifest_version": None, "server_version": __version__},
            "remediation": "dotnet build ./bridge/Sts2McpBridge.csproj -c Release -p:DeployToGame=true",
        }

    version_match = manifest_version.lstrip("v") == __version__
    return {
        "id": "bridge_mod",
        "name": "Sts2McpBridge Mod Deployment",
        "status": "pass" if version_match else "warn",
        "message": (
            f"Deployed Sts2McpBridge ({manifest_version}) in {mod_dir}"
            if version_match
            else f"Deployed Sts2McpBridge ({manifest_version}) differs from server ({__version__}); rebuild recommended."
        ),
        "details": {"mod_dir": str(mod_dir), "manifest_version": manifest_version, "server_version": __version__},
        "remediation": None if version_match else "dotnet build ./bridge/Sts2McpBridge.csproj -c Release -p:DeployToGame=true",
    }


def _check_inspector(config: ServerConfig) -> dict[str, Any]:
    exe = config.inspector_exe_path
    if exe.is_file():
        return {
            "id": "inspector_exe",
            "name": "Offline Sts2Inspector CLI",
            "status": "pass",
            "message": f"Found {exe}",
            "details": {"path": str(exe)},
            "remediation": None,
        }
    return {
        "id": "inspector_exe",
        "name": "Offline Sts2Inspector CLI",
        "status": "warn",
        "message": f"Sts2Inspector.exe not built yet (expected at {exe}).",
        "details": {"path": str(exe)},
        "remediation": "dotnet build ./tools/Sts2Inspector/Sts2Inspector.csproj -c Release",
    }


def _check_settings_save(config: ServerConfig) -> dict[str, Any]:
    settings_path = config.resolve_settings_path()
    if not settings_path.is_file():
        return {
            "id": "settings_save",
            "name": "STS2 settings.save",
            "status": "warn",
            "message": f"settings.save not found at {settings_path} (launch game once or set STS2_SETTINGS_PATH).",
            "details": {"path": str(settings_path)},
            "remediation": "Launch Slay the Spire 2 once or set STS2_SETTINGS_PATH.",
        }
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {
            "id": "settings_save",
            "name": "STS2 settings.save",
            "status": "fail",
            "message": f"Could not parse {settings_path}: {exc}",
            "details": {"path": str(settings_path)},
            "remediation": "Restore settings.save from backup or let Slay the Spire 2 recreate it.",
        }

    mod_settings = data.get("mod_settings") if isinstance(data, dict) else None
    mods_enabled = bool(isinstance(mod_settings, dict) and mod_settings.get("mods_enabled") is True)
    mod_list = mod_settings.get("mod_list") if isinstance(mod_settings, dict) else []
    bridge_entry = next(
        (m for m in (mod_list or []) if isinstance(m, dict) and str(m.get("id", "")).lower() == "sts2mcpbridge"),
        None,
    )
    bridge_disabled = isinstance(bridge_entry, dict) and bridge_entry.get("is_enabled") is False

    if not mods_enabled or bridge_disabled:
        reason = "mods_enabled is false" if not mods_enabled else "Sts2McpBridge is disabled in mod_list"
        return {
            "id": "settings_save",
            "name": "STS2 settings.save",
            "status": "warn",
            "message": f"Found {settings_path}, but {reason}.",
            "details": {"path": str(settings_path), "mods_enabled": mods_enabled, "bridge_entry": bridge_entry},
            "remediation": "Call MCP tool sts2_process(operation='ensure_mod_enabled', mod_id='Sts2McpBridge').",
        }

    return {
        "id": "settings_save",
        "name": "STS2 settings.save",
        "status": "pass",
        "message": f"Mods enabled in {settings_path} (Sts2McpBridge ready).",
        "details": {"path": str(settings_path), "mods_enabled": mods_enabled, "bridge_entry": bridge_entry},
        "remediation": None,
    }


def _check_bridge_http(config: ServerConfig) -> dict[str, Any]:
    url = f"{config.bridge_url}/health"
    try:
        resp = httpx.get(url, timeout=httpx.Timeout(3.0, connect=2.5))
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return {
            "id": "bridge_http",
            "name": "Bridge HTTP Endpoint",
            "status": "warn",
            "message": f"Bridge at {config.bridge_url} is not running (expected if Slay the Spire 2 is currently closed).",
            "details": {"url": url, "running": False},
            "remediation": "Start Slay the Spire 2 or call sts2_process(operation='launch').",
        }
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return {
            "id": "bridge_http",
            "name": "Bridge HTTP Endpoint",
            "status": "warn",
            "message": f"Error probing {url}: {exc}",
            "details": {"url": url, "running": False},
            "remediation": "Verify STS2_MCP_PORT / STS2_MCP_BRIDGE_URL.",
        }

    try:
        payload = resp.json()
    except ValueError:
        return {
            "id": "bridge_http",
            "name": "Bridge HTTP Endpoint",
            "status": "fail",
            "message": f"Port {config.bridge_port} responded with non-JSON HTTP {resp.status_code} (likely occupied by another process).",
            "details": {"url": url, "http_status": resp.status_code},
            "remediation": "Set STS2_MCP_PORT to an unused localhost port.",
        }

    if isinstance(payload, dict) and payload.get("ok") and isinstance(payload.get("data"), dict) and "bridge_version" in payload["data"]:
        d = payload["data"]
        return {
            "id": "bridge_http",
            "name": "Bridge HTTP Endpoint",
            "status": "pass",
            "message": (
                f"Bridge v{d.get('bridge_version')} (protocol {d.get('protocol_version')}) healthy at "
                f"{config.bridge_url} (screen={d.get('screen')}, ready={d.get('ready')})"
            ),
            "details": {"url": url, "running": True, "health": d},
            "remediation": None,
        }

    return {
        "id": "bridge_http",
        "name": "Bridge HTTP Endpoint",
        "status": "fail",
        "message": f"Service at {url} did not return a valid Sts2McpBridge health envelope.",
        "details": {"url": url, "http_status": resp.status_code},
        "remediation": "Check for port conflict on STS2_MCP_PORT.",
    }


def run_doctor(config: ServerConfig | None = None) -> dict[str, Any]:
    """Run all read-only environment preflight checks."""
    cfg = config or ServerConfig()
    checks = [
        _check_python_env(),
        _check_dotnet_sdk(),
        _check_game_dir(cfg),
        _check_bridge_mod(cfg),
        _check_inspector(cfg),
        _check_settings_save(cfg),
        _check_bridge_http(cfg),
    ]
    counts = {
        "pass": sum(1 for c in checks if c["status"] == "pass"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "fail": sum(1 for c in checks if c["status"] == "fail"),
    }
    return {
        "ok": counts["fail"] == 0,
        "server_version": __version__,
        "protocol_version": __protocol_version__,
        "summary": counts,
        "checks": checks,
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format doctor report for clean terminal display."""
    lines = [
        f"sts2-mcp doctor (server v{report['server_version']} / protocol v{report['protocol_version']})",
        "-" * 68,
    ]
    for chk in report["checks"]:
        badge = chk["status"].upper().ljust(4)
        lines.append(f"[{badge}] {chk['name']}: {chk['message']}")
        if chk.get("remediation"):
            lines.append(f"       Fix: {chk['remediation']}")
    s = report["summary"]
    lines.append("-" * 68)
    lines.append(f"Summary: {s['pass']} passed, {s['warn']} warnings, {s['fail']} failed")
    return "\n".join(lines)


def _resolve_cli_command() -> tuple[str, list[str]]:
    exe_candidate = Path(sys.executable).with_name("sts2-mcp.exe" if sys.platform == "win32" else "sts2-mcp")
    if exe_candidate.is_file():
        return str(exe_candidate), []
    return sys.executable, ["-m", "sts2_mcp"]


def generate_client_config(
    *,
    client: str,
    transport: str = "stdio",
    config: ServerConfig | None = None,
    host: str = "127.0.0.1",
    port: int = 8000,
    include_game_dir: bool = False,
    include_bridge_url: bool = False,
) -> dict[str, Any]:
    """Generate a ready-to-paste, sanitized MCP client config snippet."""
    cfg = config or ServerConfig()
    norm_client = client.strip().lower()
    norm_transport = transport.strip().lower()
    command, base_args = _resolve_cli_command()

    parsed_bridge = urlparse(cfg.bridge_url)
    bridge_scheme = (parsed_bridge.scheme or "http").lower()
    bridge_host = (parsed_bridge.hostname or "").lower()
    bridge_path = (parsed_bridge.path or "").rstrip("/")
    is_standard_loopback = (
        bridge_scheme == "http"
        and bridge_host == "127.0.0.1"
        and not bridge_path
    )

    env: dict[str, str] = {}
    if not is_standard_loopback and cfg.bridge_url:
        env["STS2_MCP_BRIDGE_URL"] = cfg.bridge_url
    elif cfg.bridge_port and cfg.bridge_port != DEFAULT_BRIDGE_PORT:
        env["STS2_MCP_PORT"] = str(cfg.bridge_port)
    elif include_bridge_url and cfg.bridge_url:
        env["STS2_MCP_BRIDGE_URL"] = cfg.bridge_url

    if include_game_dir and cfg.game_dir is not None:
        env["STS2_GAME_DIR"] = str(cfg.game_dir)

    if norm_transport == "streamable-http":
        http_url = f"http://{host}:{port}/mcp"
        if norm_client == "vscode":
            snippet: dict[str, Any] = {
                "servers": {
                    "sts2-mcp": {
                        "type": "http",
                        "url": http_url,
                    }
                }
            }
        else:
            snippet = {
                "mcpServers": {
                    "sts2-mcp": {
                        "url": http_url,
                    }
                }
            }
        cmd_parts = [command, *base_args, "--transport", "streamable-http", "--host", str(host), "--port", str(port)]
        if "STS2_MCP_BRIDGE_URL" in env or "STS2_MCP_PORT" in env:
            cmd_parts.extend(["--bridge-url", cfg.bridge_url])
        if include_game_dir and cfg.game_dir is not None:
            cmd_parts.extend(["--game-dir", str(cfg.game_dir)])
        return {
            "client": norm_client,
            "transport": norm_transport,
            "start_server_command": " ".join(cmd_parts),
            "config": snippet,
        }

    entry: dict[str, Any] = {
        "command": command,
        "args": base_args,
    }
    if env:
        entry["env"] = env

    if norm_client == "vscode":
        snippet = {
            "servers": {
                "sts2-mcp": {
                    "type": "stdio",
                    **entry,
                }
            }
        }
    else:
        snippet = {
            "mcpServers": {
                "sts2-mcp": entry,
            }
        }

    return {
        "client": norm_client,
        "transport": "stdio",
        "config": snippet,
    }
