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


def _steam_root_from_game_dir(game_dir: Path | None) -> Path | None:
    """Infer `<SteamLibrary>` root when `game_dir` is under `.../steamapps/common/<Game>`."""
    if game_dir is None:
        return None
    try:
        parent = game_dir.parent
        grandparent = parent.parent
        if parent.name.lower() == "common" and grandparent.name.lower() == "steamapps":
            return grandparent.parent
    except Exception:
        return None
    return None


def discover_steam_library_roots(
    game_dir: Path | None = None,
    *,
    steam_roots: list[Path] | None = None,
) -> list[Path]:
    """Return deduplicated Steam library root directories from primary game root + libraryfolders.vdf."""
    raw_roots: list[Path] = []
    game_steam_root = _steam_root_from_game_dir(game_dir)
    if game_steam_root is not None:
        raw_roots.append(game_steam_root)
        raw_roots.extend(_parse_steam_library_folders(game_steam_root))

    roots_to_scan = list(steam_roots) if steam_roots is not None else _candidate_steam_roots()
    for steam_root in roots_to_scan:
        raw_roots.append(steam_root)
        raw_roots.extend(_parse_steam_library_folders(steam_root))

    deduped: list[Path] = []
    seen: set[str] = set()
    for root in raw_roots:
        try:
            norm = os.path.normcase(os.path.normpath(str(root)))
        except OSError:
            norm = str(root).lower()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        deduped.append(root)
    return deduped


def discover_workshop_bridge_dirs(
    game_dir: Path | None = None,
    *,
    steam_app_id: str = DEFAULT_STEAM_APP_ID,
    steam_roots: list[Path] | None = None,
) -> list[Path]:
    """Scan `<SteamLibrary>/steamapps/workshop/content/<steam_app_id>/*/Sts2McpBridge.json` across Steam libraries."""
    found: list[Path] = []
    seen: set[str] = set()

    def _add_if_bridge(item_dir: Path) -> None:
        manifest = item_dir / "Sts2McpBridge.json"
        if not manifest.is_file():
            return
        try:
            key = os.path.normcase(str(item_dir.resolve()))
        except OSError:
            key = os.path.normcase(str(item_dir))
        if key not in seen:
            seen.add(key)
            found.append(item_dir)

    env_ws = os.environ.get("STS2_WORKSHOP_DIR", "").strip()
    if env_ws:
        ws_path = Path(env_ws)
        if ws_path.is_dir():
            _add_if_bridge(ws_path)
            try:
                for child in sorted(ws_path.iterdir()):
                    if child.is_dir():
                        _add_if_bridge(child)
            except OSError:
                pass

    app_id = (steam_app_id or DEFAULT_STEAM_APP_ID).strip() or DEFAULT_STEAM_APP_ID
    for lib_root in discover_steam_library_roots(game_dir, steam_roots=steam_roots):
        content_dir = lib_root / "steamapps" / "workshop" / "content" / app_id
        if not content_dir.is_dir():
            continue
        try:
            for item_dir in sorted(content_dir.iterdir()):
                if item_dir.is_dir():
                    _add_if_bridge(item_dir)
        except OSError:
            continue

    return found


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


def _default_appdata_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "SlayTheSpire2"
    return Path.home() / "AppData" / "Roaming" / "SlayTheSpire2"


def _resolve_default_appdata_dir() -> Path:
    env_appdata = os.environ.get("STS2_APPDATA_DIR", "").strip()
    if env_appdata:
        return Path(env_appdata)
    return _default_appdata_dir()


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
    if (workspace_root / "bridge").is_dir():
        return workspace_root / "screenshots"
    return Path(tempfile.gettempdir()) / "sts2_mcp_screenshots"


@dataclass(slots=True)
class ServerConfig:
    """Runtime configuration for the STS2 MCP server."""

    bridge_url: str = ""
    bridge_port: int | None = None
    game_dir: Path | None = None
    appdata_dir: Path = field(default_factory=_resolve_default_appdata_dir)
    settings_path_override: Path | None = None
    workspace_root: Path = field(default_factory=_default_workspace_root)
    bridge_project_override: Path | None = None
    inspector_exe_override: Path | None = None
    sts2_dll_override: Path | None = None
    base_pck_override: Path | None = None
    screenshot_dir: Path | None = None
    steam_app_id: str = field(default_factory=lambda: os.environ.get("STS2_STEAM_APP_ID", DEFAULT_STEAM_APP_ID).strip() or DEFAULT_STEAM_APP_ID)
    http_timeout_s: float | None = None

    def __post_init__(self) -> None:
        game_dir_explicit = self.game_dir is not None
        if self.game_dir is None:
            self.game_dir = discover_sts2_game_dir()
        else:
            self.game_dir = Path(self.game_dir)

        self.appdata_dir = Path(self.appdata_dir)
        self.workspace_root = Path(self.workspace_root)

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
        else:
            self.settings_path_override = Path(self.settings_path_override)

        if self.bridge_project_override is None:
            env_proj = os.environ.get("STS2_BRIDGE_PROJECT", "").strip()
            if env_proj:
                self.bridge_project_override = Path(env_proj)
        else:
            self.bridge_project_override = Path(self.bridge_project_override)

        if self.inspector_exe_override is None:
            env_inspector = os.environ.get("STS2_INSPECTOR_EXE", "").strip()
            if env_inspector:
                self.inspector_exe_override = Path(env_inspector)
        else:
            self.inspector_exe_override = Path(self.inspector_exe_override)

        if self.sts2_dll_override is None and not game_dir_explicit:
            env_dll = os.environ.get("STS2_DLL", "").strip()
            if env_dll:
                self.sts2_dll_override = Path(env_dll)
        elif self.sts2_dll_override is not None:
            self.sts2_dll_override = Path(self.sts2_dll_override)

        if self.base_pck_override is None and not game_dir_explicit:
            env_pck = os.environ.get("STS2_PCK", "").strip()
            if env_pck:
                self.base_pck_override = Path(env_pck)
        elif self.base_pck_override is not None:
            self.base_pck_override = Path(self.base_pck_override)

        if self.screenshot_dir is None:
            self.screenshot_dir = _default_screenshot_dir(self.workspace_root)
        else:
            self.screenshot_dir = Path(self.screenshot_dir)

        if self.http_timeout_s is None:
            resolved_timeout = 15.0
            env_timeout = os.environ.get("STS2_MCP_HTTP_TIMEOUT_S", "").strip()
            if env_timeout:
                try:
                    resolved_timeout = max(1.0, float(env_timeout))
                except ValueError:
                    pass
            self.http_timeout_s = resolved_timeout
        else:
            self.http_timeout_s = max(0.1, float(self.http_timeout_s))

    @property
    def game_exe(self) -> Path:
        return self.game_dir / "SlayTheSpire2.exe"

    @property
    def mods_dir(self) -> Path:
        return self.game_dir / "mods"

    def workshop_bridge_dirs(self) -> list[Path]:
        """Discover Steam Workshop installations of Sts2McpBridge across Steam libraries."""
        return discover_workshop_bridge_dirs(self.game_dir, steam_app_id=self.steam_app_id)

    @property
    def workshop_bridge_dir(self) -> Path | None:
        dirs = self.workshop_bridge_dirs()
        return dirs[0] if dirs else None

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
        names = ("Sts2Inspector.exe", "Sts2Inspector") if sys.platform == "win32" else ("Sts2Inspector", "Sts2Inspector.exe")
        base = self.workspace_root / "tools" / "Sts2Inspector" / "bin"
        for cfg_name in ("Release", "Debug"):
            for exe_name in names:
                cand = base / cfg_name / "net9.0" / exe_name
                if cand.is_file():
                    return cand
        return base / "Release" / "net9.0" / names[0]

    @property
    def sts2_dll_path(self) -> Path:
        if self.sts2_dll_override is not None:
            return self.sts2_dll_override
        assert self.game_dir is not None
        return self.game_dir / "data_sts2_windows_x86_64" / "sts2.dll"

    @property
    def base_pck_path(self) -> Path:
        if self.base_pck_override is not None:
            return self.base_pck_override
        assert self.game_dir is not None
        primary = self.game_dir / "SlayTheSpire2.pck"
        if primary.is_file():
            return primary
        if self.game_dir.is_dir():
            pcks = sorted(self.game_dir.glob("*.pck"))
            if pcks:
                return pcks[0]
        return primary

    @property
    def snapshot_dir(self) -> Path:
        explicit = os.environ.get("STS2_MCP_SNAPSHOT_DIR", "").strip()
        if explicit:
            return Path(explicit)
        return Path(tempfile.gettempdir()) / "sts2_mcp_snapshots"

    def _resolve_doc_path(self, filename: str) -> Path:
        workspace_doc = self.workspace_root / "docs" / filename
        if workspace_doc.is_file():
            return workspace_doc
        bundled_doc = Path(__file__).resolve().parent / "docs" / filename
        if bundled_doc.is_file():
            return bundled_doc
        prefix_doc = Path(sys.prefix) / "share" / "sts2_mcp" / "docs" / filename
        if prefix_doc.is_file():
            return prefix_doc
        return workspace_doc

    @property
    def protocol_doc_path(self) -> Path:
        return self._resolve_doc_path("protocol.md")

    @property
    def api_notes_doc_path(self) -> Path:
        return self._resolve_doc_path("sts2-api-notes.md")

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
