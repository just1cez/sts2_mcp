"""Process lifecycle, dotnet build/deploy, settings.save, and godot.log helpers."""

from __future__ import annotations

import asyncio
import csv
import ctypes
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ServerConfig

GAME_PROCESS_NAME = "SlayTheSpire2.exe"

_RENDERER_MAP = {
    "vulkan": "vulkan",
    "d3d12": "d3d12",
    "dx12": "d3d12",
    "opengl": "opengl3",
    "opengl3": "opengl3",
}

_EXCEPTION_RE = re.compile(
    r"(Unhandled exception|Exception:|System\.[A-Za-z0-9_.]+Exception|\bNullReferenceException\b|\bInvalidOperationException\b)",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(r"(\[ERROR\]|^\s*ERROR:|^\s*SCRIPT ERROR:|^\s*USER ERROR:)", re.IGNORECASE)
_WARN_RE = re.compile(r"(\[WARN(?:ING)?\]|^\s*WARNING:|^\s*USER WARNING:)", re.IGNORECASE)
_DEBUG_RE = re.compile(r"(\[DEBUG\]|^\s*DEBUG:)", re.IGNORECASE)
_CONTINUATION_RE = re.compile(
    r"^(\s+at[: ]|\s+GDScript backtrace|\s+\[\d+\]\s|\s+--- End of stack trace|\s+---> )"
)
_MSBUILD_DIAG_RE = re.compile(r":\s*(error|warning)\s+[A-Z]+\d+\s*:", re.IGNORECASE)
_MSBUILD_STRUCTURED_RE = re.compile(
    r"^\s*(?P<file>.+?)\((?P<line>\d+)(?:,(?P<column>\d+))?\)\s*:\s*"
    r"(?P<severity>error|warning)\s+(?P<code>[A-Za-z]+\d+)\s*:\s*(?P<message>.+?)(?:\s+\[[^\]]+\])?\s*$",
    re.IGNORECASE,
)


def parse_msbuild_diagnostics(text: str, *, limit: int = 50) -> tuple[list[str], list[dict[str, Any]]]:
    """Extract raw and structured file:line:col MSBuild warning/error diagnostics."""
    raw_list: list[str] = []
    structured: list[dict[str, Any]] = []
    seen: set[str] = set()

    for line in text.splitlines():
        if not _MSBUILD_DIAG_RE.search(line):
            continue
        stripped = line.strip()
        if stripped in seen:
            continue
        seen.add(stripped)
        raw_list.append(stripped)

        m = _MSBUILD_STRUCTURED_RE.match(stripped)
        if m:
            structured.append(
                {
                    "file": m.group("file").strip(),
                    "line": int(m.group("line")),
                    "column": int(m.group("column")) if m.group("column") else None,
                    "severity": m.group("severity").lower(),
                    "code": m.group("code"),
                    "message": m.group("message").strip(),
                    "raw": stripped,
                }
            )
        else:
            sev_match = re.search(r":\s*(error|warning)\s+([A-Za-z]+\d+)\s*:\s*(.+)$", stripped, re.IGNORECASE)
            structured.append(
                {
                    "file": None,
                    "line": None,
                    "column": None,
                    "severity": sev_match.group(1).lower() if sev_match else "error",
                    "code": sev_match.group(2) if sev_match else None,
                    "message": sev_match.group(3).strip() if sev_match else stripped,
                    "raw": stripped,
                }
            )
        if len(raw_list) >= limit:
            break

    return raw_list, structured


def is_pid_running(pid: int) -> bool:
    """Return True if a Windows process with the given PID is still active."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            process_query_limited = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def find_game_processes(process_name: str = GAME_PROCESS_NAME) -> list[dict[str, Any]]:
    """Find running SlayTheSpire2.exe processes without spawning heavy shells."""
    if sys.platform != "win32":
        return []
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/FO", "CSV", "/NH"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            timeout=5,
        )
    except Exception:
        return []

    processes: list[dict[str, Any]] = []
    reader = csv.reader(io.StringIO(proc.stdout))
    for row in reader:
        if len(row) >= 2 and row[0].strip().lower() == process_name.lower():
            pid_str = row[1].strip()
            if pid_str.isdigit():
                processes.append(
                    {
                        "name": row[0].strip(),
                        "pid": int(pid_str),
                        "session_name": row[2].strip() if len(row) > 2 else None,
                        "memory": row[4].strip() if len(row) > 4 else None,
                    }
                )
    return processes


def classify_log_line(line: str) -> str:
    """Classify a godot.log line into exception | error | warn | debug | info."""
    if _EXCEPTION_RE.search(line):
        return "exception"
    if _ERROR_RE.search(line):
        return "error"
    if _WARN_RE.search(line):
        return "warn"
    if _DEBUG_RE.search(line):
        return "debug"
    return "info"


def parse_godot_log_text(
    text: str,
    *,
    tail_lines: int = 200,
    level: str = "",
    contains: str = "",
    errors_only: bool = False,
) -> dict[str, Any]:
    """Parse godot.log content into structured entries with grouped backtraces."""
    raw_lines = text.splitlines()
    entries: list[dict[str, Any]] = []

    for idx, line in enumerate(raw_lines, start=1):
        if not line.strip():
            continue
        if entries and _CONTINUATION_RE.match(line):
            prev = entries[-1]
            prev["details"].append(line)
            if _EXCEPTION_RE.search(line) and prev["level"] not in {"exception"}:
                prev["level"] = "exception"
            continue

        entries.append(
            {
                "line": idx,
                "level": classify_log_line(line),
                "message": line,
                "details": [],
            }
        )

    allowed_levels: set[str] | None = None
    if errors_only:
        allowed_levels = {"error", "exception"}
    elif level.strip():
        allowed_levels = {part.strip().lower() for part in level.split(",") if part.strip()}

    needle = contains.strip().lower()
    filtered: list[dict[str, Any]] = []
    level_counts: dict[str, int] = {"debug": 0, "info": 0, "warn": 0, "error": 0, "exception": 0}

    for entry in entries:
        lv = entry["level"]
        level_counts[lv] = level_counts.get(lv, 0) + 1
        if allowed_levels is not None and lv not in allowed_levels:
            continue
        if needle:
            haystack = entry["message"].lower()
            if entry["details"]:
                haystack += "\n" + "\n".join(entry["details"]).lower()
            if needle not in haystack:
                continue
        filtered.append(entry)

    limit = max(1, min(int(tail_lines), 5000))
    truncated = len(filtered) > limit
    returned = filtered[-limit:] if truncated else filtered

    return {
        "total_lines": len(raw_lines),
        "total_entries": len(entries),
        "matched_entries": len(filtered),
        "truncated": truncated,
        "level_counts": level_counts,
        "entries": returned,
    }


class ProcessManager:
    """Manages Slay the Spire 2 process lifecycle, mod configs, dotnet builds, and log files."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config

    def status(self) -> dict[str, Any]:
        """Return current local process & path status (offline, does not call bridge)."""
        procs = find_game_processes()
        settings_path = self.config.resolve_settings_path()
        return {
            "running": len(procs) > 0,
            "processes": procs,
            "game_dir": str(self.config.game_dir),
            "game_exe": str(self.config.game_exe),
            "game_exe_exists": self.config.game_exe.is_file(),
            "mods_dir": str(self.config.mods_dir),
            "bridge_mod_deployed": (self.config.mods_dir / "Sts2McpBridge" / "Sts2McpBridge.dll").is_file(),
            "settings_path": str(settings_path),
            "settings_exists": settings_path.is_file(),
            "godot_log_path": str(self.config.godot_log_path),
            "godot_log_exists": self.config.godot_log_path.is_file(),
            "bridge_url": self.config.bridge_url,
        }

    def launch(
        self,
        *,
        renderer: str = "vulkan",
        windowed: bool = True,
        skip_intro: bool = True,
        width: int = 1280,
        height: int = 720,
        bridge_port: int | None = None,
        extra_args: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        allow_multiple: bool = False,
    ) -> dict[str, Any]:
        """Launch SlayTheSpire2.exe without inheriting MCP stdio handles."""
        if not self.config.game_exe.is_file():
            return {
                "ok": False,
                "error_code": "GAME_EXE_NOT_FOUND",
                "message": f"Game executable not found at: {self.config.game_exe}",
            }

        try:
            effective_port = int(bridge_port) if bridge_port is not None else int(self.config.bridge_port or 15526)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid bridge_port '{bridge_port}'. Must be an integer between 1024 and 65535.",
            }
        if not (1024 <= effective_port <= 65535):
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid bridge_port {effective_port}. Must be between 1024 and 65535.",
            }

        try:
            width_i = int(width)
            height_i = int(height)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": "Invalid resolution: width and height must be positive integers.",
            }
        if width_i <= 0 or height_i <= 0:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid resolution {width_i}x{height_i}. Both width and height must be > 0.",
            }

        driver = _RENDERER_MAP.get(renderer.strip().lower())
        if not driver:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Unsupported renderer '{renderer}'. Choose one of: vulkan, d3d12, opengl3.",
            }

        multi_allowed = allow_multiple or (bridge_port is not None and effective_port != int(self.config.bridge_port or 15526))

        existing = find_game_processes()
        if existing and not multi_allowed:
            return {
                "ok": True,
                "already_running": True,
                "pid": existing[0]["pid"],
                "processes": existing,
                "bridge_port": effective_port,
                "message": f"{GAME_PROCESS_NAME} is already running (PID {existing[0]['pid']}).",
            }

        cmd = [str(self.config.game_exe), "--rendering-driver", driver]
        if windowed:
            cmd.extend(["--windowed", "--resolution", f"{width_i}x{height_i}"])
        if extra_args:
            cmd.extend(str(a) for a in extra_args)

        env = os.environ.copy()
        env["STS2_MCP_PORT"] = str(effective_port)
        env.setdefault("SteamAppId", self.config.steam_app_id)
        env.setdefault("SteamGameId", self.config.steam_app_id)
        if windowed:
            env["STS2_DEV_WINDOWED"] = "1"
        else:
            env.pop("STS2_DEV_WINDOWED", None)
        if skip_intro:
            env["STS2_DEV_SKIP"] = "1"
        else:
            env.pop("STS2_DEV_SKIP", None)
        if env_overrides:
            env.update({str(k): str(v) for k, v in env_overrides.items()})

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.config.game_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
        except OSError as exc:
            return {
                "ok": False,
                "error_code": "LAUNCH_FAILED",
                "message": f"Failed to launch {self.config.game_exe}: {exc}",
                "command": cmd,
            }

        return {
            "ok": True,
            "already_running": False,
            "pid": proc.pid,
            "command": cmd,
            "cwd": str(self.config.game_dir),
            "renderer": driver,
            "windowed": windowed,
            "skip_intro": skip_intro,
            "bridge_port": effective_port,
        }

    async def _terminate_pid(self, target_pid: int, *, force: bool) -> None:
        if sys.platform == "win32":
            cmd = ["taskkill", "/F", "/PID", str(target_pid)] if force else ["taskkill", "/PID", str(target_pid)]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
            except OSError:
                pass
        else:
            sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
            try:
                os.kill(target_pid, sig)
            except OSError:
                pass

    async def stop(
        self,
        *,
        pid: int | None = None,
        force: bool = False,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Terminate running SlayTheSpire2.exe process(es)."""
        targets = [pid] if pid is not None else [p["pid"] for p in find_game_processes()]
        if not targets:
            return {
                "ok": True,
                "stopped_pids": [],
                "message": f"No running {GAME_PROCESS_NAME} processes found.",
            }

        stopped: list[int] = []
        forced: list[int] = []

        for target_pid in targets:
            if not is_pid_running(target_pid):
                continue

            if not force:
                await self._terminate_pid(target_pid, force=False)
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline and is_pid_running(target_pid):
                    await asyncio.sleep(0.25)

            if is_pid_running(target_pid):
                await self._terminate_pid(target_pid, force=True)
                forced.append(target_pid)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and is_pid_running(target_pid):
                    await asyncio.sleep(0.2)

            if not is_pid_running(target_pid):
                stopped.append(target_pid)

        remaining = [t for t in targets if is_pid_running(t)]
        return {
            "ok": len(remaining) == 0,
            "stopped_pids": stopped,
            "forced_pids": forced,
            "remaining_pids": remaining,
        }

    def ensure_mod_enabled(
        self,
        *,
        mod_id: str = "Sts2McpBridge",
        source: str | None = None,
        enabled: bool = True,
        enable_mods_globally: bool = True,
        full_console: bool | None = None,
        skip_intro_logo: bool | None = None,
        fullscreen: bool | None = None,
        settings_path: str | Path | None = None,
        backup: bool = True,
    ) -> dict[str, Any]:
        """Safely back up and update STS2 settings.save to enable/configure a mod."""
        target_path = self.config.resolve_settings_path(settings_path)
        if not target_path.is_file():
            return {
                "ok": False,
                "error_code": "SETTINGS_NOT_FOUND",
                "message": f"settings.save not found at: {target_path}",
                "settings_path": str(target_path),
            }

        try:
            raw_text = target_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            return {
                "ok": False,
                "error_code": "SETTINGS_IO_ERROR",
                "message": f"Failed to read {target_path}: {exc}",
                "settings_path": str(target_path),
            }
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "error_code": "SETTINGS_PARSE_ERROR",
                "message": f"Failed to parse JSON in {target_path}: {exc}",
                "settings_path": str(target_path),
            }

        if not isinstance(data, dict):
            return {
                "ok": False,
                "error_code": "SETTINGS_INVALID_FORMAT",
                "message": f"Expected JSON object in {target_path}.",
                "settings_path": str(target_path),
            }

        changes: list[str] = []

        mod_settings = data.get("mod_settings")
        if not isinstance(mod_settings, dict):
            mod_settings = {"mod_list": [], "mods_enabled": True}
            data["mod_settings"] = mod_settings
            changes.append("created mod_settings")

        if enable_mods_globally and mod_settings.get("mods_enabled") is not True:
            mod_settings["mods_enabled"] = True
            changes.append("mod_settings.mods_enabled=true")

        mod_list = mod_settings.get("mod_list")
        if not isinstance(mod_list, list):
            mod_list = []
            mod_settings["mod_list"] = mod_list
            changes.append("created mod_settings.mod_list")

        matched_entry: dict[str, Any] | None = None
        for entry in mod_list:
            if isinstance(entry, dict) and str(entry.get("id", "")).lower() == mod_id.lower():
                matched_entry = entry
                break

        if matched_entry is None:
            resolved_source = source or "mods_directory"
            matched_entry = {
                "id": mod_id,
                "is_enabled": bool(enabled),
                "source": resolved_source,
            }
            mod_list.append(matched_entry)
            changes.append(f"added mod '{mod_id}' (is_enabled={enabled}, source={resolved_source})")
        else:
            if matched_entry.get("is_enabled") is not bool(enabled):
                matched_entry["is_enabled"] = bool(enabled)
                changes.append(f"set mod '{mod_id}' is_enabled={enabled}")
            if source is not None and source != "":
                if matched_entry.get("source") != source:
                    matched_entry["source"] = source
                    changes.append(f"set mod '{mod_id}' source={source}")
            elif not matched_entry.get("source"):
                matched_entry["source"] = "mods_directory"
                changes.append(f"set mod '{mod_id}' source=mods_directory")

        optional_flags = {
            "full_console": full_console,
            "skip_intro_logo": skip_intro_logo,
            "fullscreen": fullscreen,
        }
        for key, value in optional_flags.items():
            if value is not None and data.get(key) is not bool(value):
                data[key] = bool(value)
                changes.append(f"set {key}={value}")

        backup_path: str | None = None
        if changes:
            tmp_name: str | None = None
            try:
                if backup:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    bak = target_path.with_name(f"{target_path.name}.bak.{stamp}")
                    counter = 1
                    while bak.exists():
                        bak = target_path.with_name(f"{target_path.name}.bak.{stamp}.{counter}")
                        counter += 1
                    shutil.copy2(target_path, bak)
                    backup_path = str(bak)

                serialized = json.dumps(data, ensure_ascii=False, indent=2)
                fd, tmp_name = tempfile.mkstemp(dir=str(target_path.parent), prefix=".settings_", suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(serialized)
                os.replace(tmp_name, target_path)
            except OSError as exc:
                if tmp_name:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                return {
                    "ok": False,
                    "error_code": "SETTINGS_IO_ERROR",
                    "message": f"Failed to update {target_path}: {exc}",
                    "settings_path": str(target_path),
                    "backup_path": backup_path,
                }
            except Exception:
                if tmp_name:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                raise

        return {
            "ok": True,
            "changed": len(changes) > 0,
            "changes": changes,
            "settings_path": str(target_path),
            "backup_path": backup_path,
            "mod_entry": matched_entry,
            "mods_enabled": mod_settings.get("mods_enabled"),
        }

    async def build_and_deploy(
        self,
        *,
        target: str = "bridge",
        project_path: str | None = None,
        configuration: str = "Release",
        deploy: bool = True,
        deploy_dir: str | None = None,
        mod_id: str | None = None,
        extra_msbuild_props: dict[str, str] | None = None,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        """Run dotnet build (and optional deploy) for the bridge or a custom mod .csproj."""
        resolved_project: Path
        is_bridge = False

        if project_path:
            resolved_project = Path(project_path)
        elif target.strip().lower() == "bridge":
            resolved_project = self.config.bridge_project_path
            is_bridge = True
        else:
            candidate = Path(target)
            if candidate.is_dir():
                csprojs = list(candidate.glob("*.csproj"))
                if len(csprojs) == 1:
                    resolved_project = csprojs[0]
                else:
                    return {
                        "ok": False,
                        "error_code": "INVALID_ARGUMENT",
                        "message": f"Directory '{candidate}' contains {len(csprojs)} .csproj files; pass explicit project_path.",
                    }
            else:
                resolved_project = candidate

        if not resolved_project.is_file():
            return {
                "ok": False,
                "error_code": "PROJECT_NOT_FOUND",
                "message": f"C# project file not found at: {resolved_project}",
            }

        if resolved_project.stem.lower() == "sts2mcpbridge":
            is_bridge = True

        cmd = ["dotnet", "build", str(resolved_project), "-c", configuration]
        props: dict[str, str] = {}
        if is_bridge:
            props["Sts2GameDir"] = str(self.config.game_dir)
            if deploy:
                props["DeployToGame"] = "true"
        if extra_msbuild_props:
            props.update({str(k): str(v) for k, v in extra_msbuild_props.items()})

        for k, v in props.items():
            cmd.append(f"-p:{k}={v}")

        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(resolved_project.parent),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except FileNotFoundError:
            return {
                "ok": False,
                "error_code": "DOTNET_NOT_FOUND",
                "message": "'dotnet' CLI was not found on PATH.",
            }
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return {
                "ok": False,
                "error_code": "BUILD_TIMEOUT",
                "message": f"dotnet build exceeded {timeout_s:.1f}s timeout.",
            }

        elapsed_ms = int((time.monotonic() - started) * 1000)
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")

        diagnostics, structured_diagnostics = parse_msbuild_diagnostics(stdout_text + "\n" + stderr_text, limit=50)

        deployed_files: list[str] = []
        if deploy and proc.returncode == 0:
            if is_bridge:
                bridge_mod_dir = self.config.mods_dir / "Sts2McpBridge"
                if bridge_mod_dir.is_dir():
                    deployed_files = sorted(str(p) for p in bridge_mod_dir.iterdir() if p.is_file())
            else:
                proj_stem = resolved_project.stem
                effective_mod_id = mod_id.strip() if isinstance(mod_id, str) and mod_id.strip() else None
                dest_dir = Path(deploy_dir) if deploy_dir else (self.config.mods_dir / (effective_mod_id or proj_stem))
                dest_dir.mkdir(parents=True, exist_ok=True)
                bin_config_dir = resolved_project.parent / "bin" / configuration
                out_dirs: list[Path] = []
                if bin_config_dir.is_dir():
                    out_dirs.extend(p for p in bin_config_dir.glob("net*") if p.is_dir())
                    out_dirs.append(bin_config_dir)
                    out_dirs.sort(
                        key=lambda p: (p / f"{proj_stem}.dll").stat().st_mtime
                        if (p / f"{proj_stem}.dll").is_file()
                        else p.stat().st_mtime,
                        reverse=True,
                    )
                search_roots = out_dirs + [resolved_project.parent]
                copied_names: set[str] = set()
                for root in search_roots:
                    for ext in (".dll", ".pdb", ".json", ".pck"):
                        cand = root / f"{proj_stem}{ext}"
                        if cand.is_file() and cand.name.lower() not in copied_names:
                            dest_file = dest_dir / cand.name
                            shutil.copy2(cand, dest_file)
                            deployed_files.append(str(dest_file))
                            copied_names.add(cand.name.lower())
                        elif effective_mod_id and ext in (".json", ".pck"):
                            alt = root / f"{effective_mod_id}{ext}"
                            if alt.is_file() and alt.name.lower() not in copied_names:
                                dest_file = dest_dir / alt.name
                                shutil.copy2(alt, dest_file)
                                deployed_files.append(str(dest_file))
                                copied_names.add(alt.name.lower())

        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "project": str(resolved_project),
            "configuration": configuration,
            "command": cmd,
            "elapsed_ms": elapsed_ms,
            "diagnostics": diagnostics,
            "structured_diagnostics": structured_diagnostics,
            "error_count": sum(1 for d in structured_diagnostics if d["severity"] == "error"),
            "warning_count": sum(1 for d in structured_diagnostics if d["severity"] == "warning"),
            "stdout_tail": "\n".join(stdout_text.splitlines()[-40:]),
            "stderr_tail": "\n".join(stderr_text.splitlines()[-40:]),
            "deployed_files": deployed_files,
        }

    def read_godot_log(
        self,
        *,
        log_file: str | None = None,
        tail_lines: int = 200,
        level: str = "",
        contains: str = "",
        errors_only: bool = False,
        list_files: bool = False,
    ) -> dict[str, Any]:
        """Read and parse STS2 godot.log (works offline even if game crashed)."""
        available_files: list[dict[str, Any]] = []
        if list_files and self.config.logs_dir.is_dir():
            files = sorted(
                self.config.logs_dir.glob("*.log"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            available_files = [
                {
                    "name": p.name,
                    "path": str(p),
                    "size_bytes": p.stat().st_size,
                    "modified_utc": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                }
                for p in files[:20]
            ]

        if log_file:
            candidate = Path(log_file)
            target = candidate if candidate.is_absolute() else (self.config.logs_dir / log_file)
        else:
            target = self.config.godot_log_path

        if not target.is_file():
            result: dict[str, Any] = {
                "ok": False,
                "error_code": "LOG_FILE_NOT_FOUND",
                "message": f"Log file not found at: {target}",
                "path": str(target),
            }
            if list_files:
                result["available_files"] = available_files
            return result

        stat = target.stat()
        text = target.read_text(encoding="utf-8", errors="replace")
        parsed = parse_godot_log_text(
            text,
            tail_lines=tail_lines,
            level=level,
            contains=contains,
            errors_only=errors_only,
        )
        result = {
            "ok": True,
            "path": str(target),
            "size_bytes": stat.st_size,
            "modified_utc": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            **parsed,
        }
        if list_files:
            result["available_files"] = available_files
        return result
