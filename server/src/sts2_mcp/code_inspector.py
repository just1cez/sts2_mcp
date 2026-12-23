"""Offline .NET assembly inspection & decompilation wrapper around tools/Sts2Inspector."""

from __future__ import annotations

import asyncio
import shlex
import time
from pathlib import Path
from typing import Any

from .config import ServerConfig

VALID_MODES = frozenset({"find", "subclasses", "members", "decompile", "strings", "refs"})


class CodeInspector:
    """Runs Sts2Inspector.exe offline against sts2.dll or any mod DLL."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config

    def resolve_target_dll(self, target: str = "sts2") -> Path | None:
        """Resolve 'sts2', a mod name/ID, or an explicit DLL path."""
        cleaned = target.strip()
        if not cleaned or cleaned.lower() in {"sts2", "sts2.dll", "game"}:
            return self.config.sts2_dll_path

        direct = Path(cleaned)
        if direct.is_file():
            return direct

        # Check mods/<target>/<target>.dll and recursive case-insensitive match under mods/
        base_name = cleaned if cleaned.lower().endswith(".dll") else f"{cleaned}.dll"
        stem = base_name[:-4]

        mod_direct = self.config.mods_dir / stem / base_name
        if mod_direct.is_file():
            return mod_direct

        if self.config.mods_dir.is_dir():
            target_lower = base_name.lower()
            for candidate in self.config.mods_dir.rglob("*.dll"):
                if candidate.name.lower() == target_lower:
                    return candidate

        # Check game core data directory (e.g. GodotSharp.dll, 0Harmony.dll)
        core_candidate = self.config.sts2_dll_path.parent / base_name
        if core_candidate.is_file():
            return core_candidate

        # Check workspace bridge output directory if targeting Sts2McpBridge offline
        if stem.lower() == "sts2mcpbridge":
            for bridge_release in (
                self.config.workspace_root / "bridge" / "bin" / "Release" / "Sts2McpBridge.dll",
                self.config.workspace_root / "bridge" / "bin" / "Release" / "net9.0" / "Sts2McpBridge.dll",
                self.config.workspace_root / "bridge" / "bin" / "Debug" / "Sts2McpBridge.dll",
            ):
                if bridge_release.is_file():
                    return bridge_release

        return None

    async def inspect(
        self,
        *,
        mode: str,
        query: str,
        target: str = "sts2",
        include_all: bool = False,
        max_results: int = 200,
        max_chars: int = 40000,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Execute Sts2Inspector.exe and return structured output."""
        norm_mode = mode.strip().lower()
        if norm_mode not in VALID_MODES:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid mode '{mode}'. Choose one of: {', '.join(sorted(VALID_MODES))}.",
            }

        cleaned_query = query.strip()
        if not cleaned_query:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": "'query' must be non-empty.",
            }

        exe = self.config.inspector_exe_path
        if not exe.is_file():
            return {
                "ok": False,
                "error_code": "INSPECTOR_NOT_FOUND",
                "message": (
                    f"Sts2Inspector.exe not found at: {exe}. "
                    "Build it with `dotnet build tools/Sts2Inspector/Sts2Inspector.csproj -c Release`."
                ),
            }

        dll_path = self.resolve_target_dll(target)
        if dll_path is None or not dll_path.is_file():
            return {
                "ok": False,
                "error_code": "TARGET_DLL_NOT_FOUND",
                "message": f"Could not resolve assembly DLL for target '{target}'.",
                "details": {"target": target, "searched_game_dir": str(self.config.game_dir)},
            }

        cmd = [str(exe), "--dll", str(dll_path), norm_mode]
        if norm_mode in {"members", "decompile"}:
            # Allow passing multiple space-separated type/member names cleanly
            try:
                cmd.extend(shlex.split(cleaned_query))
            except ValueError:
                cmd.extend(cleaned_query.split())
        elif norm_mode == "find":
            cmd.append(cleaned_query)
            if include_all:
                cmd.append("--all")
        elif norm_mode in {"strings", "refs"}:
            cmd.append(cleaned_query)
            cmd.append(str(max(1, min(int(max_results), 2000))))
        else:
            cmd.append(cleaned_query)

        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return {
                "ok": False,
                "error_code": "INSPECTOR_TIMEOUT",
                "message": f"Sts2Inspector exceeded {timeout_s:.1f}s timeout.",
            }
        except OSError as exc:
            return {
                "ok": False,
                "error_code": "INSPECTOR_EXEC_ERROR",
                "message": f"Failed to execute Sts2Inspector: {exc}",
            }

        elapsed_ms = int((time.monotonic() - started) * 1000)
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        cap = max(1000, min(int(max_chars), 200000))
        total_chars = len(stdout_text)
        truncated = total_chars > cap
        output = stdout_text[:cap] + ("\n... [truncated]" if truncated else "")

        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "mode": norm_mode,
            "query": cleaned_query,
            "target": target,
            "dll_path": str(dll_path),
            "elapsed_ms": elapsed_ms,
            "total_chars": total_chars,
            "truncated": truncated,
            "output": output,
            "stderr": stderr_text or None,
        }
