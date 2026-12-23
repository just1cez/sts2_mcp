"""Configuration and environment discovery for sts2-mcp."""

from __future__ import annotations

import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BRIDGE_PORT = 15526
DEFAULT_STEAM_APP_ID = "2868840"
FALLBACK_GAME_DIR = Path(r"C:\Program Files (x86)\Steam\steamapps\common\Slay the Spire 2")
_VDF_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')


def _candidate_steam_roots() -> list[Path]:
    """Return likely Steam installation roots on the current machine."""
    roots: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg

            for hive, subkey, value_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        raw, _ = winreg.QueryValueEx(key, value_name)
                        if isinstance(raw, str) and raw.strip():
                            roots.append(Path(raw.strip()))
                except OSError:
                    continue
        except Exception:
            pass
        roots.extend(
            [
                Path(r"C:\Program Files (x86)\Steam"),
                Path(r"C:\Program Files\Steam"),
            ]
        )
    elif sys.platform == "darwin":
        roots.append(Path.home() / "Library" / "Application Support" / "Steam")
    else:
        roots.extend(
            [
                Path.home() / ".local" / "share" / "Steam",
                Path.home() / ".steam" / "steam",
            ]
        )
    return roots


def _parse_steam_library_folders(steam_root: Path) -> list[Path]:
    vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    if not vdf.is_file():
        return []
    try:
        text = vdf.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    libs: list[Path] = []
    for match in _VDF_PATH_RE.finditer(text):
        raw = match.group(1).replace("\\\\", "\\")
        if raw:
            libs.append(Path(raw))
    return libs


def discover_sts2_game_dir() -> Path:
    """Auto-discover the Slay the Spire 2 installation directory across Steam libraries."""
    env_dir = os.environ.get("STS2_GAME_DIR", "").strip()
    if env_dir:
        return Path(env_dir)

    candidates: list[Path] = []
    for steam_root in _candidate_steam_roots():
        candidates.append(steam_root / "steamapps" / "common" / "Slay the Spire 2")
        for lib_root in _parse_steam_library_folders(steam_root):
            candidates.append(lib_root / "steamapps" / "common" / "Slay the Spire 2")

    if sys.platform == "win32":
        for drive in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive_root = Path(f"{drive}:\\")
            if not drive_root.exists():
                continue
            candidates.append(drive_root / "SteamLibrary" / "steamapps" / "common" / "Slay the Spire 2")
            candidates.append(drive_root / "Steam" / "steamapps" / "common" / "Slay the Spire 2")

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        if (candidate / "SlayTheSpire2.exe").is_file() or (candidate / "data_sts2_windows_x86_64" / "sts2.dll").is_file():
            return candidate

    return FALLBACK_GAME_DIR


DEFAULT_GAME_DIR = discover_sts2_game_dir()


def _default_appdata_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "SlayTheSpire2"
    return Path.home() / "AppData" / "Roaming" / "SlayTheSpire2"


def _default_workspace_root() -> Path:
    # server/src/sts2_mcp/config.py -> repo root is 3 levels above src
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "docs" / "protocol.md").exists() or (parent / "bridge").exists():
            return parent
    return Path.cwd()


def _default_bridge_url() -> str:
    explicit = os.environ.get("STS2_MCP_BRIDGE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    port_str = os.environ.get("STS2_MCP_PORT", str(DEFAULT_BRIDGE_PORT)).strip()
    try:
        port = int(port_str)
    except ValueError:
        port = DEFAULT_BRIDGE_PORT
    return f"http://127.0.0.1:{port}"


def _default_screenshot_dir(workspace_root: Path) -> Path:
    explicit = os.environ.get("STS2_MCP_SCREENSHOT_DIR", "").strip()
    if explicit:
        return Path(explicit)
    candidate = workspace_root / "screenshots"
    if workspace_root.exists():
        return candidate
    return Path(tempfile.gettempdir()) / "sts2_mcp_screenshots"


@dataclass(slots=True)
class ServerConfig:
    """Runtime configuration for the STS2 MCP server."""

    bridge_url: str = ""
    bridge_port: int | None = None
    game_dir: Path = field(default_factory=discover_sts2_game_dir)
    appdata_dir: Path = field(default_factory=lambda: Path(os.environ.get("STS2_APPDATA_DIR", str(_default_appdata_dir()))))
    settings_path_override: Path | None = None
    workspace_root: Path = field(default_factory=_default_workspace_root)
    bridge_project_override: Path | None = None
    inspector_exe_override: Path | None = None
    screenshot_dir: Path | None = None
    steam_app_id: str = field(default_factory=lambda: os.environ.get("STS2_STEAM_APP_ID", DEFAULT_STEAM_APP_ID).strip() or DEFAULT_STEAM_APP_ID)
    http_timeout_s: float = 15.0

    def __post_init__(self) -> None:
        if self.bridge_url:
            self.bridge_url = self.bridge_url.rstrip("/")
            if self.bridge_port is None:
                parsed_port = DEFAULT_BRIDGE_PORT
                try:
                    without_scheme = self.bridge_url.split("://", 1)[-1]
                    host_port = without_scheme.split("/", 1)[0]
                    if ":" in host_port:
                        parsed_port = int(host_port.rsplit(":", 1)[-1])
                except ValueError:
                    pass
                self.bridge_port = parsed_port
        elif self.bridge_port is not None:
            self.bridge_url = f"http://127.0.0.1:{int(self.bridge_port)}"
        else:
            self.bridge_url = _default_bridge_url()
            parsed_port = DEFAULT_BRIDGE_PORT
            try:
                without_scheme = self.bridge_url.split("://", 1)[-1]
                host_port = without_scheme.split("/", 1)[0]
                if ":" in host_port:
                    parsed_port = int(host_port.rsplit(":", 1)[-1])
            except ValueError:
                pass
            self.bridge_port = parsed_port

        if self.settings_path_override is None:
            env_settings = os.environ.get("STS2_SETTINGS_PATH", "").strip()
            if env_settings:
                self.settings_path_override = Path(env_settings)

        if self.bridge_project_override is None:
            env_proj = os.environ.get("STS2_BRIDGE_PROJECT", "").strip()
            if env_proj:
                self.bridge_project_override = Path(env_proj)

        if self.inspector_exe_override is None:
            env_inspector = os.environ.get("STS2_INSPECTOR_EXE", "").strip()
            if env_inspector:
                self.inspector_exe_override = Path(env_inspector)

        if self.screenshot_dir is None:
            self.screenshot_dir = _default_screenshot_dir(self.workspace_root)

        env_timeout = os.environ.get("STS2_MCP_HTTP_TIMEOUT_S", "").strip()
        if env_timeout:
            try:
                self.http_timeout_s = max(1.0, float(env_timeout))
            except ValueError:
                pass

    @property
    def game_exe(self) -> Path:
        return self.game_dir / "SlayTheSpire2.exe"

    @property
    def mods_dir(self) -> Path:
        return self.game_dir / "mods"

    @property
    def logs_dir(self) -> Path:
        return self.appdata_dir / "logs"

    @property
    def godot_log_path(self) -> Path:
        return self.logs_dir / "godot.log"

    @property
    def bridge_project_path(self) -> Path:
        if self.bridge_project_override is not None:
            return self.bridge_project_override
        return self.workspace_root / "bridge" / "Sts2McpBridge.csproj"

    @property
    def inspector_exe_path(self) -> Path:
        if self.inspector_exe_override is not None:
            return self.inspector_exe_override
        release = self.workspace_root / "tools" / "Sts2Inspector" / "bin" / "Release" / "net9.0" / "Sts2Inspector.exe"
        if release.is_file():
            return release
        debug = self.workspace_root / "tools" / "Sts2Inspector" / "bin" / "Debug" / "net9.0" / "Sts2Inspector.exe"
        if debug.is_file():
            return debug
        return release

    @property
    def sts2_dll_path(self) -> Path:
        return self.game_dir / "data_sts2_windows_x86_64" / "sts2.dll"

    @property
    def protocol_doc_path(self) -> Path:
        return self.workspace_root / "docs" / "protocol.md"

    @property
    def api_notes_doc_path(self) -> Path:
        return self.workspace_root / "docs" / "sts2-api-notes.md"

    def resolve_settings_path(self, explicit_path: str | Path | None = None) -> Path:
        """Resolve the active STS2 settings.save path."""
        if explicit_path:
            return Path(explicit_path)
        if self.settings_path_override is not None:
            return self.settings_path_override

        steam_dir = self.appdata_dir / "steam"
        if steam_dir.is_dir():
            candidates = list(steam_dir.glob("*/settings.save"))
            if candidates:
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return candidates[0]

        default_candidate = self.appdata_dir / "default" / "settings.save"
        if default_candidate.exists():
            return default_candidate

        return steam_dir / "settings.save"
