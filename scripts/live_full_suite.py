r"""Comprehensive end-to-end live integration test suite for STS2 MCP Server v0.4.0 + C# Bridge (Protocol v1.3).

Connects to the REAL `sts2-mcp.exe` server over MCP stdio (`mcp.client.stdio`) and
exercises EVERY v0.4.0 MCP tool (13 tools + ToolAnnotations + structuredContent),
all 8 resources, all 4 prompts, CLI `doctor --json` / `init-config` / `setup --dry-run`,
offline `sts2_assets` (`list`/`localization`/`read_text`/`audit`) & `sts2_inspect_code`
(`find`/`members`/`decompile`/`callgraph`/`api_check`/`diff`), compact+diff state,
`sts2_events`, `sts2_scene` (`clickable_only` + `ref` + `click` + `perf` + Spine animation
switch), full + node-cropped + clickable-annotated focusless screenshots, `wait_for`,
`pause_tree` + `step_frames`, `coop_status`, `sts2_test_flow(flow="run_scenarios")`,
`/mod/diagnose` Harmony patches, co-op `run.players[]`, Defect orbs, Necrobinder Osty,
isolated snapshots, and `game_over` recovery against live Slay the Spire 2 without touching
real saves (`should_save: false`).

Usage (PowerShell, from repository root):
    .\server\.venv\Scripts\python.exe .\scripts\live_full_suite.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shutil
import struct
import sys
import traceback
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ImageContent, TextContent

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MCP_EXE = REPO_ROOT / "server" / ".venv" / "Scripts" / "sts2-mcp.exe"
DEFAULT_SHOT_DIR = REPO_ROOT / "screenshots" / "live_full_suite"

EXPECTED_TOOLS = {
    "sts2_process",
    "sts2_logs",
    "sts2_state",
    "sts2_act",
    "sts2_debug",
    "sts2_catalog",
    "sts2_scene",
    "sts2_screenshot",
    "sts2_test_flow",
    "sts2_snapshot",
    "sts2_inspect_code",
    "sts2_events",
    "sts2_assets",
}

EXPECTED_READ_ONLY_TOOLS = {
    "sts2_logs",
    "sts2_state",
    "sts2_catalog",
    "sts2_screenshot",
    "sts2_inspect_code",
    "sts2_events",
    "sts2_assets",
}

EXPECTED_STATIC_RESOURCES = {
    "sts2://health",
    "sts2://state",
    "sts2://logs/errors",
    "sts2://events",
    "sts2://perf",
    "sts2://docs/protocol",
    "sts2://docs/api-notes",
}

EXPECTED_RESOURCE_TEMPLATES = {
    "sts2://catalog/{kind}",
}

EXPECTED_PROMPTS = {
    "test_character_mod",
    "diagnose_mod_crash",
    "play_sts2_run",
    "migrate_mod_after_game_update",
}

_BRIDGE_ERROR_TOKENS = (
    "sts2mcpbridge",
    "httpbridgeserver",
    "actionexecutor",
    "devconsolebridge",
    "sceneinspector",
    "statereader",
    "snapshotmanager",
    "moddiagnostics",
    "eventrecorder",
    "perfmonitor",
    "bridgeruntimenode",
)


class SuiteFailure(RuntimeError):
    """Raised when a live full suite assertion fails."""


def log_step(step: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{step}] {msg}", flush=True)


def parse_tool_json(result: Any, tool_name: str) -> dict[str, Any]:
    if getattr(result, "is_error", False):
        raise SuiteFailure(f"MCP tool '{tool_name}' returned isError=True: {result.content}")
    for block in result.content:
        if isinstance(block, TextContent):
            try:
                return json.loads(block.text)
            except json.JSONDecodeError as exc:
                raise SuiteFailure(
                    f"Tool '{tool_name}' returned non-JSON text: {block.text[:400]!r}"
                ) from exc
    raise SuiteFailure(f"Tool '{tool_name}' returned no TextContent block: {result.content}")


async def call_json(
    session: ClientSession,
    name: str,
    args: dict[str, Any],
    *,
    require_structured: bool = False,
) -> dict[str, Any]:
    res = await session.call_tool(name, args)
    payload = parse_tool_json(res, name)
    if require_structured:
        sc = getattr(res, "structured_content", None)
        if sc is None:
            sc = getattr(res, "structuredContent", None)
        if not isinstance(sc, dict) or "ok" not in sc:
            raise SuiteFailure(f"Tool '{name}' did not return expected MCP structuredContent dict: {sc!r}")
    return payload


def _annotation_flag(ann: Any, snake: str, camel: str) -> Any:
    if ann is None:
        return None
    val = getattr(ann, snake, None)
    if val is None:
        val = getattr(ann, camel, None)
    return val


async def run_cli_subcommand(mcp_exe: Path, cli_args: list[str], *, timeout_s: float = 20.0) -> tuple[int, str, str]:
    if mcp_exe.is_file():
        cmd = [str(mcp_exe), *cli_args]
    else:
        cmd = [sys.executable, "-m", "sts2_mcp", *cli_args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def verify_png_non_blank(path: Path) -> dict[str, Any]:
    """Pure-stdlib PNG validator: checks header, IHDR dims, and pixel diversity."""
    if not path.is_file():
        raise SuiteFailure(f"PNG file does not exist: {path}")
    raw = path.read_bytes()
    if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise SuiteFailure(f"Invalid PNG signature in {path} (bytes={len(raw)})")

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []
    while pos + 8 <= len(raw):
        chunk_len, chunk_type = struct.unpack(">I4s", raw[pos : pos + 8])
        pos += 8
        chunk_data = raw[pos : pos + chunk_len]
        pos += chunk_len + 4
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _c, _f, _i = struct.unpack(">IIBBBBB", chunk_data[:13])
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise SuiteFailure(f"Invalid PNG dimensions in {path}: {width}x{height}")

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    decompressed = zlib.decompress(b"".join(idat_chunks))
    if channels is None or bit_depth != 8:
        uniq = len(set(decompressed[:: max(1, len(decompressed) // 2048)]))
        if uniq <= 2:
            raise SuiteFailure(f"PNG {path} appears blank/uniform (unique={uniq})")
        return {"width": width, "height": height, "bytes": len(raw), "unique_rgb_samples": uniq}

    stride = width * channels
    expected_len = height * (stride + 1)
    if len(decompressed) < expected_len:
        raise SuiteFailure(f"Truncated PNG {path}: {len(decompressed)} < {expected_len}")

    bpp = channels
    prev_row = bytearray(stride)
    sampled: set[tuple[int, ...]] = set()
    non_zero = 0
    total_sampled = 0
    row_step = max(1, height // 48)
    col_step = max(1, width // 48)

    for y in range(height):
        off = y * (stride + 1)
        filt = decompressed[off]
        row = bytearray(decompressed[off + 1 : off + 1 + stride])
        if filt == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filt == 2:
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filt == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                c = prev_row[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF

        if y % row_step == 0:
            for x in range(0, width, col_step):
                px_off = x * bpp
                px = tuple(row[px_off : px_off + min(3, bpp)])
                sampled.add(px)
                total_sampled += 1
                if any(v > 4 for v in px):
                    non_zero += 1
        prev_row = row

    if len(sampled) < 4 or non_zero == 0:
        raise SuiteFailure(
            f"PNG {path} appears blank/uniform ({width}x{height}, unique_rgb={len(sampled)}, non_black={non_zero}/{total_sampled})"
        )

    return {
        "width": width,
        "height": height,
        "bytes": len(raw),
        "unique_rgb_samples": len(sampled),
        "non_black_ratio": round(non_zero / max(1, total_sampled), 3),
    }


def collect_nodes(tree: dict[str, Any] | None, predicate: Any) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if not isinstance(tree, dict):
        return hits
    if predicate(tree):
        hits.append(tree)
    for child in tree.get("children") or []:
        hits.extend(collect_nodes(child, predicate))
    return hits


def read_resource_text(read_result: Any, uri: str) -> str:
    contents = getattr(read_result, "contents", None) or []
    if not contents:
        raise SuiteFailure(f"read_resource({uri}) returned empty contents")
    text = getattr(contents[0], "text", None)
    if text is None:
        raise SuiteFailure(f"read_resource({uri}) returned non-text content: {contents[0]}")
    return str(text)


_TRANSIENT_CHOICE_OVERLAYS = {
    "hand_select",
    "card_select",
    "card_choice",
    "card_reward",
    "rewards",
    "dialogue",
    "modal",
}


async def resolve_any_choice_overlay(session: ClientSession, state: dict[str, Any], max_steps: int = 5) -> dict[str, Any]:
    """Helper to clear transient modal/choice overlays without leaving room screens (shop/rest/treasure/event)."""
    cur = state
    for _ in range(max_steps):
        ov = cur.get("overlay") or {}
        ov_type = ov.get("type")
        if not ov_type or ov_type not in _TRANSIENT_CHOICE_OVERLAYS:
            break
        opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
        if ov_type in ("hand_select", "card_select", "card_choice"):
            if opts:
                min_sel = max(1, int(ov.get("min_select") or 1))
                pick = [int(o["index"]) for o in opts[:min_sel]]
                r = await call_json(session, "sts2_act", {"action": "choose_cards", "params": {"indices": pick, "confirm": True}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                cur = (r.get("data") or {}).get("state") or (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                continue
        if ov_type == "card_reward":
            if ov.get("can_skip"):
                r = await call_json(session, "sts2_act", {"action": "skip", "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"})
                cur = (r.get("data") or {}).get("state") or (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                continue
            if opts:
                r = await call_json(session, "sts2_act", {"action": "choose_cards", "params": {"indices": [int(opts[0]["index"])], "confirm": True}, "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"})
                cur = (r.get("data") or {}).get("state") or (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                continue
        if ov.get("can_proceed"):
            r = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"})
            cur = (r.get("data") or {}).get("state") or (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
            continue
        break
    return cur


async def run_full_suite(args: argparse.Namespace) -> int:
    mcp_exe = Path(args.sts2_mcp_exe)
    if mcp_exe.is_file():
        server_params = StdioServerParameters(command=str(mcp_exe), args=["--log-level", "WARNING"])
    else:
        server_params = StdioServerParameters(command=sys.executable, args=["-m", "sts2_mcp", "--log-level", "WARNING"])

    shot_dir = Path(args.screenshot_dir).resolve()
    shot_dir.mkdir(parents=True, exist_ok=True)

    launched_by_script = False
    launched_pid: int | None = None
    timescale_changed = False
    tree_paused = False
    snapshot_name = "live_suite_cp_01"
    snapshot_created = False
    summary: dict[str, Any] = {"sections": {}}

    log_step("INIT", f"Connecting to real MCP server via stdio: {server_params.command} {' '.join(server_params.args)}")

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            try:
                # ==========================================================
                # PHASE A: MCP Protocol Surface (13 Tools + Annotations + structuredContent, 8 Resources, 4 Prompts, CLI)
                # ==========================================================
                init_res = await session.initialize()
                srv_info = getattr(init_res, "server_info", None) or getattr(init_res, "serverInfo", None)
                srv_name = getattr(srv_info, "name", "unknown")
                srv_ver = getattr(srv_info, "version", "unknown")
                log_step("MCP", f"Connected to {srv_name} v{srv_ver}")

                tools_res = await session.list_tools()
                tools_by_name = {t.name: t for t in tools_res.tools}
                tool_names = set(tools_by_name)
                if tool_names != EXPECTED_TOOLS:
                    missing = sorted(EXPECTED_TOOLS - tool_names)
                    extra = sorted(tool_names - EXPECTED_TOOLS)
                    if missing:
                        raise SuiteFailure(f"Missing expected MCP tools: {missing} (got {sorted(tool_names)})")
                    log_step("MCP", f"Note: extra tools present: {extra}")

                # Verify ToolAnnotations on all 13 tools
                for tname in EXPECTED_TOOLS:
                    ann = getattr(tools_by_name[tname], "annotations", None)
                    if ann is None:
                        raise SuiteFailure(f"Tool '{tname}' missing MCP ToolAnnotations!")
                    ro = _annotation_flag(ann, "read_only_hint", "readOnlyHint")
                    destr = _annotation_flag(ann, "destructive_hint", "destructiveHint")
                    if tname in EXPECTED_READ_ONLY_TOOLS:
                        if ro is not True or destr is not False:
                            raise SuiteFailure(
                                f"Read-only tool '{tname}' has unexpected annotations: read_only={ro}, destructive={destr}"
                            )
                    else:
                        if ro is not False:
                            raise SuiteFailure(f"Stateful tool '{tname}' expected read_only_hint=False, got {ro}")
                log_step("MCP", f"Verified all {len(EXPECTED_TOOLS)} tools + ToolAnnotations: {sorted(tool_names)}")

                res_list = await session.list_resources()
                static_uris = {str(r.uri) for r in res_list.resources}
                missing_static = EXPECTED_STATIC_RESOURCES - static_uris
                if missing_static:
                    raise SuiteFailure(f"Missing static MCP resources: {sorted(missing_static)} (got {sorted(static_uris)})")

                tpl_list = await session.list_resource_templates()
                tpl_uris = {
                    str(getattr(t, "uri_template", None) or getattr(t, "uriTemplate", ""))
                    for t in tpl_list.resource_templates
                }
                missing_tpl = EXPECTED_RESOURCE_TEMPLATES - tpl_uris
                if missing_tpl:
                    raise SuiteFailure(f"Missing MCP resource templates: {sorted(missing_tpl)} (got {sorted(tpl_uris)})")
                log_step("MCP", f"Verified all 8 MCP resources ({len(static_uris)} static + {len(tpl_uris)} template)")

                prompts_res = await session.list_prompts()
                prompt_names = {p.name for p in prompts_res.prompts}
                missing_prompts = EXPECTED_PROMPTS - prompt_names
                if missing_prompts:
                    raise SuiteFailure(f"Missing expected MCP prompts: {sorted(missing_prompts)} (got {sorted(prompt_names)})")
                log_step("MCP", f"Verified all {len(EXPECTED_PROMPTS)} MCP prompts: {sorted(prompt_names)}")

                # Verify offline doc resources & all 4 prompts
                proto_text = read_resource_text(await session.read_resource("sts2://docs/protocol"), "sts2://docs/protocol")
                if "1.3" not in proto_text or "Protocol Version" not in proto_text:
                    raise SuiteFailure("sts2://docs/protocol did not contain v1.3 Protocol Version header!")
                api_notes_text = read_resource_text(await session.read_resource("sts2://docs/api-notes"), "sts2://docs/api-notes")
                if "ModelDb" not in api_notes_text or "RunManager" not in api_notes_text:
                    raise SuiteFailure("sts2://docs/api-notes did not contain expected STS2 API notes!")

                p_mod = await session.get_prompt("test_character_mod", {"mod_id": "SampleMod"})
                p_crash = await session.get_prompt("diagnose_mod_crash", {"mod_id": "SampleMod", "symptom": "test"})
                p_play = await session.get_prompt("play_sts2_run", {"character_id": "DEFECT"})
                p_mig = await session.get_prompt("migrate_mod_after_game_update", {"mod_id": "SampleMod", "game_version": "0.111.1"})
                if "SampleMod" not in p_mod.messages[0].content.text:
                    raise SuiteFailure("Prompt test_character_mod missing mod_id text")
                if "sts2_inspect_code" not in p_crash.messages[0].content.text:
                    raise SuiteFailure("Prompt diagnose_mod_crash missing sts2_inspect_code guidance")
                if "DEFECT" not in p_play.messages[0].content.text:
                    raise SuiteFailure("Prompt play_sts2_run missing character_id")
                if "api_check" not in p_mig.messages[0].content.text:
                    raise SuiteFailure("Prompt migrate_mod_after_game_update missing api_check guidance")
                log_step("MCP", "Verified read_resource (docs) & get_prompt for all 4 prompts")

                # Verify CLI `sts2-mcp doctor --json` and `sts2-mcp init-config`
                doc_rc, doc_out, doc_err = await run_cli_subcommand(mcp_exe, ["doctor", "--json"])
                if doc_rc != 0:
                    raise SuiteFailure(f"sts2-mcp doctor --json exited {doc_rc}: stdout={doc_out[:300]} stderr={doc_err[:300]}")
                doc_json = json.loads(doc_out)
                if not doc_json.get("ok") or not doc_json.get("checks"):
                    raise SuiteFailure(f"sts2-mcp doctor --json reported failure: {doc_json}")

                ic_rc, ic_out, ic_err = await run_cli_subcommand(mcp_exe, ["init-config", "--client", "vscode", "--transport", "stdio"])
                if ic_rc != 0:
                    raise SuiteFailure(f"sts2-mcp init-config exited {ic_rc}: stderr={ic_err[:300]}")
                ic_json = json.loads(ic_out)
                if not isinstance(ic_json, dict) or not ic_json:
                    raise SuiteFailure(f"sts2-mcp init-config returned unexpected JSON: {ic_out[:200]}")

                ic_http_rc, ic_http_out, _ = await run_cli_subcommand(
                    mcp_exe, ["init-config", "--client", "claude-desktop", "--transport", "streamable-http"]
                )
                if ic_http_rc != 0 or not isinstance(json.loads(ic_http_out), dict):
                    raise SuiteFailure("sts2-mcp init-config (streamable-http) failed!")

                setup_rc, setup_out, setup_err = await run_cli_subcommand(
                    mcp_exe, ["setup", "--dry-run", "--json"]
                )
                if setup_rc != 0:
                    raise SuiteFailure(f"sts2-mcp setup --dry-run --json exited {setup_rc}: stdout={setup_out[:300]} stderr={setup_err[:300]}")
                setup_json = json.loads(setup_out)
                if not setup_json.get("ok") or not setup_json.get("dry_run"):
                    raise SuiteFailure(f"sts2-mcp setup --dry-run --json returned unexpected payload: {setup_json}")
                log_step(
                    "CLI",
                    f"Verified `sts2-mcp doctor --json` (ok=True, checks={len(doc_json['checks'])}), `init-config` (stdio + streamable-http), and `setup --dry-run --json`",
                )
                summary["sections"]["mcp_surface_and_cli"] = {
                    "tools": len(tool_names),
                    "resources": len(static_uris) + len(tpl_uris),
                    "prompts": len(prompt_names),
                    "doctor_checks": len(doc_json["checks"]),
                }

                # ==========================================================
                # PHASE B: Offline Code & PCK Asset Inspection (`sts2_inspect_code` & `sts2_assets`)
                # ==========================================================
                find_env = await call_json(
                    session,
                    "sts2_inspect_code",
                    {"mode": "find", "query": "RunManager", "target": "sts2", "max_results": 30},
                    require_structured=True,
                )
                if not find_env.get("ok") or "RunManager" not in (find_env["data"].get("output") or ""):
                    raise SuiteFailure(f"sts2_inspect_code(find) failed: {find_env}")

                members_env = await call_json(
                    session,
                    "sts2_inspect_code",
                    {"mode": "members", "query": "MegaCrit.Sts2.Core.Runs.RunManager", "target": "sts2"},
                    require_structured=True,
                )
                if not members_env.get("ok") or "ToSave" not in (members_env["data"].get("output") or ""):
                    raise SuiteFailure(f"sts2_inspect_code(members) failed: {members_env}")

                decompile_env = await call_json(
                    session,
                    "sts2_inspect_code",
                    {"mode": "decompile", "query": "MegaCrit.Sts2.Core.Debug.DebugSettings", "target": "sts2"},
                    require_structured=True,
                )
                if not decompile_env.get("ok") or "STS2_DEV_WINDOWED" not in (decompile_env["data"].get("output") or ""):
                    raise SuiteFailure(f"sts2_inspect_code(decompile) failed: {decompile_env}")

                cg_env = await call_json(
                    session,
                    "sts2_inspect_code",
                    {
                        "mode": "callgraph",
                        "query": "MegaCrit.Sts2.Core.Combat.CombatManager::SetUpCombat",
                        "target": "sts2",
                        "direction": "both",
                        "depth": 1,
                        "max_results": 50,
                    },
                    require_structured=True,
                )
                if not cg_env.get("ok") or not (cg_env["data"].get("output") or "").strip():
                    raise SuiteFailure(f"sts2_inspect_code(callgraph) failed: {cg_env}")

                api_env = await call_json(
                    session,
                    "sts2_inspect_code",
                    {"mode": "api_check", "target": "Sts2McpBridge"},
                    require_structured=True,
                )
                api_rep = (api_env.get("data") or {}).get("report") or {}
                if not api_env.get("ok") or api_rep.get("compatible") is not True or int(api_rep.get("checked_refs_count") or 0) <= 0:
                    raise SuiteFailure(f"sts2_inspect_code(api_check on Sts2McpBridge) failed: {api_env}")

                diff_env = await call_json(
                    session,
                    "sts2_inspect_code",
                    {"mode": "diff", "target": "sts2", "compare_to": "sts2", "max_results": 20},
                    require_structured=True,
                )
                diff_rep = (diff_env.get("data") or {}).get("report") or {}
                diff_sum = diff_rep.get("summary") or {}
                if not diff_env.get("ok") or int(diff_sum.get("breaking_count", -1)) != 0 or int(diff_sum.get("types_new", 0)) <= 0:
                    raise SuiteFailure(f"sts2_inspect_code(diff self-check on sts2) failed: {diff_env}")
                log_step(
                    "INSPECT_CODE",
                    f"Verified offline sts2_inspect_code (find, members, decompile, callgraph, api_check refs={api_rep.get('checked_refs_count')}, "
                    f"diff self-check types={diff_sum.get('types_new')}, breaking=0)",
                )

                # Offline Godot .pck asset & localization inspection via sts2_assets
                pck_list_env = await call_json(
                    session,
                    "sts2_assets",
                    {"mode": "list", "target": "sts2", "query": "localization/eng", "max_results": 20},
                    require_structured=True,
                )
                if not pck_list_env.get("ok") or ".json" not in (pck_list_env["data"].get("output") or ""):
                    raise SuiteFailure(f"sts2_assets(list) failed: {pck_list_env}")

                pck_loc_env = await call_json(
                    session,
                    "sts2_assets",
                    {"mode": "localization", "target": "sts2", "query": "STRIKE", "lang": "eng", "max_results": 10},
                    require_structured=True,
                )
                if not pck_loc_env.get("ok") or not (pck_loc_env["data"].get("output") or "").strip():
                    raise SuiteFailure(f"sts2_assets(localization) failed: {pck_loc_env}")

                first_json_path = next(
                    (
                        tok.rstrip(",;")
                        for line in (pck_list_env["data"].get("output") or "").splitlines()
                        for tok in line.split()
                        if tok.lower().endswith(".json") and ("/" in tok or tok.startswith("res://"))
                    ),
                    "res://localization/eng/cards.json",
                )
                pck_read_env = await call_json(
                    session,
                    "sts2_assets",
                    {"mode": "read_text", "target": "sts2", "path": first_json_path, "max_chars": 4000},
                    require_structured=True,
                )
                if not pck_read_env.get("ok") or "{" not in (pck_read_env["data"].get("output") or ""):
                    raise SuiteFailure(f"sts2_assets(read_text {first_json_path}) failed: {pck_read_env}")

                pck_audit_env = await call_json(
                    session,
                    "sts2_assets",
                    {"mode": "audit", "target": "sts2", "lang": "eng", "max_results": 20},
                    require_structured=True,
                )
                pck_audit_rep = (pck_audit_env.get("data") or {}).get("report") or {}
                if not pck_audit_env.get("ok") or pck_audit_rep.get("healthy") is not True:
                    raise SuiteFailure(f"sts2_assets(audit on sts2) failed: {pck_audit_env}")
                log_step(
                    "ASSETS_PCK",
                    f"Verified offline sts2_assets (list, localization, read_text={first_json_path}, "
                    f"audit healthy=True entries={pck_audit_rep.get('total_entries')}) + structuredContent",
                )
                summary["sections"]["offline_inspect_and_assets"] = {
                    "api_check_refs": api_rep.get("checked_refs_count"),
                    "diff_types_checked": diff_sum.get("types_new"),
                    "pck_read_sample": first_json_path,
                    "pck_audit_entries": pck_audit_rep.get("total_entries"),
                }

                # ==========================================================
                # PHASE C: Process Launch, Logs, Catalog, /mod/diagnose & Live Resources
                # ==========================================================
                status_env = await call_json(session, "sts2_process", {"operation": "status"})
                if not status_env.get("ok"):
                    raise SuiteFailure(f"sts2_process(status) failed: {status_env}")
                proc_info = status_env["data"]["process"]
                was_running = bool(proc_info["running"])
                if not proc_info["game_exe_exists"]:
                    raise SuiteFailure(f"SlayTheSpire2.exe not found: {proc_info['game_exe']}")
                if not proc_info["bridge_mod_deployed"]:
                    raise SuiteFailure("Sts2McpBridge.dll is not deployed!")

                settings_path = Path(proc_info["settings_path"])
                if settings_path.is_file():
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    bak = settings_path.with_name(f"{settings_path.name}.fullsuite_bak.{stamp}")
                    shutil.copy2(settings_path, bak)
                    log_step("SAFETY", f"Backed up settings.save -> {bak}")

                en_env = await call_json(
                    session,
                    "sts2_process",
                    {"operation": "ensure_mod_enabled", "mod_id": "Sts2McpBridge", "source": "mods_directory", "enabled": True, "backup": False},
                )
                if not en_env.get("ok"):
                    raise SuiteFailure(f"ensure_mod_enabled(Sts2McpBridge) failed: {en_env}")

                if was_running and status_env["data"].get("bridge_healthy"):
                    health_data = status_env["data"]["bridge_health"]
                    log_step("PROCESS", f"Reusing healthy live STS2 bridge PID={health_data.get('pid')} (proto={health_data.get('protocol_version')})")
                elif was_running:
                    raise SuiteFailure("SlayTheSpire2.exe is running without reachable Sts2McpBridge. Close/restart it first.")
                else:
                    log_step("PROCESS", f"Launching SlayTheSpire2.exe (renderer={args.renderer}, timeout={args.launch_timeout}s)...")
                    launch_env = await call_json(
                        session,
                        "sts2_process",
                        {
                            "operation": "launch",
                            "renderer": args.renderer,
                            "windowed": True,
                            "skip_intro": True,
                            "width": 1280,
                            "height": 720,
                            "wait_ready": True,
                            "timeout_s": args.launch_timeout,
                        },
                    )
                    if not launch_env.get("ok"):
                        ld = ((launch_env.get("error") or {}).get("details") or {}).get("launch") or {}
                        if ld.get("pid") and not ld.get("already_running"):
                            launched_by_script = True
                            launched_pid = int(ld["pid"])
                        raise SuiteFailure(f"sts2_process(launch) failed: {launch_env}")
                    launched_by_script = not bool(launch_env["data"]["launch"].get("already_running"))
                    if launched_by_script and launch_env["data"]["launch"].get("pid"):
                        launched_pid = int(launch_env["data"]["launch"]["pid"])
                    health_data = launch_env["data"]["bridge_health"]
                    log_step(
                        "PROCESS",
                        f"Launched PID={launch_env['data']['launch']['pid']} | version={health_data.get('game_version')} | "
                        f"protocol={health_data.get('protocol_version')} | mods={health_data.get('loaded_mods')}",
                    )

                loaded_mods = health_data.get("loaded_mods") or []
                if "Sts2McpBridge" not in loaded_mods:
                    raise SuiteFailure(f"Sts2McpBridge missing from loaded_mods: {loaded_mods}")
                if args.mod and args.mod not in loaded_mods:
                    raise SuiteFailure(f"Requested mod '{args.mod}' missing from loaded_mods: {loaded_mods}")

                # Check all 6 live MCP resources (incl. v0.3.0 sts2://events and sts2://perf)
                h_res_json = json.loads(read_resource_text(await session.read_resource("sts2://health"), "sts2://health"))
                s_res_json = json.loads(read_resource_text(await session.read_resource("sts2://state"), "sts2://state"))
                e_res_json = json.loads(read_resource_text(await session.read_resource("sts2://logs/errors"), "sts2://logs/errors"))
                ev_res_json = json.loads(read_resource_text(await session.read_resource("sts2://events"), "sts2://events"))
                pf_res_json = json.loads(read_resource_text(await session.read_resource("sts2://perf"), "sts2://perf"))
                c_res_json = json.loads(read_resource_text(await session.read_resource("sts2://catalog/mods"), "sts2://catalog/mods"))
                if not (
                    h_res_json.get("ok")
                    and s_res_json.get("ok")
                    and e_res_json.get("ok")
                    and ev_res_json.get("ok")
                    and pf_res_json.get("ok")
                    and c_res_json.get("ok")
                ):
                    raise SuiteFailure("One or more live MCP resources failed!")
                log_step("RESOURCES", "Verified all 6 live read_resource URIs (health, state, logs/errors, events, perf, catalog/mods)")

                # Logs baseline
                logs_env = await call_json(session, "sts2_logs", {"source": "both", "limit": 200})
                if not logs_env.get("ok") or not logs_env["data"].get("bridge"):
                    raise SuiteFailure(f"sts2_logs failed: {logs_env}")
                baseline_seq = int(logs_env["data"]["bridge"].get("latest_seq", 0))
                boot_bridge_errs = [
                    e
                    for e in logs_env["data"]["bridge"].get("entries", [])
                    if e.get("level") in ("error", "exception")
                    and any(t in f"{e.get('category','')} {e.get('message','')}".lower() for t in _BRIDGE_ERROR_TOKENS)
                ]
                if boot_bridge_errs:
                    raise SuiteFailure(f"Bridge startup errors detected: {boot_bridge_errs}")
                log_step("LOGS", f"Baseline seq={baseline_seq}, bridge_boot_errors=0")

                # Catalog discovery
                chars_cat = await call_json(session, "sts2_catalog", {"kind": "characters", "limit": 100})
                all_chars = chars_cat["data"]["items"]
                if not all_chars:
                    raise SuiteFailure("No characters returned from catalog(characters)")

                target_char = None
                if args.character:
                    q = args.character.strip().lower()
                    target_char = next(
                        (
                            c
                            for c in all_chars
                            if q in f"{c.get('id','')} {c.get('entry','')} {c.get('name','')} {c.get('mod_id','')}".lower()
                        ),
                        None,
                    )
                    if not target_char:
                        raise SuiteFailure(f"Requested character '{args.character}' not found in catalog: {[c['id'] for c in all_chars]}")
                elif args.mod:
                    mq = args.mod.strip().lower()
                    target_char = next(
                        (c for c in all_chars if mq in f"{c.get('id','')} {c.get('mod_id','')}".lower()),
                        None,
                    )
                if not target_char:
                    target_char = next(
                        (c for c in all_chars if "ironclad" in f"{c.get('id','')} {c.get('entry','')}".lower()),
                        all_chars[0],
                    )

                cards_all_cat = await call_json(session, "sts2_catalog", {"kind": "cards", "limit": 1000})
                all_cards_by_entry = {str(c.get("entry", "")).upper(): c for c in cards_all_cat["data"]["items"]}

                potions_cat = await call_json(session, "sts2_catalog", {"kind": "potions", "limit": 200})
                all_potions = potions_cat["data"]["items"]
                if not all_potions:
                    raise SuiteFailure("No potions returned from catalog(potions)")

                enc_cat = await call_json(session, "sts2_catalog", {"kind": "encounters", "limit": 200})
                all_encounters = enc_cat["data"]["items"]
                weak_enc = next(
                    (e for e in all_encounters if (e.get("metadata") or {}).get("room_type") == "monster" and (e.get("metadata") or {}).get("is_weak")),
                    next((e for e in all_encounters if (e.get("metadata") or {}).get("room_type") == "monster"), all_encounters[0]),
                )

                # Mod localization & Harmony patch audit via sts2_test_flow(flow="audit_mod_localization")
                audit_params: dict[str, Any] = {"flow": "audit_mod_localization", "ensure_enabled": False}
                if args.mod:
                    audit_params["mod_id"] = args.mod
                audit_env = await call_json(session, "sts2_test_flow", audit_params, require_structured=True)
                if not audit_env.get("ok") or not (audit_env["data"].get("diagnose") or {}).get("mods"):
                    raise SuiteFailure(f"sts2_test_flow(audit_mod_localization) failed: {audit_env}")
                diag_data = audit_env["data"]["diagnose"]
                if not isinstance(diag_data.get("harmony_patches"), list) or not isinstance(diag_data.get("harmony_conflict_count"), int):
                    raise SuiteFailure(f"/mod/diagnose missing v1.2 Harmony audit fields: {diag_data}")
                log_step(
                    "MOD_DIAGNOSE",
                    f"Mod diagnose ({args.mod or 'all'}): healthy={diag_data.get('healthy')} | "
                    f"entities={diag_data.get('summary', {}).get('total_entities_checked')} | "
                    f"loc_issues={diag_data.get('issue_count')} | "
                    f"harmony_patches={len(diag_data.get('harmony_patches', []))} (conflicts={diag_data.get('harmony_conflict_count')})",
                )
                if args.strict_mod_loc and not diag_data.get("healthy"):
                    raise SuiteFailure(f"/mod/diagnose unhealthy: {diag_data}")
                summary["sections"]["launch_catalog_diagnose"] = {
                    "character_id": target_char["id"],
                    "mod_id": args.mod,
                    "diagnose_healthy": diag_data.get("healthy"),
                    "loc_issues": diag_data.get("issue_count"),
                    "harmony_patches": len(diag_data.get("harmony_patches", [])),
                    "harmony_conflicts": diag_data.get("harmony_conflict_count"),
                }

                # Set timescale for snappy test execution
                ts_env = await call_json(session, "sts2_debug", {"mode": "helper", "helper": "set_timescale", "params": {"scale": args.timescale}})
                if not ts_env.get("ok"):
                    raise SuiteFailure(f"set_timescale failed: {ts_env}")
                timescale_changed = True

                # ==========================================================
                # 1. main_menu -> start_run(should_save=false)
                # ==========================================================
                init_state_env = await call_json(session, "sts2_state", {"detail": "standard"})
                init_state = init_state_env["data"]
                if init_state.get("in_run"):
                    await call_json(session, "sts2_act", {"action": "abandon_run", "wait_for_idle": True, "timeout_ms": 15000, "return_state": "summary"})
                    init_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if init_state.get("screen") != "main_menu":
                    raise SuiteFailure(f"Expected screen='main_menu' before start_run, got {init_state.get('screen')}")
                log_step("1_MAIN_MENU", f"Verified main_menu -> starting unsaved run as {target_char['id']}")

                start_env = await call_json(
                    session,
                    "sts2_act",
                    {
                        "action": "start_run",
                        "params": {
                            "character_id": target_char["id"],
                            "seed": args.seed,
                            "ascension": 0,
                            "should_save": False,
                            "force": True,
                        },
                        "wait_for_idle": True,
                        "timeout_ms": 25000,
                        "return_state": "standard",
                    },
                )
                if not start_env.get("ok") or not (start_env["data"].get("state") or {}).get("in_run"):
                    raise SuiteFailure(f"start_run({target_char['id']}) failed: {start_env}")
                cur_state = start_env["data"]["state"]
                # Verify v1.2 additive co-op run.players[] fields
                run_meta = cur_state.get("run") or {}
                players_list = run_meta.get("players")
                if (
                    run_meta.get("is_multiplayer") is not False
                    or run_meta.get("local_player_index") != 0
                    or not isinstance(players_list, list)
                    or len(players_list) < 1
                    or players_list[0].get("is_local") is not True
                ):
                    raise SuiteFailure(f"Expected v1.2 run.players[] singleplayer fields, got run={run_meta}")
                log_step(
                    "1_COOP_PLAYERS",
                    f"Verified run.is_multiplayer=False, local_player_index=0, players={len(players_list)} (local={players_list[0].get('character_id')})",
                )
                summary["sections"]["1_main_menu_start_run"] = "PASS"

                # ==========================================================
                # 2. event / Neow dialogue -> choose_option / proceed
                # ==========================================================
                saw_event_or_dialogue = False
                for _ in range(10):
                    sc = cur_state.get("screen")
                    ov = cur_state.get("overlay") or {}
                    ov_t = ov.get("type")
                    if sc == "map":
                        break
                    if ov_t == "dialogue":
                        saw_event_or_dialogue = True
                        r = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                        if not r.get("ok"):
                            raise SuiteFailure(f"Dialogue proceed failed: {r}")
                        cur_state = r["data"]["state"]
                    elif sc == "event" or ov_t == "event":
                        saw_event_or_dialogue = True
                        opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
                        non_proc = [o for o in opts if not (o.get("metadata") or {}).get("is_proceed")]
                        if non_proc:
                            r = await call_json(
                                session,
                                "sts2_act",
                                {"action": "choose_option", "params": {"index": int(non_proc[0]["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                            )
                        elif ov.get("can_proceed"):
                            r = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                        elif opts:
                            r = await call_json(
                                session,
                                "sts2_act",
                                {"action": "choose_option", "params": {"index": int(opts[0]["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                            )
                        else:
                            break
                        if not r.get("ok"):
                            raise SuiteFailure(f"Event action failed: {r}")
                        cur_state = r["data"]["state"]
                    else:
                        cur_state = await resolve_any_choice_overlay(session, cur_state)
                        if cur_state.get("screen") == sc and (cur_state.get("overlay") or {}).get("type") == ov_t:
                            break
                if not saw_event_or_dialogue:
                    raise SuiteFailure(f"Expected Neow event/dialogue after start_run, saw screen={cur_state.get('screen')}")
                log_step("2_EVENT_NEOW", f"Verified Neow dialogue/event -> now screen={cur_state.get('screen')}")
                summary["sections"]["2_event_neow"] = "PASS"

                # ==========================================================
                # 3. map (detail="full" node graph + open/close + map_move)
                # ==========================================================
                if cur_state.get("screen") != "map":
                    om_env = await call_json(session, "sts2_act", {"action": "open_map", "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"})
                    if om_env.get("ok") and om_env["data"].get("state"):
                        cur_state = om_env["data"]["state"]
                map_full_env = await call_json(session, "sts2_state", {"detail": "full"})
                map_full = map_full_env["data"]
                map_obj = map_full.get("map") or {}
                avail_nodes = map_obj.get("available_nodes") or []
                all_nodes = map_obj.get("nodes") or []
                if map_full.get("screen") != "map" or not avail_nodes or not all_nodes:
                    raise SuiteFailure(
                        f"Expected map screen with available_nodes & full nodes graph, got screen={map_full.get('screen')} "
                        f"avail={len(avail_nodes)} nodes={len(all_nodes)}"
                    )
                # Exercise close_map -> open_map toggle
                cm_env = await call_json(session, "sts2_act", {"action": "close_map", "wait_for_idle": True, "timeout_ms": 8000, "return_state": "summary"})
                if cm_env.get("ok"):
                    om2_env = await call_json(session, "sts2_act", {"action": "open_map", "wait_for_idle": True, "timeout_ms": 8000, "return_state": "standard"})
                    if not om2_env.get("ok") or om2_env["data"]["state"].get("screen") != "map":
                        raise SuiteFailure(f"open_map after close_map failed: {om2_env}")
                monster_node = next((n for n in avail_nodes if n.get("type") == "monster"), avail_nodes[0])
                move_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "map_move", "params": {"index": int(monster_node["index"])}, "wait_for_idle": True, "timeout_ms": 15000, "return_state": "standard"},
                )
                if not move_env.get("ok"):
                    raise SuiteFailure(f"map_move failed: {move_env}")
                cur_state = move_env["data"]["state"]
                log_step("3_MAP", f"Verified full map ({len(all_nodes)} nodes, {len(avail_nodes)} avail) + map_move -> screen={cur_state.get('screen')}")
                summary["sections"]["3_map"] = {"nodes": len(all_nodes), "available": len(avail_nodes)}

                # ==========================================================
                # 4. combat: play_card (self + enemy), potion use+discard, hand_select, end_turn, win_combat
                # ==========================================================
                if not (cur_state.get("in_combat") and cur_state.get("screen") == "combat"):
                    enc_env = await call_json(
                        session,
                        "sts2_debug",
                        {"mode": "helper", "helper": "start_encounter", "params": {"encounter_id": weak_enc["id"]}, "wait_for_idle": True, "timeout_ms": 15000},
                    )
                    if not enc_env.get("ok"):
                        raise SuiteFailure(f"Fallback start_encounter failed: {enc_env}")
                    await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                combat_env = await call_json(session, "sts2_state", {"detail": "full"})
                combat_state = combat_env["data"]
                sv_combat = int(combat_env.get("state_version", 0))
                if combat_state.get("screen") != "combat" or not combat_state.get("in_combat"):
                    raise SuiteFailure(f"Expected active combat, got {combat_state.get('screen')}")
                if not isinstance(combat_state["combat"].get("incoming_damage"), int):
                    raise SuiteFailure(f"Expected integer combat.incoming_damage, got {combat_state['combat'].get('incoming_damage')!r}")

                # Optimistic concurrency guard check
                stale_env = await call_json(session, "sts2_act", {"action": "wait_idle", "expected_state_version": 0, "return_state": "none"})
                if stale_env.get("ok") or (stale_env.get("error") or {}).get("code") != "STATE_VERSION_MISMATCH":
                    raise SuiteFailure(f"Expected STATE_VERSION_MISMATCH, got: {stale_env}")

                # Verify v0.3.0 token-efficient sts2_state(format="compact") & diff=True + structuredContent
                compact_env = await call_json(
                    session,
                    "sts2_state",
                    {"detail": "standard", "format": "compact", "diff": True},
                    require_structured=True,
                )
                compact_data = compact_env.get("data") or {}
                compact_md = compact_data.get("compact") or ""
                if (
                    not compact_env.get("ok")
                    or compact_data.get("format") != "compact"
                    or "screen=combat" not in compact_md
                    or "Hand:" not in compact_md
                    or "Enemies:" not in compact_md
                ):
                    raise SuiteFailure(f"sts2_state(format='compact') invalid: {compact_env}")
                if not isinstance(compact_data.get("state_diff"), dict):
                    raise SuiteFailure(f"sts2_state(diff=True) did not include state_diff: {compact_env}")
                full_json_len = len(json.dumps(combat_state, ensure_ascii=False))
                log_step(
                    "4_COMPACT_DIFF",
                    f"Verified sts2_state(format='compact', diff=True): compact={len(compact_md)} chars vs full_json={full_json_len} chars",
                )

                # Capture /events cursor before combat card actions
                ev_base_env = await call_json(session, "sts2_events", {"since_seq": 0, "limit": 1}, require_structured=True)
                if not ev_base_env.get("ok"):
                    raise SuiteFailure(f"sts2_events baseline failed: {ev_base_env}")
                ev_base_seq = int((ev_base_env["data"] or {}).get("latest_seq") or 0)

                # Prep energy and sturdy enemy HP so all combat sub-tests run smoothly
                await call_json(session, "sts2_debug", {"helper": "set_energy", "params": {"energy": 10}})
                await call_json(session, "sts2_debug", {"helper": "set_hp", "params": {"target": "enemy", "enemy_index": 0, "hp": 300, "max_hp": 300}})
                combat_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]

                # 4a. play_card (self/non-targeted + enemy-targeted)
                legal_plays = [a for a in combat_state.get("legal_actions", []) if a.get("action") == "play_card"]
                self_play = next((a for a in legal_plays if "target_index" not in (a.get("params") or {})), None)
                if self_play:
                    p1 = await call_json(session, "sts2_act", {"action": "play_card", "params": self_play["params"], "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                    if not p1.get("ok"):
                        raise SuiteFailure(f"Self play_card failed: {p1}")
                    combat_state = await resolve_any_choice_overlay(session, p1["data"]["state"])
                enemy_plays = [a for a in combat_state.get("legal_actions", []) if a.get("action") == "play_card" and "target_index" in (a.get("params") or {})]
                if not enemy_plays:
                    await call_json(session, "sts2_debug", {"helper": "spawn_card", "params": {"card_id": "CARD.STRIKE_IRONCLAD", "pile": "hand"}})
                    combat_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                    enemy_plays = [a for a in combat_state.get("legal_actions", []) if a.get("action") == "play_card" and "target_index" in (a.get("params") or {})]
                if not enemy_plays:
                    raise SuiteFailure("No enemy-targeted play_card available in combat!")
                p2 = await call_json(session, "sts2_act", {"action": "play_card", "params": enemy_plays[0]["params"], "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                if not p2.get("ok"):
                    raise SuiteFailure(f"Enemy-targeted play_card failed: {p2}")
                combat_state = await resolve_any_choice_overlay(session, p2["data"]["state"])
                log_step("4A_PLAY_CARD", "Verified self + enemy-targeted play_card")

                # 4b. spawn_potion + use_potion + discard_potion
                potions_by_entry = {str(p.get("entry", "")).upper(): p for p in all_potions}
                use_pot = None
                for pref_pot in ("BLOCK_POTION", "FIRE_POTION", "ENERGY_POTION", "DEXTERITY_POTION", "STRENGTH_POTION"):
                    if pref_pot in potions_by_entry:
                        use_pot = potions_by_entry[pref_pot]
                        break
                if use_pot is None:
                    use_pot = next(
                        (
                            p
                            for p in all_potions
                            if (p.get("metadata") or {}).get("usage") in ("combat_only", "any_time")
                            and (p.get("metadata") or {}).get("target_type") in ("self", "any_enemy", "all_enemies", "none", "any_player")
                            and not p.get("is_modded")
                            and not any(bad in str(p.get("entry", "")).upper() for bad in ("SMOKE", "FAIRY", "ENTROPIC", "SNECKO", "ATTACK_POTION", "SKILL_POTION", "POWER_POTION", "COLORLESS"))
                        ),
                        all_potions[0],
                    )
                sp1 = await call_json(session, "sts2_debug", {"helper": "spawn_potion", "params": {"potion_id": use_pot["id"]}})
                if not sp1.get("ok"):
                    raise SuiteFailure(f"spawn_potion({use_pot['id']}) failed: {sp1}")
                st_pot = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                pot_entry = next((p for p in (st_pot["run"].get("potions") or []) if p.get("id") == use_pot["id"]), None)
                if not pot_entry:
                    raise SuiteFailure(f"Spawned potion {use_pot['id']} not found in run.potions: {st_pot['run'].get('potions')}")
                use_params: dict[str, Any] = {"slot": int(pot_entry["slot"])}
                if pot_entry.get("target_type") == "any_enemy":
                    use_params["target_index"] = 0
                up_env = await call_json(session, "sts2_act", {"action": "use_potion", "params": use_params, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                if not up_env.get("ok"):
                    raise SuiteFailure(f"use_potion failed: {up_env}")
                combat_state = await resolve_any_choice_overlay(session, up_env["data"]["state"])

                sp2 = await call_json(session, "sts2_debug", {"helper": "spawn_potion", "params": {"potion_id": use_pot["id"]}})
                if not sp2.get("ok"):
                    raise SuiteFailure(f"Second spawn_potion failed: {sp2}")
                st_pot2 = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                pot_entry2 = next((p for p in (st_pot2["run"].get("potions") or []) if p.get("id") == use_pot["id"]), None)
                if not pot_entry2:
                    raise SuiteFailure("Second spawned potion not found in run.potions!")
                dp_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "discard_potion", "params": {"slot": int(pot_entry2["slot"])}, "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"},
                )
                if not dp_env.get("ok"):
                    raise SuiteFailure(f"discard_potion failed: {dp_env}")
                remaining_slots = {int(p["slot"]) for p in (dp_env["data"]["state"]["run"].get("potions") or [])}
                if int(pot_entry2["slot"]) in remaining_slots:
                    raise SuiteFailure(f"Potion in slot {pot_entry2['slot']} still present after discard_potion!")
                log_step("4B_POTIONS", f"Verified spawn_potion + use_potion + discard_potion ({use_pot['id']})")

                # 4c. In-combat hand_select!
                # Guarantee >= 2 unupgraded cards in hand + energy before spawning a hand-select card
                await call_json(session, "sts2_debug", {"helper": "set_energy", "params": {"energy": 10}})
                st_hs = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if len(st_hs["combat"]["hand"]) < 2:
                    await call_json(session, "sts2_debug", {"helper": "spawn_card", "params": {"card_id": "CARD.STRIKE_IRONCLAD", "pile": "hand", "count": 2}})

                hs_candidates = [
                    ("SURVIVOR", False),
                    ("BURNING_PACT", False),
                    ("ARMAMENTS", False),
                    ("TRUE_GRIT", True),
                    ("PREPARED", False),
                ]
                chosen_hs_id: str | None = None
                chosen_hs_upg = False
                for entry_key, need_upg in hs_candidates:
                    if entry_key in all_cards_by_entry:
                        chosen_hs_id = all_cards_by_entry[entry_key]["id"]
                        chosen_hs_upg = need_upg
                        break
                if not chosen_hs_id:
                    raise SuiteFailure("Could not find any hand-select test card (SURVIVOR/BURNING_PACT/ARMAMENTS/TRUE_GRIT/PREPARED) in catalog!")

                sp_hs = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "spawn_card", "params": {"card_id": chosen_hs_id, "pile": "hand", "count": 1, "upgraded": chosen_hs_upg}},
                )
                if not sp_hs.get("ok"):
                    raise SuiteFailure(f"spawn_card({chosen_hs_id}) failed: {sp_hs}")
                st_hs = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                hs_card = next((c for c in reversed(st_hs["combat"]["hand"]) if c.get("id") == chosen_hs_id), None)
                if not hs_card:
                    raise SuiteFailure(f"Spawned hand-select card {chosen_hs_id} not in hand!")
                play_hs_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "play_card", "params": {"card_index": int(hs_card["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not play_hs_env.get("ok"):
                    raise SuiteFailure(f"Playing hand-select card {chosen_hs_id} failed: {play_hs_env}")
                hs_state = play_hs_env["data"]["state"]
                hs_ov = hs_state.get("overlay") or {}
                if hs_ov.get("type") != "hand_select":
                    raise SuiteFailure(f"Expected overlay.type=='hand_select' after playing {chosen_hs_id}, got overlay={hs_ov}")
                hs_min = int(hs_ov.get("min_select") or 0)
                hs_max = int(hs_ov.get("max_select") or 0)
                hs_opts = hs_ov.get("options") or []
                if hs_min < 1 or hs_max < hs_min or not hs_opts:
                    raise SuiteFailure(f"Invalid hand_select prefs/options: min={hs_min} max={hs_max} opts={len(hs_opts)}")
                pick_indices = [int(o["index"]) for o in hs_opts[:hs_min]]
                cc_hs = await call_json(
                    session,
                    "sts2_act",
                    {"action": "choose_cards", "params": {"indices": pick_indices, "confirm": True}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not cc_hs.get("ok"):
                    raise SuiteFailure(f"choose_cards on hand_select failed: {cc_hs}")
                after_hs = cc_hs["data"]["state"]
                if (after_hs.get("overlay") or {}).get("type") == "hand_select":
                    raise SuiteFailure(f"hand_select overlay did not close after choose_cards: {after_hs.get('overlay')}")
                log_step(
                    "4C_HAND_SELECT",
                    f"Verified in-combat hand_select via {chosen_hs_id} (min={hs_min}, max={hs_max}, opts={len(hs_opts)}) -> choose_cards confirmed!",
                )

                # Quick check of sts2_test_flow(card_play_matrix) while in combat
                await call_json(session, "sts2_debug", {"helper": "set_hp", "params": {"target": "enemy", "enemy_index": 0, "hp": 500, "max_hp": 500}})
                matrix_params: dict[str, Any] = {
                    "flow": "card_play_matrix",
                    "character_id": target_char["id"],
                    "max_cards": 2,
                    "ensure_enabled": False,
                }
                if args.mod:
                    matrix_params["mod_id"] = args.mod
                else:
                    matrix_params["include_vanilla"] = True
                mat_env = await call_json(session, "sts2_test_flow", matrix_params)
                if not mat_env.get("ok") or not mat_env["data"].get("passed"):
                    raise SuiteFailure(f"sts2_test_flow(card_play_matrix) failed: {mat_env}")
                log_step("4D_CARD_MATRIX", f"Verified sts2_test_flow(card_play_matrix): played={mat_env['data']['played_count']}/{mat_env['data']['total_tested']}")

                # 4e. end_turn -> round advances, then verify sts2_events, clickable_only+ref+click, wait_for, win_combat
                combat_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if not (combat_state.get("in_combat") and combat_state.get("screen") == "combat"):
                    await call_json(session, "sts2_debug", {"helper": "start_encounter", "params": {"encounter_id": weak_enc["id"]}, "wait_for_idle": True, "timeout_ms": 15000})
                    await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                    combat_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                round_before = int(combat_state["combat"]["round"])
                et_env = await call_json(session, "sts2_act", {"action": "end_turn", "wait_for_idle": True, "timeout_ms": 20000, "return_state": "standard"})
                if not et_env.get("ok"):
                    raise SuiteFailure(f"end_turn failed: {et_env}")
                after_et = et_env["data"]["state"]
                if after_et.get("in_combat") and int(after_et["combat"]["round"]) <= round_before:
                    raise SuiteFailure(f"Expected combat round > {round_before} after end_turn, got {after_et['combat']['round']}")
                log_step("4E_END_TURN", f"Verified end_turn (round {round_before} -> {after_et.get('combat', {}).get('round')})")

                # Verify v1.2 sts2_events captured real combat events + run_history
                evs_env = await call_json(
                    session,
                    "sts2_events",
                    {"since_seq": ev_base_seq, "limit": 200, "include_run_history": True},
                    require_structured=True,
                )
                ev_entries = (evs_env.get("data") or {}).get("entries") or []
                ev_kinds = {str(e.get("kind") or "") for e in ev_entries}
                if not evs_env.get("ok") or len(ev_entries) == 0:
                    raise SuiteFailure(f"Expected combat events in sts2_events since {ev_base_seq}, got: {evs_env}")
                log_step("4F_EVENTS", f"Verified sts2_events: {len(ev_entries)} events captured (kinds={sorted(ev_kinds)[:8]})")

                # Verify v1.2 sts2_scene(clickable_only=True) + short `ref` + `mode='click'` + declarative `wait_for`!
                if after_et.get("in_combat") and after_et.get("screen") == "combat":
                    round_now = int(after_et["combat"]["round"])
                    click_scene_env = await call_json(
                        session,
                        "sts2_scene",
                        {
                            "mode": "inspect",
                            "path": "/root",
                            "max_depth": 12,
                            "clickable_only": True,
                            "visible_only": True,
                            "include_props": True,
                            "max_nodes": 500,
                        },
                        require_structured=True,
                    )
                    if not click_scene_env.get("ok"):
                        raise SuiteFailure(f"sts2_scene(clickable_only=True) failed: {click_scene_env}")
                    clickable_nodes = collect_nodes(
                        click_scene_env["data"].get("tree"),
                        lambda n: bool(n.get("ref")) and bool((n.get("props") or {}).get("is_clickable")),
                    )
                    if not clickable_nodes:
                        raise SuiteFailure("sts2_scene(clickable_only=True) found no clickable nodes with short `ref`!")
                    end_turn_node = next(
                        (
                            n
                            for n in clickable_nodes
                            if "endturn" in f"{n.get('name','')} {n.get('csharp_type','')} {n.get('path','')}".lower()
                            and (n.get("props") or {}).get("enabled", True)
                        ),
                        None,
                    )
                    if end_turn_node is not None:
                        click_res = await call_json(
                            session,
                            "sts2_scene",
                            {"mode": "click", "ref": end_turn_node["ref"]},
                            require_structured=True,
                        )
                        if not click_res.get("ok"):
                            raise SuiteFailure(f"sts2_scene(mode='click', ref={end_turn_node['ref']}) failed: {click_res}")
                        wf_round = await call_json(
                            session,
                            "sts2_act",
                            {
                                "action": "wait_for",
                                "params": {"screen": "combat", "round_gte": round_now + 1, "is_idle": True, "timeout_ms": 15000},
                                "return_state": "standard",
                            },
                            require_structured=True,
                        )
                        if not wf_round.get("ok"):
                            raise SuiteFailure(f"sts2_act(wait_for round_gte={round_now + 1}) after scene ref click failed: {wf_round}")
                        after_et = wf_round["data"]["state"]
                        log_step(
                            "4G_SCENE_CLICK_WAIT_FOR",
                            f"Verified sts2_scene(clickable_only={len(clickable_nodes)}) + click(ref={end_turn_node['ref']}) "
                            f"+ wait_for(round_gte={round_now + 1}) -> round={after_et['combat']['round']}",
                        )
                    else:
                        # Fallback: verify click via hover/click on safe map button + wait_for
                        wf_ok = await call_json(
                            session,
                            "sts2_act",
                            {
                                "action": "wait_for",
                                "params": {"screen": "combat", "in_combat": True, "is_idle": True, "timeout_ms": 5000},
                                "return_state": "summary",
                            },
                            require_structured=True,
                        )
                        if not wf_ok.get("ok"):
                            raise SuiteFailure(f"sts2_act(wait_for combat) failed: {wf_ok}")
                        map_btn = next(
                            (n for n in clickable_nodes if "map" in f"{n.get('name','')} {n.get('csharp_type','')}".lower()),
                            None,
                        )
                        if map_btn is not None:
                            cl_m = await call_json(session, "sts2_scene", {"mode": "click", "ref": map_btn["ref"]}, require_structured=True)
                            if not cl_m.get("ok"):
                                raise SuiteFailure(f"sts2_scene(click ref={map_btn['ref']}) failed: {cl_m}")
                            await call_json(session, "sts2_act", {"action": "close_map", "wait_for_idle": True, "timeout_ms": 8000, "return_state": "none"})
                        log_step(
                            "4G_SCENE_CLICK_WAIT_FOR",
                            f"Verified sts2_scene(clickable_only={len(clickable_nodes)}) + click(ref) + wait_for",
                        )

                if after_et.get("in_combat"):
                    win_env = await call_json(session, "sts2_debug", {"helper": "win_combat", "wait_for_idle": True, "timeout_ms": 15000})
                    if not win_env.get("ok"):
                        raise SuiteFailure(f"win_combat failed: {win_env}")
                    # Use declarative wait_for to await rewards screen cleanly!
                    wf_rew = await call_json(
                        session,
                        "sts2_act",
                        {"action": "wait_for", "params": {"screen": "rewards", "is_idle": True, "timeout_ms": 12000}, "return_state": "standard"},
                    )
                    if not wf_rew.get("ok"):
                        await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 12000})
                summary["sections"]["4_combat"] = {
                    "hand_select_card": chosen_hs_id,
                    "potion": use_pot["id"],
                    "card_matrix": "PASS",
                    "events_captured": len(ev_entries),
                    "compact_chars": len(compact_md),
                }

                # ==========================================================
                # 5. rewards + card_reward
                # ==========================================================
                rew_state: dict[str, Any] = {}
                for _ in range(12):
                    rew_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                    if rew_state.get("screen") == "rewards":
                        break
                    await asyncio.sleep(0.4)
                if rew_state.get("screen") != "rewards":
                    raise SuiteFailure(f"Expected screen='rewards' after win_combat, got {rew_state.get('screen')}")
                claimed_rewards = 0
                tested_card_reward = False
                for _ in range(12):
                    sc = rew_state.get("screen")
                    ov = rew_state.get("overlay") or {}
                    ov_t = ov.get("type")
                    if sc == "card_reward" or ov_t == "card_reward":
                        opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
                        card_opts = [o for o in opts if o.get("kind") != "card_reward_alternative"]
                        if not card_opts:
                            raise SuiteFailure(f"card_reward screen had no card options: {ov}")
                        tested_card_reward = True
                        if ov.get("can_skip"):
                            r = await call_json(session, "sts2_act", {"action": "skip", "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"})
                        else:
                            r = await call_json(
                                session,
                                "sts2_act",
                                {"action": "choose_cards", "params": {"indices": [int(card_opts[0]["index"])], "confirm": True}, "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"},
                            )
                        if not r.get("ok"):
                            raise SuiteFailure(f"card_reward action failed: {r}")
                        rew_state = r["data"]["state"]
                    elif sc == "rewards" or ov_t == "rewards":
                        opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
                        non_card_opts = [
                            o
                            for o in opts
                            if "card" not in f"{o.get('kind','')} {o.get('id','')} {o.get('label','')}".lower()
                        ]
                        card_rew_opts = [o for o in opts if o not in non_card_opts]
                        pick_opt = non_card_opts[0] if non_card_opts else (card_rew_opts[0] if (card_rew_opts and not tested_card_reward) else None)
                        if pick_opt is not None:
                            r = await call_json(
                                session,
                                "sts2_act",
                                {"action": "choose_option", "params": {"index": int(pick_opt["index"])}, "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"},
                            )
                            if not r.get("ok"):
                                raise SuiteFailure(f"Claiming reward ({pick_opt.get('label')}) failed: {r}")
                            claimed_rewards += 1
                            rew_state = r["data"]["state"]
                        elif ov.get("can_proceed"):
                            r = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"})
                            if not r.get("ok"):
                                raise SuiteFailure(f"Rewards proceed failed: {r}")
                            rew_state = r["data"]["state"]
                            break
                        else:
                            break
                    else:
                        break
                if not tested_card_reward:
                    raise SuiteFailure("Did not encounter/verify card_reward screen from combat rewards!")
                log_step("5_REWARDS", f"Verified rewards (claimed={claimed_rewards}) + card_reward + proceed -> screen={rew_state.get('screen')}")
                summary["sections"]["5_rewards_card_reward"] = {"claimed": claimed_rewards, "card_reward": True}

                # ==========================================================
                # 6. rest_site (open_room rest -> Smith -> NDeckUpgradeSelectScreen -> choose_cards -> proceed)
                # ==========================================================
                or_rest = await call_json(session, "sts2_debug", {"helper": "open_room", "params": {"room_type": "rest"}, "wait_for_idle": True, "timeout_ms": 15000})
                if not or_rest.get("ok"):
                    raise SuiteFailure(f"open_room(rest) failed: {or_rest}")
                await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                rest_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if rest_state.get("screen") != "rest_site":
                    raise SuiteFailure(f"Expected screen='rest_site', got {rest_state.get('screen')}")
                rest_opts = [o for o in ((rest_state.get("overlay") or {}).get("options") or []) if o.get("enabled", True)]
                smith_opt = next(
                    (o for o in rest_opts if any(k in f"{o.get('id','')} {o.get('label','')}".lower() for k in ("smith", "upgrade"))),
                    None,
                )
                if not smith_opt:
                    raise SuiteFailure(f"Smith/Upgrade option not found at rest_site: {rest_opts}")
                sm_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "choose_option", "params": {"index": int(smith_opt["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not sm_env.get("ok"):
                    raise SuiteFailure(f"Choosing Smith failed: {sm_env}")
                upg_state = sm_env["data"]["state"]
                upg_ov = upg_state.get("overlay") or {}
                upg_opts = [o for o in (upg_ov.get("options") or []) if o.get("enabled", True)]
                if upg_ov.get("type") != "card_select" or not upg_opts:
                    raise SuiteFailure(f"Expected NDeckUpgradeSelectScreen (overlay.type='card_select') after Smith, got {upg_ov}")
                cc_upg = await call_json(
                    session,
                    "sts2_act",
                    {"action": "choose_cards", "params": {"indices": [int(upg_opts[0]["index"])], "confirm": True}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not cc_upg.get("ok"):
                    raise SuiteFailure(f"Smith choose_cards failed: {cc_upg}")
                after_smith = cc_upg["data"]["state"]
                if (after_smith.get("overlay") or {}).get("type") == "card_select":
                    raise SuiteFailure(f"Upgrade select screen still open after choose_cards: {after_smith.get('overlay')}")
                pr_rest = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                if not pr_rest.get("ok"):
                    raise SuiteFailure(f"Rest site proceed failed: {pr_rest}")
                log_step("6_REST_SITE", f"Verified rest_site -> Smith -> card_select upgrade -> proceed (screen={pr_rest['data']['state'].get('screen')})")
                summary["sections"]["6_rest_site"] = "PASS"

                # ==========================================================
                # 7. shop (open_room shop -> inspect -> set_gold -> buy -> Card Removal -> choose_cards -> proceed)
                # ==========================================================
                await call_json(session, "sts2_debug", {"helper": "set_gold", "params": {"gold": 999}})
                or_shop = await call_json(session, "sts2_debug", {"helper": "open_room", "params": {"room_type": "shop"}, "wait_for_idle": True, "timeout_ms": 15000})
                if not or_shop.get("ok"):
                    raise SuiteFailure(f"open_room(shop) failed: {or_shop}")
                await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                shop_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if shop_state.get("screen") != "shop":
                    raise SuiteFailure(f"Expected screen='shop', got {shop_state.get('screen')}")
                shop_opts = [o for o in ((shop_state.get("overlay") or {}).get("options") or []) if o.get("enabled", True)]
                if len(shop_opts) == 1 and shop_opts[0].get("cost") is None and "open" in (shop_opts[0].get("label") or "").lower():
                    op_s = await call_json(
                        session,
                        "sts2_act",
                        {"action": "choose_option", "params": {"index": int(shop_opts[0]["index"])}, "wait_for_idle": True, "timeout_ms": 10000, "return_state": "standard"},
                    )
                    if op_s.get("ok") and op_s["data"].get("state"):
                        shop_state = op_s["data"]["state"]
                        shop_opts = [o for o in ((shop_state.get("overlay") or {}).get("options") or []) if o.get("enabled", True)]
                if not shop_opts:
                    raise SuiteFailure(f"Shop has no stocked options: {shop_state.get('overlay')}")

                gold_before_buy = int(shop_state["run"]["gold"])
                buy_item = next(
                    (
                        o
                        for o in shop_opts
                        if "removal" not in (o.get("kind") or "").lower()
                        and "remove" not in (o.get("label") or "").lower()
                        and "card" in (o.get("kind") or "").lower()
                    ),
                    next(
                        (
                            o
                            for o in shop_opts
                            if "removal" not in (o.get("kind") or "").lower()
                            and "remove" not in (o.get("label") or "").lower()
                        ),
                        None,
                    ),
                )
                if not buy_item:
                    raise SuiteFailure(f"No purchasable non-removal item found in shop: {shop_opts}")
                buy_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "choose_option", "params": {"index": int(buy_item["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not buy_env.get("ok"):
                    raise SuiteFailure(f"Shop purchase ({buy_item['label']}) failed: {buy_env}")
                shop_state = await resolve_any_choice_overlay(session, buy_env["data"]["state"])
                gold_after_buy = int(shop_state["run"]["gold"])
                if gold_after_buy >= gold_before_buy:
                    raise SuiteFailure(f"Expected gold to decrease after buying {buy_item['label']} ({gold_before_buy} -> {gold_after_buy})")

                # Now exercise Card Removal -> NDeckCardSelectScreen -> choose_cards -> confirm
                shop_opts2 = [o for o in ((shop_state.get("overlay") or {}).get("options") or []) if o.get("enabled", True)]
                rem_opt = next(
                    (
                        o
                        for o in shop_opts2
                        if "removal" in (o.get("kind") or "").lower() or "remove" in (o.get("label") or "").lower()
                    ),
                    None,
                )
                if not rem_opt:
                    raise SuiteFailure(f"Card Removal option not found in shop: {shop_opts2}")
                deck_before_rem = int(shop_state["run"]["deck_count"])
                rem_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "choose_option", "params": {"index": int(rem_opt["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not rem_env.get("ok"):
                    raise SuiteFailure(f"Shop Card Removal click failed: {rem_env}")
                rem_state = rem_env["data"]["state"]
                rem_ov = rem_state.get("overlay") or {}
                rem_cards = [o for o in (rem_ov.get("options") or []) if o.get("enabled", True)]
                if rem_ov.get("type") != "card_select" or not rem_cards:
                    raise SuiteFailure(f"Expected NDeckCardSelectScreen (card_select) after Card Removal, got {rem_ov}")
                cc_rem = await call_json(
                    session,
                    "sts2_act",
                    {"action": "choose_cards", "params": {"indices": [int(rem_cards[0]["index"])], "confirm": True}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                )
                if not cc_rem.get("ok"):
                    raise SuiteFailure(f"Card Removal choose_cards failed: {cc_rem}")
                after_rem = cc_rem["data"]["state"]
                if int(after_rem["run"]["deck_count"]) >= deck_before_rem:
                    raise SuiteFailure(
                        f"Expected deck_count to decrease after Card Removal ({deck_before_rem} -> {after_rem['run']['deck_count']})"
                    )
                # Leave shop (handle 1-step or 2-step close inventory + leave)
                shop_leave_state = after_rem
                for _ in range(3):
                    if shop_leave_state.get("screen") != "shop":
                        break
                    pr_s = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                    if not pr_s.get("ok"):
                        raise SuiteFailure(f"Shop proceed failed: {pr_s}")
                    shop_leave_state = pr_s["data"]["state"]
                if shop_leave_state.get("screen") == "shop":
                    raise SuiteFailure("Still on shop screen after proceed!")
                log_step(
                    "7_SHOP",
                    f"Verified shop buy ({buy_item['label']}, gold {gold_before_buy}->{gold_after_buy}) + "
                    f"Card Removal (deck {deck_before_rem}->{after_rem['run']['deck_count']}) + proceed -> {shop_leave_state.get('screen')}",
                )
                summary["sections"]["7_shop"] = "PASS"

                # ==========================================================
                # 8. treasure (open_room treasure -> open chest -> claim relic -> proceed)
                # ==========================================================
                or_tr = await call_json(session, "sts2_debug", {"helper": "open_room", "params": {"room_type": "treasure"}, "wait_for_idle": True, "timeout_ms": 15000})
                if not or_tr.get("ok"):
                    raise SuiteFailure(f"open_room(treasure) failed: {or_tr}")
                await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                tr_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if tr_state.get("screen") != "treasure":
                    raise SuiteFailure(f"Expected screen='treasure', got {tr_state.get('screen')}")
                relics_before_tr = len(tr_state["run"].get("relics") or [])
                tr_actions = 0
                for _ in range(8):
                    if tr_state.get("screen") != "treasure":
                        break
                    ov = tr_state.get("overlay") or {}
                    opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
                    if opts:
                        r = await call_json(
                            session,
                            "sts2_act",
                            {"action": "choose_option", "params": {"index": int(opts[0]["index"])}, "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"},
                        )
                        if not r.get("ok"):
                            raise SuiteFailure(f"Treasure option failed: {r}")
                        tr_actions += 1
                        tr_state = r["data"]["state"]
                    elif ov.get("can_proceed"):
                        r = await call_json(session, "sts2_act", {"action": "proceed", "wait_for_idle": True, "timeout_ms": 12000, "return_state": "standard"})
                        if not r.get("ok"):
                            raise SuiteFailure(f"Treasure proceed failed: {r}")
                        tr_state = r["data"]["state"]
                        break
                    else:
                        await asyncio.sleep(0.4)
                        tr_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                relics_after_tr = len((tr_state.get("run") or {}).get("relics") or [])
                if tr_actions < 1 or relics_after_tr <= relics_before_tr:
                    raise SuiteFailure(
                        f"Treasure room did not open chest & grant relic (actions={tr_actions}, relics {relics_before_tr}->{relics_after_tr})"
                    )
                log_step("8_TREASURE", f"Verified treasure chest + relic claim (relics {relics_before_tr}->{relics_after_tr}) -> {tr_state.get('screen')}")
                summary["sections"]["8_treasure"] = "PASS"

                # ==========================================================
                # 9. Isolated Snapshot Save & Load (`sts2_snapshot`)
                # ==========================================================
                st_pre_snap = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                target_snap_hp = max(10, int(st_pre_snap["run"]["max_hp"]) - 11)
                target_snap_gold = 321
                await call_json(session, "sts2_debug", {"helper": "set_gold", "params": {"gold": target_snap_gold}})
                await call_json(session, "sts2_debug", {"helper": "set_hp", "params": {"target": "player", "hp": target_snap_hp}})

                snap_save = await call_json(
                    session,
                    "sts2_snapshot",
                    {"operation": "save", "name": snapshot_name, "overwrite": True},
                )
                if not snap_save.get("ok"):
                    raise SuiteFailure(f"sts2_snapshot(save) failed: {snap_save}")
                snapshot_created = True
                if int(snap_save["data"]["gold"]) != target_snap_gold or int(snap_save["data"]["hp"]) != target_snap_hp:
                    raise SuiteFailure(f"Snapshot metadata mismatch: {snap_save['data']}")

                snap_list = await call_json(session, "sts2_snapshot", {"operation": "list"})
                if not snap_list.get("ok") or not any(s.get("name") == snapshot_name for s in snap_list["data"].get("snapshots", [])):
                    raise SuiteFailure(f"Saved snapshot '{snapshot_name}' missing from sts2_snapshot(list): {snap_list}")

                # Mutate gold and HP before loading
                mutated_gold = 888
                mutated_hp = max(5, target_snap_hp - 5)
                await call_json(session, "sts2_debug", {"helper": "set_gold", "params": {"gold": mutated_gold}})
                await call_json(session, "sts2_debug", {"helper": "set_hp", "params": {"target": "player", "hp": mutated_hp}})
                st_mut = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                if int(st_mut["run"]["gold"]) != mutated_gold or int(st_mut["run"]["hp"]) != mutated_hp:
                    raise SuiteFailure(f"State mutation before snapshot load did not apply: gold={st_mut['run']['gold']} hp={st_mut['run']['hp']}")

                snap_load = await call_json(
                    session,
                    "sts2_snapshot",
                    {"operation": "load", "name": snapshot_name, "wait_for_idle": True, "timeout_ms": 20000, "return_state": "standard"},
                )
                if not snap_load.get("ok") or not snap_load["data"].get("loaded"):
                    raise SuiteFailure(f"sts2_snapshot(load) failed: {snap_load}")
                restored_st = snap_load["data"].get("state") or (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                restored_gold = int(restored_st["run"]["gold"])
                restored_hp = int(restored_st["run"]["hp"])
                if restored_gold != target_snap_gold or restored_hp != target_snap_hp:
                    raise SuiteFailure(
                        f"Snapshot load did not restore gold/HP! expected=({target_snap_gold}, {target_snap_hp}) "
                        f"got=({restored_gold}, {restored_hp})"
                    )

                snap_del = await call_json(session, "sts2_snapshot", {"operation": "delete", "name": snapshot_name})
                if not snap_del.get("ok") or not snap_del["data"].get("deleted"):
                    raise SuiteFailure(f"sts2_snapshot(delete) failed: {snap_del}")
                snapshot_created = False
                log_step("9_SNAPSHOT", f"Verified isolated snapshot save -> mutate ({mutated_gold}g/{mutated_hp}HP) -> load ({restored_gold}g/{restored_hp}HP) -> delete!")
                summary["sections"]["9_snapshot"] = "PASS"

                # ==========================================================
                # 10. Vanilla Mechanics: Defect Orbs + Necrobinder Osty Pet
                # ==========================================================
                # 10a. Defect Orbs
                df_start = await call_json(
                    session,
                    "sts2_act",
                    {
                        "action": "start_run",
                        "params": {"character_id": "DEFECT", "seed": "DEFECTORB01", "ascension": 0, "should_save": False, "force": True},
                        "wait_for_idle": True,
                        "timeout_ms": 25000,
                        "return_state": "summary",
                    },
                )
                if not df_start.get("ok"):
                    raise SuiteFailure(f"start_run(DEFECT) failed: {df_start}")
                df_enc = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "start_encounter", "params": {"encounter_id": weak_enc["id"]}, "wait_for_idle": True, "timeout_ms": 15000},
                )
                if not df_enc.get("ok"):
                    raise SuiteFailure(f"Defect start_encounter failed: {df_enc}")
                await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                df_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                orbs = (df_state.get("combat") or {}).get("player", {}).get("orbs")
                if not isinstance(orbs, dict) or int(orbs.get("capacity") or 0) < 1:
                    raise SuiteFailure(f"Expected Defect combat.player.orbs with capacity >= 1, got: {orbs}")
                if not orbs.get("items") and "ZAP" in all_cards_by_entry:
                    await call_json(session, "sts2_debug", {"helper": "set_energy", "params": {"energy": 5}})
                    await call_json(session, "sts2_debug", {"helper": "spawn_card", "params": {"card_id": all_cards_by_entry["ZAP"]["id"], "pile": "hand"}})
                    df_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                    zap = next((c for c in reversed(df_state["combat"]["hand"]) if c.get("id") == all_cards_by_entry["ZAP"]["id"]), None)
                    if zap:
                        await call_json(session, "sts2_act", {"action": "play_card", "params": {"card_index": int(zap["index"])}, "wait_for_idle": True, "timeout_ms": 10000})
                        df_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                        orbs = df_state["combat"]["player"]["orbs"]
                if not orbs.get("items"):
                    raise SuiteFailure(f"Expected >= 1 Defect orb in combat.player.orbs.items, got: {orbs}")
                log_step("10A_DEFECT_ORBS", f"Verified Defect orbs: capacity={orbs['capacity']}, items={[o['name'] for o in orbs['items']]}")

                # 10b. Necrobinder Allies / Osty Pet
                nb_start = await call_json(
                    session,
                    "sts2_act",
                    {
                        "action": "start_run",
                        "params": {"character_id": "NECROBINDER", "seed": "NECROOSTY01", "ascension": 0, "should_save": False, "force": True},
                        "wait_for_idle": True,
                        "timeout_ms": 25000,
                        "return_state": "summary",
                    },
                )
                if not nb_start.get("ok"):
                    raise SuiteFailure(f"start_run(NECROBINDER) failed: {nb_start}")
                nb_enc = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "start_encounter", "params": {"encounter_id": weak_enc["id"]}, "wait_for_idle": True, "timeout_ms": 15000},
                )
                if not nb_enc.get("ok"):
                    raise SuiteFailure(f"Necrobinder start_encounter failed: {nb_enc}")
                await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})
                nb_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                allies = (nb_state.get("combat") or {}).get("allies") or []
                osty = next(
                    (a for a in allies if a.get("is_pet") or "osty" in f"{a.get('id','')} {a.get('name','')}".lower()),
                    None,
                )
                if not osty:
                    # Fallback: spawn & play Bodyguard (Necrobinder summon starter) if Osty isn't present yet
                    await call_json(session, "sts2_debug", {"helper": "set_energy", "params": {"energy": 5}})
                    if "BODYGUARD" in all_cards_by_entry:
                        await call_json(session, "sts2_debug", {"helper": "spawn_card", "params": {"card_id": all_cards_by_entry["BODYGUARD"]["id"], "pile": "hand"}})
                        nb_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                    summon_card = next(
                        (
                            c
                            for c in reversed((nb_state.get("combat") or {}).get("hand", []))
                            if ("bodyguard" in str(c.get("id", "")).lower() or "summon" in (c.get("description") or "").lower())
                            and c.get("playable")
                        ),
                        None,
                    )
                    if summon_card:
                        await call_json(session, "sts2_act", {"action": "play_card", "params": {"card_index": int(summon_card["index"])}, "wait_for_idle": True, "timeout_ms": 10000})
                        nb_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                        allies = (nb_state.get("combat") or {}).get("allies") or []
                        osty = next(
                            (a for a in allies if a.get("is_pet") or "osty" in f"{a.get('id','')} {a.get('name','')}".lower()),
                            None,
                        )
                if not osty:
                    raise SuiteFailure(f"Expected Necrobinder Osty pet in combat.allies, got: {allies}")
                log_step(
                    "10B_NECROBINDER_OSTY",
                    f"Verified Necrobinder combat.allies Osty: id={osty.get('id')} name={osty.get('name')} "
                    f"hp={osty.get('hp')}/{osty.get('max_hp')} is_pet={osty.get('is_pet')}",
                )
                summary["sections"]["10_vanilla_mechanics"] = {
                    "defect_orbs": {"capacity": orbs["capacity"], "count": len(orbs["items"])},
                    "necrobinder_osty": {"name": osty.get("name"), "hp": osty.get("hp"), "is_pet": osty.get("is_pet")},
                }

                # ==========================================================
                # 11. Scene + Spine Animations + Full & Node-Cropped Screenshots
                # ==========================================================
                spine_env = await call_json(
                    session,
                    "sts2_scene",
                    {"mode": "inspect", "path": "/root", "max_depth": 12, "filter": "Spine", "include_props": True, "max_nodes": 500},
                )
                if not spine_env.get("ok"):
                    raise SuiteFailure(f"sts2_scene(Spine) failed: {spine_env}")
                spine_nodes = collect_nodes(
                    spine_env["data"].get("tree"),
                    lambda n: isinstance(n.get("animation"), dict) and len(n["animation"].get("animations") or []) > 0,
                )
                if not spine_nodes:
                    raise SuiteFailure("No Spine node with non-empty animation.animations list found in combat!")
                target_spine = spine_nodes[0]
                anim_list = target_spine["animation"]["animations"]
                cur_anim = target_spine["animation"].get("current_animation")
                next_anim = next((a for a in anim_list if a and a != cur_anim), anim_list[0])
                set_anim_env = await call_json(
                    session,
                    "sts2_scene",
                    {"mode": "set", "path": target_spine["path"], "property": "current_animation", "value": next_anim},
                )
                if not set_anim_env.get("ok"):
                    raise SuiteFailure(f"sts2_scene(set current_animation={next_anim}) failed: {set_anim_env}")
                log_step(
                    "11A_SPINE",
                    f"Verified Spine node {target_spine['path']}: animations={len(anim_list)} ({anim_list[:5]}), switched -> '{next_anim}'",
                )

                # Full screenshot
                full_shot_path = shot_dir / "full_combat.png"
                if full_shot_path.exists():
                    full_shot_path.unlink()
                full_raw = await session.call_tool("sts2_screenshot", {"path": str(full_shot_path), "return_image": True})
                full_env = parse_tool_json(full_raw, "sts2_screenshot")
                if not full_env.get("ok"):
                    raise SuiteFailure(f"Full sts2_screenshot failed: {full_env}")
                full_imgs = [b for b in full_raw.content if isinstance(b, ImageContent)]
                if not full_imgs or not base64.b64decode(full_imgs[0].data).startswith(b"\x89PNG\r\n\x1a\n"):
                    raise SuiteFailure("Full sts2_screenshot did not return valid inline PNG ImageContent!")
                full_png = verify_png_non_blank(Path(full_env["data"]["path"]))

                # Find a visible Control node with a valid global_rect strictly smaller than the full viewport
                ctrl_env = await call_json(
                    session,
                    "sts2_scene",
                    {"mode": "inspect", "path": "/root", "max_depth": 10, "visible_only": True, "include_props": True, "max_nodes": 600},
                )
                if not ctrl_env.get("ok"):
                    raise SuiteFailure(f"sts2_scene(Controls) failed: {ctrl_env}")
                fw, fh = full_png["width"], full_png["height"]
                crop_candidates = collect_nodes(
                    ctrl_env["data"].get("tree"),
                    lambda n: isinstance((n.get("props") or {}).get("global_rect"), dict)
                    and 80 <= float(n["props"]["global_rect"].get("width", 0)) <= fw - 60
                    and 60 <= float(n["props"]["global_rect"].get("height", 0)) <= fh - 60
                    and float(n["props"]["global_rect"].get("x", -1)) >= 0
                    and float(n["props"]["global_rect"].get("y", -1)) >= 0
                    and float(n["props"]["global_rect"].get("x", 0)) + float(n["props"]["global_rect"].get("width", 0)) <= fw + 2
                    and float(n["props"]["global_rect"].get("y", 0)) + float(n["props"]["global_rect"].get("height", 0)) <= fh + 2,
                )
                if not crop_candidates:
                    raise SuiteFailure("Could not find a visible Control node with bounded global_rect for crop_node_path test!")
                # Prefer a medium-sized visible control (easy to verify non-blank & smaller)
                crop_candidates.sort(
                    key=lambda n: float(n["props"]["global_rect"]["width"]) * float(n["props"]["global_rect"]["height"]),
                    reverse=True,
                )
                crop_node = crop_candidates[0]
                crop_shot_path = shot_dir / "cropped_node.png"
                if crop_shot_path.exists():
                    crop_shot_path.unlink()
                crop_raw = await session.call_tool(
                    "sts2_screenshot",
                    {"path": str(crop_shot_path), "crop_node_path": crop_node["path"], "return_image": True},
                )
                crop_env = parse_tool_json(crop_raw, "sts2_screenshot")
                if not crop_env.get("ok") or not crop_env["data"].get("cropped"):
                    raise SuiteFailure(f"Node-cropped sts2_screenshot failed: {crop_env}")
                crop_imgs = [b for b in crop_raw.content if isinstance(b, ImageContent)]
                if not crop_imgs or not base64.b64decode(crop_imgs[0].data).startswith(b"\x89PNG\r\n\x1a\n"):
                    raise SuiteFailure("Cropped sts2_screenshot did not return valid inline PNG ImageContent!")
                crop_png = verify_png_non_blank(Path(crop_env["data"]["path"]))
                if not (crop_png["width"] < full_png["width"] or crop_png["height"] < full_png["height"]):
                    raise SuiteFailure(
                        f"Expected cropped PNG to be smaller than full PNG: crop={crop_png['width']}x{crop_png['height']} "
                        f"vs full={full_png['width']}x{full_png['height']}"
                    )
                log_step(
                    "11B_SCREENSHOTS",
                    f"Verified full PNG ({full_png['width']}x{full_png['height']}) & node-cropped PNG "
                    f"({crop_png['width']}x{crop_png['height']}, node={crop_node['path']})",
                )

                # 11c. Clickable-annotated focusless screenshot (annotate_clickable=True)
                annot_shot_path = shot_dir / "annotated_clickable.png"
                if annot_shot_path.exists():
                    annot_shot_path.unlink()
                annot_raw = await session.call_tool(
                    "sts2_screenshot",
                    {"path": str(annot_shot_path), "annotate_clickable": True, "return_image": True},
                )
                annot_env = parse_tool_json(annot_raw, "sts2_screenshot")
                annotations = (annot_env.get("data") or {}).get("annotations") or []
                if not annot_env.get("ok") or len(annotations) == 0:
                    raise SuiteFailure(f"sts2_screenshot(annotate_clickable=True) returned no annotations: {annot_env}")
                annot_imgs = [b for b in annot_raw.content if isinstance(b, ImageContent)]
                if not annot_imgs or not base64.b64decode(annot_imgs[0].data).startswith(b"\x89PNG\r\n\x1a\n"):
                    raise SuiteFailure("Annotated sts2_screenshot did not return valid inline PNG ImageContent!")
                annot_png = verify_png_non_blank(Path(annot_env["data"]["path"]))
                log_step(
                    "11C_ANNOTATED_SHOT",
                    f"Verified annotate_clickable PNG ({annot_png['width']}x{annot_png['height']}, annotations={len(annotations)})",
                )

                # 11d. Perf telemetry + pause_tree + step_frames
                perf_base_env = await call_json(
                    session,
                    "sts2_scene",
                    {"mode": "perf", "reset_baseline": True, "diff_baseline": False},
                    require_structured=True,
                )
                if not perf_base_env.get("ok") or int((perf_base_env["data"] or {}).get("node_count") or 0) <= 0:
                    raise SuiteFailure(f"sts2_scene(mode='perf', reset_baseline=True) failed: {perf_base_env}")

                p_on = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "pause_tree", "params": {"paused": True}},
                    require_structured=True,
                )
                if not p_on.get("ok"):
                    raise SuiteFailure(f"pause_tree(paused=True) failed: {p_on}")
                tree_paused = True

                perf_paused_env = await call_json(
                    session,
                    "sts2_scene",
                    {"mode": "perf", "diff_baseline": True},
                    require_structured=True,
                )
                if not perf_paused_env.get("ok") or (perf_paused_env["data"] or {}).get("is_paused") is not True:
                    raise SuiteFailure(f"Expected is_paused=True in sts2_scene(mode='perf') while paused: {perf_paused_env}")
                if not isinstance((perf_paused_env["data"] or {}).get("delta"), dict):
                    raise SuiteFailure(f"Expected perf delta dict after reset_baseline: {perf_paused_env}")

                sf_env = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "step_frames", "params": {"frames": 3}, "timeout_ms": 10000},
                    require_structured=True,
                )
                if not sf_env.get("ok"):
                    raise SuiteFailure(f"step_frames(frames=3) failed: {sf_env}")

                p_off = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "pause_tree", "params": {"paused": False}},
                    require_structured=True,
                )
                if not p_off.get("ok"):
                    raise SuiteFailure(f"pause_tree(paused=False) failed: {p_off}")
                tree_paused = False

                perf_resumed_env = await call_json(session, "sts2_scene", {"mode": "perf", "diff_baseline": True})
                if not perf_resumed_env.get("ok") or (perf_resumed_env["data"] or {}).get("is_paused") is not False:
                    raise SuiteFailure(f"Expected is_paused=False after unpausing: {perf_resumed_env}")
                log_step(
                    "11D_PERF_PAUSE_STEP",
                    f"Verified sts2_scene(mode='perf', nodes={perf_resumed_env['data'].get('node_count')}, "
                    f"orphans={perf_resumed_env['data'].get('orphan_node_count')}) + pause_tree + step_frames(3) + unpause",
                )

                summary["sections"]["11_scene_spine_screenshot_perf"] = {
                    "spine_node": target_spine["path"],
                    "animations_count": len(anim_list),
                    "switched_animation": next_anim,
                    "full_png": full_png,
                    "crop_png": crop_png,
                    "annotated_count": len(annotations),
                    "perf_nodes": perf_resumed_env["data"].get("node_count"),
                    "perf_orphans": perf_resumed_env["data"].get("orphan_node_count"),
                }

                # ==========================================================
                # 12. game_over Screen (`die` console cmd -> proceed -> main_menu)
                # ==========================================================
                die_env = await call_json(
                    session,
                    "sts2_debug",
                    {"mode": "console", "command": "die", "wait_for_idle": True, "timeout_ms": 15000},
                )
                if not die_env.get("ok"):
                    raise SuiteFailure(f"Console 'die' failed: {die_env}")

                go_state: dict[str, Any] = {}
                for _ in range(15):
                    go_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                    if go_state.get("screen") == "game_over":
                        break
                    await asyncio.sleep(0.5)
                if go_state.get("screen") != "game_over":
                    raise SuiteFailure(f"Expected screen='game_over' after 'die', got {go_state.get('screen')}")

                ret_state = go_state
                for _ in range(4):
                    if ret_state.get("screen") == "main_menu":
                        break
                    pr_go = await call_json(
                        session,
                        "sts2_act",
                        {"action": "proceed", "wait_for_idle": True, "timeout_ms": 15000, "return_state": "standard"},
                    )
                    if not pr_go.get("ok"):
                        raise SuiteFailure(f"game_over proceed failed: {pr_go}")
                    ret_state = pr_go["data"]["state"]
                if ret_state.get("screen") != "main_menu" or ret_state.get("in_run"):
                    raise SuiteFailure(
                        f"Expected clean return to main_menu after game_over proceed, got screen={ret_state.get('screen')} in_run={ret_state.get('in_run')}"
                    )
                log_step("12_GAME_OVER", "Verified 'die' -> screen=='game_over' -> proceed -> main_menu!")
                summary["sections"]["12_game_over"] = "PASS"

                # ==========================================================
                # 12b. v0.4.0 Co-op Status Helper & Declarative Scenario Flow (`run_scenarios`)
                # ==========================================================
                coop_env = await call_json(
                    session,
                    "sts2_debug",
                    {"helper": "coop_status", "params": {}},
                    require_structured=True,
                )
                coop_details = (coop_env.get("data") or {}).get("details") or {}
                if not coop_env.get("ok") or coop_details.get("active") is not False:
                    raise SuiteFailure(f"Expected inactive coop_status on main_menu: {coop_env}")

                scenario_fixture = REPO_ROOT / "examples" / "scenarios" / "vanilla_ironclad_basics.json"
                if scenario_fixture.is_file():
                    scen_env = await call_json(
                        session,
                        "sts2_test_flow",
                        {
                            "flow": "run_scenarios",
                            "scenario_path": str(scenario_fixture),
                            "timescale": args.timescale,
                        },
                        require_structured=True,
                    )
                    scen_data = scen_env.get("data") or {}
                    if not scen_env.get("ok") or not scen_data.get("passed"):
                        raise SuiteFailure(f"sts2_test_flow(run_scenarios) failed: {scen_env}")
                    log_step(
                        "12B_SCENARIOS_COOP",
                        f"Verified coop_status (active=False) & sts2_test_flow(run_scenarios): "
                        f"{scen_data.get('passed_cases')}/{scen_data.get('total_cases')} cases PASSED",
                    )
                    summary["sections"]["12b_scenarios_and_coop"] = {
                        "coop_status_ok": True,
                        "scenario_suite": scen_data.get("suite_name"),
                        "passed_cases": scen_data.get("passed_cases"),
                        "total_cases": scen_data.get("total_cases"),
                    }
                    # Cleanly return to main_menu after scenario suite
                    st_after_scen = (await call_json(session, "sts2_state", {"detail": "summary"}))["data"]
                    if st_after_scen.get("in_run"):
                        await call_json(
                            session,
                            "sts2_act",
                            {"action": "abandon_run", "wait_for_idle": True, "timeout_ms": 15000, "return_state": "none"},
                        )

                # ==========================================================
                # 13. Final Log Audit (0 Sts2McpBridge errors) & Clean Shutdown
                # ==========================================================
                final_logs_env = await call_json(
                    session,
                    "sts2_logs",
                    {"source": "bridge", "since_seq": baseline_seq, "limit": 500, "level": "error,exception"},
                )
                if not final_logs_env.get("ok"):
                    raise SuiteFailure(f"Final sts2_logs failed: {final_logs_env}")
                new_errs = final_logs_env["data"].get("entries", [])
                bridge_errs = [
                    e
                    for e in new_errs
                    if any(
                        tok in f"{e.get('category','')} {e.get('message','')} {e.get('stack_trace','')}".lower()
                        for tok in _BRIDGE_ERROR_TOKENS
                    )
                ]
                if bridge_errs:
                    raise SuiteFailure(f"Bridge logged {len(bridge_errs)} error/exception entries: {bridge_errs[:5]}")
                log_step("13_LOGS_CLEAN", f"Final audit passed: total_new_errors={len(new_errs)}, bridge_errors=0")
                summary["sections"]["13_logs_clean"] = {"total_new_errors": len(new_errs), "bridge_errors": 0}

                await call_json(session, "sts2_debug", {"helper": "set_timescale", "params": {"scale": 1.0}})
                timescale_changed = False

                log_step("PASS", "ALL LIVE FULL SUITE CHECKS PASSED!")
                print("\nSUMMARY_JSON=" + json.dumps(summary, ensure_ascii=False), flush=True)
                return 0

            except Exception as exc:
                log_step("FAIL", f"{type(exc).__name__}: {exc}")
                traceback.print_exc()
                try:
                    diag = await call_json(session, "sts2_logs", {"source": "both", "errors_only": True, "limit": 30})
                    print("\nDIAGNOSTIC_LOGS=" + json.dumps(diag, ensure_ascii=False, indent=2), flush=True)
                except Exception:
                    pass
                return 1

            finally:
                if tree_paused:
                    try:
                        await call_json(session, "sts2_debug", {"helper": "pause_tree", "params": {"paused": False}})
                    except Exception:
                        pass

                if snapshot_created:
                    try:
                        await call_json(session, "sts2_snapshot", {"operation": "delete", "name": snapshot_name})
                    except Exception:
                        pass

                if timescale_changed and (args.keep_running or not launched_by_script):
                    try:
                        await call_json(session, "sts2_debug", {"helper": "set_timescale", "params": {"scale": 1.0}})
                    except Exception:
                        pass

                if launched_by_script and not args.keep_running:
                    log_step("CLEANUP", f"Stopping SlayTheSpire2.exe launched by suite (pid={launched_pid})...")
                    try:
                        stop_args: dict[str, Any] = {"operation": "stop", "timeout_s": 10.0}
                        if launched_pid is not None:
                            stop_args["pid"] = launched_pid
                        stop_env = await call_json(session, "sts2_process", stop_args)
                        log_step("CLEANUP", f"stop result: {stop_env.get('data') or stop_env.get('error')}")
                    except Exception as stop_exc:
                        log_step("CLEANUP", f"Failed to stop game via MCP: {stop_exc}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Comprehensive end-to-end live integration test suite for STS2 MCP Server v0.3.0 + C# Bridge (Protocol v1.2)."
    )
    parser.add_argument(
        "--renderer",
        choices=["vulkan", "d3d12", "opengl3"],
        default="vulkan",
        help="Godot rendering driver when launching STS2 (default: vulkan).",
    )
    parser.add_argument(
        "--mod",
        default=None,
        help="Optional custom mod ID to verify in catalog, /mod/diagnose, and card_play_matrix (default: none / vanilla).",
    )
    parser.add_argument(
        "--character",
        default=None,
        help="Character ID or name for the primary test run (default: mod character if --mod is set, else IRONCLAD).",
    )
    parser.add_argument(
        "--seed",
        default="MCPFULL01",
        help="Deterministic seed for primary test run (default: MCPFULL01).",
    )
    parser.add_argument(
        "--timescale",
        type=float,
        default=3.0,
        help="Engine timescale during test suite execution (default: 3.0).",
    )
    parser.add_argument(
        "--launch-timeout",
        type=float,
        default=90.0,
        help="Seconds to wait for bridge readiness after launch (default: 90).",
    )
    parser.add_argument(
        "--screenshot-dir",
        default=str(DEFAULT_SHOT_DIR),
        help=f"Output directory for full and cropped test screenshots (default: {DEFAULT_SHOT_DIR}).",
    )
    parser.add_argument(
        "--sts2-mcp-exe",
        default=str(DEFAULT_MCP_EXE),
        help="Path to sts2-mcp.exe entry point.",
    )
    parser.add_argument(
        "--strict-mod-loc",
        action="store_true",
        help="Fail the suite if /mod/diagnose reports any localization issues.",
    )
    parser.add_argument(
        "--keep-running",
        action="store_true",
        help="Leave SlayTheSpire2.exe running after the suite finishes.",
    )
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    sys.exit(asyncio.run(run_full_suite(args)))


if __name__ == "__main__":
    main()
