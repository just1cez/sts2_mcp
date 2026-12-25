"""Preflight diagnostics (`sts2-mcp doctor`), bridge installer (`setup`), and MCP client config generator (`init-config`)."""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlparse

import httpx

from . import __protocol_version__, __version__
from .config import DEFAULT_BRIDGE_PORT, ServerConfig
from .process_manager import ProcessManager

DEFAULT_RELEASE_BASE_URL = "https://github.com/just1cez/sts2_mcp/releases/download"
BRIDGE_REQUIRED_FILES = ("Sts2McpBridge.dll", "Sts2McpBridge.json")
BRIDGE_OPTIONAL_FILES = ("Sts2McpBridge.pdb",)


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


def _check_steam_client() -> dict[str, Any]:
    """Read-only Windows check whether the Steam client is running and signed in."""
    if sys.platform != "win32":
        return {
            "id": "steam_client",
            "name": "Steam Client Session",
            "status": "pass",
            "message": "Non-Windows platform; skipping Windows Steam registry check.",
            "details": {"platform": sys.platform},
            "remediation": None,
        }
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
            active_user, _ = winreg.QueryValueEx(key, "ActiveUser")
            steam_pid, _ = winreg.QueryValueEx(key, "pid")
    except OSError:
        return {
            "id": "steam_client",
            "name": "Steam Client Session",
            "status": "warn",
            "message": "Could not detect an active Steam client session in registry.",
            "details": {"signed_in": False},
            "remediation": "Open and sign in to Steam before launching Slay the Spire 2.",
        }

    signed_in = isinstance(active_user, int) and active_user > 0
    pid_i = int(steam_pid) if isinstance(steam_pid, int) else 0
    if signed_in:
        return {
            "id": "steam_client",
            "name": "Steam Client Session",
            "status": "pass",
            "message": f"Steam client signed in (PID={pid_i}).",
            "details": {"signed_in": True, "pid": pid_i},
            "remediation": None,
        }
    return {
        "id": "steam_client",
        "name": "Steam Client Session",
        "status": "warn",
        "message": "Steam client is not signed in (ActiveUser=0); Slay the Spire 2 requires an active Steam session to initialize.",
        "details": {"signed_in": False, "pid": pid_i},
        "remediation": "Start Steam and sign in to your account before launching Slay the Spire 2.",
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
        _check_steam_client(),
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


def _validate_zip_members_safe(zf: zipfile.ZipFile) -> tuple[bool, str | None]:
    """Validate every member path in a zip archive against Zip-Slip traversal and symlinks."""
    for info in zf.infolist():
        raw = info.filename
        if not raw:
            continue
        if "\x00" in raw:
            return False, f"Unsafe zip entry contains NUL byte: {raw!r}"
        # Reject Unix symlinks
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            return False, f"Unsafe symlink entry in zip archive: {raw!r}"
        # Reject absolute POSIX or Windows paths / drive letters
        if raw.startswith("/") or raw.startswith("\\"):
            return False, f"Unsafe absolute path in zip archive (Zip-Slip protection): {raw!r}"
        win_path = PureWindowsPath(raw)
        if win_path.drive or win_path.is_absolute():
            return False, f"Unsafe drive/absolute path in zip archive (Zip-Slip protection): {raw!r}"
        normalized = raw.replace("\\", "/")
        posix_parts = PurePosixPath(normalized).parts
        if ".." in posix_parts:
            return False, f"Unsafe parent traversal in zip archive (Zip-Slip protection): {raw!r}"
        if any(":" in part for part in posix_parts):
            return False, f"Unsafe colon/drive component in zip archive (Zip-Slip protection): {raw!r}"
    return True, None


def _extract_bridge_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely inspect and extract Sts2McpBridge files from a zip archive into `dest_dir`."""
    if not zip_path.is_file():
        return {
            "ok": False,
            "error_code": "ZIP_NOT_FOUND",
            "message": f"Bridge zip archive not found: {zip_path}",
        }

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            safe, err_msg = _validate_zip_members_safe(zf)
            if not safe:
                return {
                    "ok": False,
                    "error_code": "ZIP_SLIP_DETECTED",
                    "message": err_msg or "Zip archive failed Zip-Slip safety checks.",
                }

            allowed_map = {name.lower(): name for name in (*BRIDGE_REQUIRED_FILES, *BRIDGE_OPTIONAL_FILES)}
            selected: dict[str, zipfile.ZipInfo] = {}
            for info in zf.infolist():
                if info.is_dir():
                    continue
                base = PurePosixPath(info.filename.replace("\\", "/")).name
                canonical = allowed_map.get(base.lower())
                if canonical and canonical not in selected:
                    selected[canonical] = info

            missing = [req for req in BRIDGE_REQUIRED_FILES if req not in selected]
            if missing:
                return {
                    "ok": False,
                    "error_code": "INVALID_BRIDGE_ARCHIVE",
                    "message": f"Zip archive {zip_path.name} is missing required bridge file(s): {', '.join(missing)}.",
                    "details": {"found_entries": [i.filename for i in zf.infolist()[:50]]},
                }

            resolved_dest = dest_dir.resolve()
            planned_files: list[str] = []
            manifest_version: str | None = None

            if not dry_run:
                dest_dir.mkdir(parents=True, exist_ok=True)

            for canonical, info in selected.items():
                target_file = (dest_dir / canonical).resolve()
                if not target_file.is_relative_to(resolved_dest):
                    return {
                        "ok": False,
                        "error_code": "ZIP_SLIP_DETECTED",
                        "message": f"Resolved target path escapes destination directory: {target_file}",
                    }
                planned_files.append(str(dest_dir / canonical))
                data = zf.read(info)
                if canonical == "Sts2McpBridge.json":
                    try:
                        parsed = json.loads(data.decode("utf-8-sig"))
                        if isinstance(parsed, dict) and parsed.get("version"):
                            manifest_version = str(parsed["version"]).strip()
                    except (UnicodeDecodeError, ValueError):
                        pass
                if not dry_run:
                    fd, tmp_name = tempfile.mkstemp(dir=str(dest_dir), prefix=".bridge_", suffix=".tmp")
                    try:
                        with os.fdopen(fd, "wb") as fh:
                            fh.write(data)
                        os.replace(tmp_name, dest_dir / canonical)
                    except OSError:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                        raise

            return {
                "ok": True,
                "dry_run": dry_run,
                "source_zip": str(zip_path),
                "dest_dir": str(dest_dir),
                "installed_files": sorted(planned_files),
                "manifest_version": manifest_version,
            }
    except zipfile.BadZipFile as exc:
        return {
            "ok": False,
            "error_code": "INVALID_BRIDGE_ARCHIVE",
            "message": f"File is not a valid zip archive ({zip_path}): {exc}",
        }
    except OSError as exc:
        return {
            "ok": False,
            "error_code": "INSTALL_IO_ERROR",
            "message": f"Failed extracting bridge archive {zip_path}: {exc}",
        }


def install_bridge(
    config: ServerConfig | None = None,
    *,
    from_zip: str | Path | None = None,
    from_url: str | None = None,
    release_tag: str | None = None,
    build: bool = False,
    enable_mod: bool = True,
    dry_run: bool = False,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Install or build Sts2McpBridge into `<STS2_GAME_DIR>/mods/Sts2McpBridge/` and optionally enable it in settings.save."""
    cfg = config or ServerConfig()
    dest_dir = cfg.mods_dir / "Sts2McpBridge"

    explicit_modes = sum(
        1
        for flag in (
            bool(from_zip),
            bool(from_url),
            bool(release_tag),
            bool(build),
        )
        if flag
    )
    if explicit_modes > 1:
        return {
            "ok": False,
            "error_code": "INVALID_ARGUMENT",
            "message": "Specify at most one of --from-zip, --from-url, --release-tag, or --build.",
        }

    # Resolve install mode
    mode: str
    resolved_url: str | None = None
    if from_zip:
        mode = "zip"
    elif from_url:
        mode = "url"
        resolved_url = from_url.strip()
    elif release_tag:
        mode = "release"
        raw_tag = release_tag.strip()
        tag = raw_tag if raw_tag.startswith("v") else f"v{raw_tag}"
        resolved_url = f"{DEFAULT_RELEASE_BASE_URL}/{tag}/Sts2McpBridge-{tag}.zip"
    elif build:
        mode = "build"
    elif cfg.bridge_project_path.is_file() and shutil.which("dotnet"):
        mode = "build"
    else:
        mode = "release"
        tag = f"v{__version__}"
        resolved_url = f"{DEFAULT_RELEASE_BASE_URL}/{tag}/Sts2McpBridge-{tag}.zip"

    install_result: dict[str, Any]
    if mode == "zip":
        assert from_zip is not None
        install_result = _extract_bridge_zip(Path(from_zip), dest_dir, dry_run=dry_run)
    elif mode in {"url", "release"}:
        assert resolved_url is not None
        parsed_u = urlparse(resolved_url)
        if parsed_u.scheme not in {"http", "https"} or not parsed_u.netloc:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid download URL: {resolved_url!r}",
            }
        if dry_run:
            install_result = {
                "ok": True,
                "dry_run": True,
                "download_url": resolved_url,
                "dest_dir": str(dest_dir),
                "installed_files": [str(dest_dir / f) for f in BRIDGE_REQUIRED_FILES],
            }
        else:
            tmp_zip_path: Path | None = None
            try:
                resp = httpx.get(resolved_url, follow_redirects=True, timeout=httpx.Timeout(timeout_s, connect=10.0))
                if resp.status_code == 404:
                    return {
                        "ok": False,
                        "error_code": "RELEASE_NOT_FOUND",
                        "message": (
                            f"Bridge release archive not found (HTTP 404): {resolved_url}. "
                            "Use --build from a repository checkout or --from-zip <path>."
                        ),
                        "details": {"url": resolved_url, "http_status": 404},
                    }
                if resp.status_code != 200:
                    return {
                        "ok": False,
                        "error_code": "DOWNLOAD_FAILED",
                        "message": f"Failed to download {resolved_url} (HTTP {resp.status_code}).",
                        "details": {"url": resolved_url, "http_status": resp.status_code},
                    }
                fd, tmp_name = tempfile.mkstemp(prefix="sts2_bridge_", suffix=".zip")
                tmp_zip_path = Path(tmp_name)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(resp.content)
                install_result = _extract_bridge_zip(tmp_zip_path, dest_dir, dry_run=False)
                install_result["download_url"] = resolved_url
            except httpx.HTTPError as exc:
                return {
                    "ok": False,
                    "error_code": "DOWNLOAD_FAILED",
                    "message": (
                        f"Network error downloading {resolved_url}: {exc}. "
                        "If offline, pass --from-zip <path> or --build."
                    ),
                    "details": {"url": resolved_url},
                }
            finally:
                if tmp_zip_path is not None and tmp_zip_path.exists():
                    try:
                        tmp_zip_path.unlink()
                    except OSError:
                        pass
    else:
        # mode == "build"
        csproj = cfg.bridge_project_path
        if not csproj.is_file():
            return {
                "ok": False,
                "error_code": "PROJECT_NOT_FOUND",
                "message": f"Bridge project not found at {csproj}. Pass --from-zip or --release-tag outside a repo checkout.",
            }
        cmd = [
            "dotnet",
            "build",
            str(csproj),
            "-c",
            "Release",
            "-p:DeployToGame=true",
            f"-p:Sts2GameDir={cfg.game_dir}",
        ]
        if dry_run:
            install_result = {
                "ok": True,
                "dry_run": True,
                "command": cmd,
                "project": str(csproj),
                "dest_dir": str(dest_dir),
                "installed_files": [str(dest_dir / f) for f in BRIDGE_REQUIRED_FILES],
            }
        else:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(csproj.parent),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            except FileNotFoundError:
                return {
                    "ok": False,
                    "error_code": "DOTNET_NOT_FOUND",
                    "message": "'dotnet' CLI not found on PATH. Install .NET 9 SDK or pass --from-zip / --release-tag.",
                }
            except subprocess.TimeoutExpired:
                return {
                    "ok": False,
                    "error_code": "BUILD_TIMEOUT",
                    "message": "dotnet build timed out after 120s.",
                }

            if proc.returncode != 0:
                return {
                    "ok": False,
                    "error_code": "BUILD_FAILED",
                    "message": f"dotnet build failed with exit code {proc.returncode}.",
                    "details": {
                        "command": cmd,
                        "exit_code": proc.returncode,
                        "stdout_tail": "\n".join(proc.stdout.splitlines()[-30:]),
                        "stderr_tail": "\n".join(proc.stderr.splitlines()[-30:]),
                    },
                }

            deployed = sorted(str(p) for p in dest_dir.iterdir() if p.is_file()) if dest_dir.is_dir() else []
            install_result = {
                "ok": True,
                "dry_run": False,
                "command": cmd,
                "project": str(csproj),
                "dest_dir": str(dest_dir),
                "installed_files": deployed,
            }

    if not install_result.get("ok"):
        return {
            "ok": False,
            "mode": mode,
            "dry_run": dry_run,
            "game_dir": str(cfg.game_dir),
            "dest_dir": str(dest_dir),
            "error_code": install_result.get("error_code", "SETUP_FAILED"),
            "message": install_result.get("message", "Bridge installation failed."),
            "details": install_result.get("details"),
        }

    # Optional settings.save update (with automatic backup)
    enable_result: dict[str, Any] | None = None
    warnings: list[str] = []
    if enable_mod:
        settings_file = cfg.resolve_settings_path()
        if dry_run:
            enable_result = {
                "ok": True,
                "dry_run": True,
                "settings_path": str(settings_file),
                "settings_exists": settings_file.is_file(),
                "planned_action": "ensure_mod_enabled(mod_id='Sts2McpBridge', enabled=True, backup=True)",
            }
        elif settings_file.is_file():
            mgr = ProcessManager(cfg)
            enable_result = mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", enabled=True, backup=True)
            if not enable_result.get("ok"):
                warnings.append(f"Could not update settings.save: {enable_result.get('message')}")
        else:
            enable_result = {
                "ok": False,
                "skipped": True,
                "settings_path": str(settings_file),
                "message": f"settings.save not found at {settings_file} (launch Slay the Spire 2 once, then re-run).",
            }
            warnings.append(enable_result["message"])

    return {
        "ok": True,
        "mode": mode,
        "dry_run": dry_run,
        "server_version": __version__,
        "protocol_version": __protocol_version__,
        "game_dir": str(cfg.game_dir),
        "dest_dir": str(dest_dir),
        "install": install_result,
        "enable_mod": enable_result,
        "warnings": warnings,
    }


run_setup = install_bridge


def format_setup_report(report: dict[str, Any]) -> str:
    """Format `sts2-mcp setup` result for terminal display."""
    prefix = "[DRY-RUN] " if report.get("dry_run") else ""
    if not report.get("ok"):
        return f"{prefix}sts2-mcp setup FAILED ({report.get('error_code', 'ERROR')}): {report.get('message')}"

    lines = [
        f"{prefix}sts2-mcp setup OK (mode={report.get('mode')}, server v{report.get('server_version')})",
        f"  Game Dir : {report.get('game_dir')}",
        f"  Dest Dir : {report.get('dest_dir')}",
    ]
    inst = report.get("install") or {}
    if inst.get("download_url"):
        lines.append(f"  Source   : {inst['download_url']}")
    elif inst.get("source_zip"):
        lines.append(f"  Source   : {inst['source_zip']}")
    elif inst.get("project"):
        lines.append(f"  Project  : {inst['project']}")

    files = inst.get("installed_files") or []
    if files:
        lines.append(f"  Files    : {', '.join(Path(f).name for f in files)}")

    en = report.get("enable_mod")
    if isinstance(en, dict):
        if en.get("dry_run"):
            lines.append(f"  Settings : would enable Sts2McpBridge in {en.get('settings_path')}")
        elif en.get("ok"):
            changed = "updated" if en.get("changed") else "already enabled"
            lines.append(f"  Settings : Sts2McpBridge {changed} in {en.get('settings_path')}")
            if en.get("backup_path"):
                lines.append(f"  Backup   : {en['backup_path']}")

    for warn in report.get("warnings") or []:
        lines.append(f"  Warning  : {warn}")
    return "\n".join(lines)
