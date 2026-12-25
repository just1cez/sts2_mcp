"""Offline .NET assembly and Godot .pck asset inspector wrapper around tools/Sts2Inspector."""

from __future__ import annotations

import asyncio
import json
import shlex
import time
from pathlib import Path
from typing import Any

from .config import ServerConfig

VALID_CODE_MODES = frozenset({"find", "subclasses", "members", "decompile", "strings", "refs", "callgraph", "api_check"})
VALID_ASSET_MODES = frozenset({"list", "search", "read_text", "localization", "check_loc"})


def _check_balanced_braces(text: str) -> str | None:
    """Return an error string if SmartFormat braces `{...}` are unbalanced."""
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            if i + 1 < n and text[i + 1] == "{":
                i += 2
                continue
            depth += 1
        elif ch == "}":
            if i + 1 < n and text[i + 1] == "}":
                i += 2
                continue
            depth -= 1
            if depth < 0:
                return "Unmatched closing brace '}'"
        i += 1
    if depth != 0:
        return f"Unclosed SmartFormat brace(s) (depth={depth})"
    return None


class CodeInspector:
    """Runs Sts2Inspector.exe offline against sts2.dll, mod DLLs, and Godot .pck archives."""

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

        core_candidate = self.config.sts2_dll_path.parent / base_name
        if core_candidate.is_file():
            return core_candidate

        if stem.lower() == "sts2mcpbridge":
            for candidate in (
                self.config.workspace_root / "bridge" / "bin" / "Release" / "Sts2McpBridge.dll",
                self.config.workspace_root / "bridge" / "bin" / "Release" / "net9.0" / "Sts2McpBridge.dll",
                self.config.workspace_root / "bridge" / "bin" / "Debug" / "Sts2McpBridge.dll",
                self.config.workspace_root / "bridge" / "bin" / "Debug" / "net9.0" / "Sts2McpBridge.dll",
            ):
                if candidate.is_file():
                    return candidate

        return None

    def resolve_target_pck(self, target: str = "sts2") -> Path | None:
        """Resolve 'sts2' base .pck, a mod name/ID, or an explicit .pck path."""
        cleaned = target.strip()
        if not cleaned or cleaned.lower() in {"sts2", "base", "game", "slaythespire2.pck"}:
            return self.config.base_pck_path

        direct = Path(cleaned)
        if direct.is_file():
            return direct

        base_name = cleaned if cleaned.lower().endswith(".pck") else f"{cleaned}.pck"
        stem = base_name[:-4]

        mod_direct = self.config.mods_dir / stem / base_name
        if mod_direct.is_file():
            return mod_direct

        if self.config.mods_dir.is_dir():
            target_lower = base_name.lower()
            for candidate in self.config.mods_dir.rglob("*.pck"):
                if candidate.name.lower() == target_lower:
                    return candidate

        return None

    async def _run_exe(self, cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str, int]:
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return (
            int(proc.returncode or 0),
            stdout_bytes.decode("utf-8", errors="replace"),
            stderr_bytes.decode("utf-8", errors="replace").strip(),
            elapsed_ms,
        )

    async def inspect(
        self,
        *,
        mode: str,
        query: str = "",
        queries: list[str] | None = None,
        target: str = "sts2",
        include_all: bool = False,
        direction: str = "both",
        depth: int = 2,
        max_results: int = 200,
        max_chars: int = 40000,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Execute Sts2Inspector.exe assembly inspection modes."""
        norm_mode = mode.strip().lower().replace("-", "_")
        if norm_mode not in VALID_CODE_MODES:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid mode '{mode}'. Choose one of: {', '.join(sorted(VALID_CODE_MODES))}.",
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

        # Special mode: offline Mod API-Drift & Harmony Patch verifier
        if norm_mode == "api_check":
            mod_ref = (query.strip() if query.strip() else target.strip())
            if not mod_ref or mod_ref.lower() in {"sts2", "sts2.dll", "game"}:
                return {
                    "ok": False,
                    "error_code": "INVALID_ARGUMENT",
                    "message": "mode='api_check' requires a mod DLL name or path via 'target' or 'query'.",
                }
            mod_dll = self.resolve_target_dll(mod_ref)
            if mod_dll is None or not mod_dll.is_file():
                return {
                    "ok": False,
                    "error_code": "TARGET_DLL_NOT_FOUND",
                    "message": f"Could not resolve mod DLL for api_check target '{mod_ref}'.",
                }
            sts2_dll = self.config.sts2_dll_path
            if not sts2_dll.is_file():
                return {
                    "ok": False,
                    "error_code": "TARGET_DLL_NOT_FOUND",
                    "message": f"Base game sts2.dll not found at: {sts2_dll}",
                }
            cmd = [str(exe), "api-check", str(mod_dll), "--sts2", str(sts2_dll)]
            try:
                rc, stdout_text, stderr_text, elapsed_ms = await self._run_exe(cmd, timeout_s=timeout_s)
            except asyncio.TimeoutError:
                return {"ok": False, "error_code": "INSPECTOR_TIMEOUT", "message": f"Sts2Inspector api-check timed out after {timeout_s:.1f}s."}
            except OSError as exc:
                return {"ok": False, "error_code": "INSPECTOR_EXEC_ERROR", "message": f"Failed to execute Sts2Inspector: {exc}"}

            parsed_report: dict[str, Any] | None = None
            try:
                candidate = json.loads(stdout_text)
                if isinstance(candidate, dict):
                    parsed_report = candidate
            except ValueError:
                parsed_report = None

            cap = max(1000, min(int(max_chars), 200000))
            total_chars = len(stdout_text)
            truncated = total_chars > cap
            output = stdout_text[:cap] + ("\n... [truncated]" if truncated else "")

            return {
                "ok": rc == 0 or parsed_report is not None,
                "exit_code": rc,
                "mode": "api_check",
                "target": mod_ref,
                "dll_path": str(mod_dll),
                "sts2_dll_path": str(sts2_dll),
                "elapsed_ms": elapsed_ms,
                "report": parsed_report,
                "compatible": parsed_report.get("compatible") if parsed_report is not None else None,
                "total_chars": total_chars,
                "truncated": truncated,
                "output": output,
                "stderr": stderr_text or None,
            }

        # Collect single or batch queries
        batch_items = [q.strip() for q in (queries or []) if q and q.strip()]
        cleaned_query = query.strip()
        if not batch_items and not cleaned_query:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": "Provide non-empty 'query' or 'queries'.",
            }
        if not batch_items:
            batch_items = [cleaned_query]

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
            for item in batch_items:
                try:
                    cmd.extend(shlex.split(item))
                except ValueError:
                    cmd.extend(item.split())
        elif norm_mode == "refs" and len(batch_items) > 1:
            cmd.extend(batch_items)
            cmd.append(str(max(1, min(int(max_results), 2000))))
        elif norm_mode == "find":
            cmd.append(batch_items[0])
            if include_all:
                cmd.append("--all")
        elif norm_mode in {"strings", "refs"}:
            cmd.append(batch_items[0])
            cmd.append(str(max(1, min(int(max_results), 2000))))
        elif norm_mode == "callgraph":
            norm_dir = direction.strip().lower()
            if norm_dir not in {"callers", "callees", "both"}:
                norm_dir = "both"
            cmd.extend(batch_items)
            cmd.extend(
                [
                    "--direction",
                    norm_dir,
                    "--depth",
                    str(max(1, min(int(depth), 5))),
                    "--max",
                    str(max(1, min(int(max_results), 500))),
                ]
            )
        else:
            cmd.append(batch_items[0])

        try:
            rc, stdout_text, stderr_text, elapsed_ms = await self._run_exe(cmd, timeout_s=timeout_s)
        except asyncio.TimeoutError:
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

        # For single-arg modes called with multiple batch `queries`, aggregate sequentially
        if len(batch_items) > 1 and norm_mode in {"find", "subclasses", "strings"}:
            outputs = [f"### {batch_items[0]}\n{stdout_text}"]
            total_elapsed = elapsed_ms
            for extra_q in batch_items[1:]:
                sub_cmd = [str(exe), "--dll", str(dll_path), norm_mode, extra_q]
                if norm_mode == "find" and include_all:
                    sub_cmd.append("--all")
                elif norm_mode == "strings":
                    sub_cmd.append(str(max(1, min(int(max_results), 2000))))
                try:
                    sub_rc, sub_out, sub_err, sub_ms = await self._run_exe(sub_cmd, timeout_s=timeout_s)
                    total_elapsed += sub_ms
                    if sub_rc != 0:
                        rc = sub_rc
                    if sub_err:
                        stderr_text = (stderr_text + "\n" + sub_err).strip()
                    outputs.append(f"### {extra_q}\n{sub_out}")
                except asyncio.TimeoutError:
                    outputs.append(f"### {extra_q}\n[TIMEOUT]")
                except OSError as exc:
                    rc = 1
                    outputs.append(f"### {extra_q}\n[EXEC_ERROR: {exc}]")
            stdout_text = "\n\n".join(outputs)
            elapsed_ms = total_elapsed

        cap = max(1000, min(int(max_chars), 200000))
        total_chars = len(stdout_text)
        truncated = total_chars > cap
        output = stdout_text[:cap] + ("\n... [truncated]" if truncated else "")

        return {
            "ok": rc == 0,
            "exit_code": rc,
            "mode": norm_mode,
            "query": cleaned_query or ", ".join(batch_items),
            "queries": batch_items if len(batch_items) > 1 else None,
            "target": target,
            "dll_path": str(dll_path),
            "elapsed_ms": elapsed_ms,
            "total_chars": total_chars,
            "truncated": truncated,
            "output": output,
            "stderr": stderr_text or None,
        }

    async def inspect_assets(
        self,
        *,
        mode: str = "list",
        query: str = "",
        path: str = "",
        target: str = "sts2",
        extensions: str = "",
        lang: str = "eng",
        max_results: int = 100,
        max_chars: int = 40000,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Inspect Godot 4 .pck archives offline via Sts2Inspector.exe."""
        norm_mode = mode.strip().lower()
        if norm_mode not in VALID_ASSET_MODES:
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid asset mode '{mode}'. Choose one of: {', '.join(sorted(VALID_ASSET_MODES))}.",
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

        pck_path = self.resolve_target_pck(target)
        if pck_path is None or not pck_path.is_file():
            return {
                "ok": False,
                "error_code": "TARGET_PCK_NOT_FOUND",
                "message": f"Could not resolve Godot .pck archive for target '{target}'.",
                "details": {"target": target, "expected_base_pck": str(self.config.base_pck_path)},
            }

        if norm_mode == "check_loc":
            return await self._check_pck_localization(
                exe=exe,
                pck_path=pck_path,
                target=target,
                lang=lang,
                query=query,
                max_files=min(max(1, int(max_results)), 100),
                timeout_s=timeout_s,
            )

        cmd = [str(exe), "--pck", str(pck_path)]
        if norm_mode == "list":
            cmd.append("pck-list")
            if query.strip():
                cmd.append(query.strip())
            cmd.append(str(max(1, min(int(max_results), 2000))))
        elif norm_mode == "search":
            if not query.strip():
                return {"ok": False, "error_code": "INVALID_ARGUMENT", "message": "mode='search' requires non-empty 'query'."}
            cmd.extend(["pck-search", query.strip()])
            if extensions.strip():
                cmd.extend(["--ext", extensions.strip()])
            cmd.append(str(max(1, min(int(max_results), 500))))
        elif norm_mode == "read_text":
            res_path = path.strip() or query.strip()
            if not res_path:
                return {"ok": False, "error_code": "INVALID_ARGUMENT", "message": "mode='read_text' requires 'path' (e.g. 'res://localization/eng/cards.json')."}
            cmd.extend(["pck-read", res_path, str(max(1000, min(int(max_chars), 200000)))])
        elif norm_mode == "localization":
            if not query.strip():
                return {"ok": False, "error_code": "INVALID_ARGUMENT", "message": "mode='localization' requires non-empty 'query'."}
            cmd.extend(["pck-loc", query.strip()])
            if lang.strip():
                cmd.extend(["--lang", lang.strip()])
            cmd.append(str(max(1, min(int(max_results), 500))))

        try:
            rc, stdout_text, stderr_text, elapsed_ms = await self._run_exe(cmd, timeout_s=timeout_s)
        except asyncio.TimeoutError:
            return {"ok": False, "error_code": "INSPECTOR_TIMEOUT", "message": f"Sts2Inspector asset query timed out after {timeout_s:.1f}s."}
        except OSError as exc:
            return {"ok": False, "error_code": "INSPECTOR_EXEC_ERROR", "message": f"Failed to execute Sts2Inspector: {exc}"}

        cap = max(1000, min(int(max_chars), 200000))
        total_chars = len(stdout_text)
        truncated = total_chars > cap
        output = stdout_text[:cap] + ("\n... [truncated]" if truncated else "")

        return {
            "ok": rc == 0,
            "exit_code": rc,
            "mode": norm_mode,
            "target": target,
            "pck_path": str(pck_path),
            "query": query or path,
            "elapsed_ms": elapsed_ms,
            "total_chars": total_chars,
            "truncated": truncated,
            "output": output,
            "stderr": stderr_text or None,
        }

    async def _check_pck_localization(
        self,
        *,
        exe: Path,
        pck_path: Path,
        target: str,
        lang: str,
        query: str,
        max_files: int,
        timeout_s: float,
    ) -> dict[str, Any]:
        """Offline validation of localization JSON files stored inside a .pck archive."""
        cleaned_query = query.strip()
        cleaned_lang = lang.strip()
        if cleaned_query:
            pattern = cleaned_query
        elif cleaned_lang.lower() in {"", "*", "all"}:
            pattern = "localization/"
        else:
            pattern = f"localization/{cleaned_lang}/"

        list_cmd = [str(exe), "--pck", str(pck_path), "pck-list", pattern, "--max", "10000", "--json"]
        try:
            rc, list_out, list_err, elapsed_ms = await self._run_exe(list_cmd, timeout_s=timeout_s)
        except asyncio.TimeoutError:
            return {"ok": False, "error_code": "INSPECTOR_TIMEOUT", "message": "Timed out listing .pck localization files."}
        except OSError as exc:
            return {"ok": False, "error_code": "INSPECTOR_EXEC_ERROR", "message": f"Failed to execute Sts2Inspector: {exc}"}

        if rc != 0:
            return {
                "ok": False,
                "error_code": "PCK_READ_ERROR",
                "message": list_err or list_out.strip() or "Failed to list .pck entries.",
                "pck_path": str(pck_path),
            }

        json_paths: list[str] = []
        try:
            parsed_list = json.loads(list_out)
            if isinstance(parsed_list, dict) and isinstance(parsed_list.get("entries"), list):
                for entry in parsed_list["entries"]:
                    if isinstance(entry, dict):
                        ep = str(entry.get("path", "")).strip()
                        if ep.lower().endswith(".json"):
                            json_paths.append(ep)
        except ValueError:
            for line in list_out.splitlines():
                for token in line.split():
                    if token.lower().endswith(".json") and (token.startswith("res://") or "/" in token):
                        json_paths.append(token.rstrip(",;"))
                        break

        issues: list[dict[str, Any]] = []
        checked_keys = 0
        checked_files = 0

        for res_path in json_paths[:max_files]:
            read_cmd = [str(exe), "--pck", str(pck_path), "pck-read", res_path, "500000"]
            try:
                r_rc, content, r_err, r_ms = await self._run_exe(read_cmd, timeout_s=timeout_s)
                elapsed_ms += r_ms
            except asyncio.TimeoutError:
                issues.append({"file": res_path, "key": None, "issue_type": "timeout", "message": "Timed out reading file"})
                continue
            except OSError as exc:
                issues.append({"file": res_path, "key": None, "issue_type": "exec_error", "message": str(exc)})
                continue

            checked_files += 1
            if r_rc != 0:
                issues.append({"file": res_path, "key": None, "issue_type": "read_error", "message": r_err or "Failed to read file"})
                continue

            if "\n... [truncated;" in content or content.startswith("... [truncated;") or content.rstrip().endswith("... [truncated]"):
                issues.append(
                    {
                        "file": res_path,
                        "key": None,
                        "issue_type": "file_too_large",
                        "message": "Localization file exceeded 500,000-char pck-read cap and was truncated.",
                    }
                )
                continue

            try:
                parsed = json.loads(content)
            except json.JSONDecodeError as exc:
                issues.append({"file": res_path, "key": None, "issue_type": "invalid_json", "message": str(exc)})
                continue

            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    checked_keys += 1
                    if isinstance(v, str):
                        if not v.strip():
                            issues.append({"file": res_path, "key": k, "issue_type": "empty_text", "message": "Empty localization string"})
                        else:
                            brace_err = _check_balanced_braces(v)
                            if brace_err:
                                issues.append({"file": res_path, "key": k, "issue_type": "format_error", "message": brace_err, "value": v[:160]})

        return {
            "ok": True,
            "mode": "check_loc",
            "target": target,
            "pck_path": str(pck_path),
            "lang": lang,
            "healthy": len(issues) == 0 and checked_files > 0,
            "checked_files": checked_files,
            "checked_keys": checked_keys,
            "issue_count": len(issues),
            "issues": issues[:200],
            "elapsed_ms": elapsed_ms,
        }
