r"""End-to-end live smoke test for Slay the Spire 2 MCP Server + In-Game C# Bridge.

Connects to the REAL `sts2-mcp.exe` server over MCP stdio (`mcp.client.stdio`)
and exercises v0.3.0 / Protocol v1.2 capabilities against a live Slay the Spire 2 (`v0.111.1`)
instance without polluting the user's save profile (`should_save: false`).

Usage (PowerShell, from repository root):
    .\server\.venv\Scripts\python.exe .\scripts\live_smoke_test.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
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
DEFAULT_SCREENSHOT_PATH = REPO_ROOT / "screenshots" / "live_smoke_combat.png"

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

_BRIDGE_ERROR_TOKENS = (
    "sts2mcpbridge",
    "httpbridgeserver",
    "statereader",
    "actionexecutor",
    "devconsolebridge",
    "sceneinspector",
    "snapshotmanager",
    "moddiagnostics",
    "eventrecorder",
    "perfmonitor",
    "bridgeruntimenode",
)


class SmokeTestFailure(RuntimeError):
    """Raised when a smoke test assertion fails."""


def log_step(step: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{step}] {msg}", flush=True)


def parse_tool_json(result: Any, tool_name: str) -> dict[str, Any]:
    """Extract and parse JSON payload from the first TextContent of a CallToolResult."""
    if getattr(result, "is_error", False):
        raise SmokeTestFailure(f"MCP tool '{tool_name}' returned isError=True: {result.content}")
    for block in result.content:
        if isinstance(block, TextContent):
            try:
                return json.loads(block.text)
            except json.JSONDecodeError as exc:
                raise SmokeTestFailure(
                    f"Tool '{tool_name}' returned non-JSON text: {block.text[:400]!r}"
                ) from exc
    raise SmokeTestFailure(f"Tool '{tool_name}' returned no TextContent block: {result.content}")


def verify_png_non_blank(path: Path) -> dict[str, Any]:
    """Pure-stdlib PNG validator: checks signature, IHDR dimensions, and pixel non-uniformity."""
    if not path.is_file():
        raise SmokeTestFailure(f"Screenshot file does not exist: {path}")

    raw = path.read_bytes()
    if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise SmokeTestFailure(f"Invalid PNG signature in {path} (size={len(raw)} bytes)")

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []

    while pos + 8 <= len(raw):
        chunk_len, chunk_type = struct.unpack(">I4s", raw[pos : pos + 8])
        pos += 8
        chunk_data = raw[pos : pos + chunk_len]
        pos += chunk_len + 4  # skip CRC

        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, _inter = struct.unpack(
                ">IIBBBBB", chunk_data[:13]
            )
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise SmokeTestFailure(f"Invalid PNG dimensions: {width}x{height}")

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None or bit_depth != 8:
        # Still confirm decompressible IDAT payload
        decompressed = zlib.decompress(b"".join(idat_chunks))
        unique_bytes = len(set(decompressed[::97]))
        if unique_bytes <= 2:
            raise SmokeTestFailure(f"PNG appears blank/uniform (unique sample bytes={unique_bytes})")
        return {
            "width": width,
            "height": height,
            "bytes": len(raw),
            "color_type": color_type,
            "unique_pixel_samples": unique_bytes,
        }

    decompressed = zlib.decompress(b"".join(idat_chunks))
    stride = width * channels
    expected_len = height * (stride + 1)
    if len(decompressed) < expected_len:
        raise SmokeTestFailure(
            f"Truncated PNG image data: got {len(decompressed)} bytes, expected >= {expected_len}"
        )

    # Reconstruct scanlines (PNG filters 0..4) across sampled rows to check pixel diversity
    bpp = channels
    prev_row = bytearray(stride)
    sampled_pixels: set[tuple[int, ...]] = set()
    non_zero_rgb = 0
    total_sampled = 0
    row_step = max(1, height // 64)
    col_step = max(1, width // 64)

    for y in range(height):
        offset = y * (stride + 1)
        filt = decompressed[offset]
        row = bytearray(decompressed[offset + 1 : offset + 1 + stride])

        if filt == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filt == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filt == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filt == 4:  # Paeth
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
                sampled_pixels.add(px)
                total_sampled += 1
                if any(v > 4 for v in px):
                    non_zero_rgb += 1

        prev_row = row

    if len(sampled_pixels) < 8 or non_zero_rgb == 0:
        raise SmokeTestFailure(
            f"PNG appears blank or single-color ({width}x{height}, "
            f"unique_rgb_samples={len(sampled_pixels)}, non_black={non_zero_rgb}/{total_sampled})"
        )

    return {
        "width": width,
        "height": height,
        "bytes": len(raw),
        "color_type": color_type,
        "unique_rgb_samples": len(sampled_pixels),
        "non_black_ratio": round(non_zero_rgb / max(1, total_sampled), 3),
    }


def collect_nodes_matching(tree: dict[str, Any] | None, predicate: Any) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if not isinstance(tree, dict):
        return hits
    if predicate(tree):
        hits.append(tree)
    for child in tree.get("children") or []:
        hits.extend(collect_nodes_matching(child, predicate))
    return hits


async def call_json(session: ClientSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await session.call_tool(name, args)
    return parse_tool_json(res, name)


async def run_smoke_test(args: argparse.Namespace) -> int:
    mcp_exe = Path(args.sts2_mcp_exe)
    if mcp_exe.is_file():
        server_params = StdioServerParameters(
            command=str(mcp_exe),
            args=["--log-level", "WARNING"],
        )
    else:
        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sts2_mcp", "--log-level", "WARNING"],
        )

    launched_by_script = False
    launched_pid: int | None = None
    timescale_changed = False
    settings_backup_path: Path | None = None
    summary: dict[str, Any] = {}

    log_step("INIT", f"Connecting to MCP server via stdio: {server_params.command} {' '.join(server_params.args)}")

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            try:
                # ----------------------------------------------------------
                # 1. MCP Handshake & Tool Discovery
                # ----------------------------------------------------------
                init_res = await session.initialize()
                srv_info = getattr(init_res, "server_info", None) or getattr(init_res, "serverInfo", None)
                srv_name = getattr(srv_info, "name", "unknown")
                srv_ver = getattr(srv_info, "version", "unknown")
                log_step("MCP", f"Connected to {srv_name} v{srv_ver}")

                tools_res = await session.list_tools()
                tool_names = {t.name for t in tools_res.tools}
                missing_tools = EXPECTED_TOOLS - tool_names
                if missing_tools:
                    raise SmokeTestFailure(f"Missing expected MCP tools: {sorted(missing_tools)}")
                log_step("MCP", f"Verified all {len(tool_names)} MCP tools: {sorted(tool_names)}")

                # ----------------------------------------------------------
                # 2. Process Status, Settings Backup, Enable Mod, Launch
                # ----------------------------------------------------------
                status_env = await call_json(session, "sts2_process", {"operation": "status"})
                if not status_env.get("ok"):
                    raise SmokeTestFailure(f"sts2_process(status) failed: {status_env}")
                proc_info = status_env["data"]["process"]
                was_running = bool(proc_info["running"])
                if not proc_info["game_exe_exists"]:
                    raise SmokeTestFailure(f"SlayTheSpire2.exe not found: {proc_info['game_exe']}")
                if not proc_info["bridge_mod_deployed"]:
                    raise SmokeTestFailure("Sts2McpBridge.dll is not deployed in game mods directory!")

                settings_path = Path(proc_info["settings_path"])
                if settings_path.is_file():
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    settings_backup_path = settings_path.with_name(f"{settings_path.name}.smoke_bak.{stamp}")
                    shutil.copy2(settings_path, settings_backup_path)
                    log_step("SAFETY", f"Backed up settings.save -> {settings_backup_path}")

                enable_env = await call_json(
                    session,
                    "sts2_process",
                    {
                        "operation": "ensure_mod_enabled",
                        "mod_id": "Sts2McpBridge",
                        "source": "mods_directory",
                        "enabled": True,
                        "backup": False,
                    },
                )
                if not enable_env.get("ok"):
                    raise SmokeTestFailure(f"ensure_mod_enabled failed: {enable_env}")
                log_step(
                    "PROCESS",
                    f"ensure_mod_enabled(Sts2McpBridge): changed={enable_env['data']['changed']} "
                    f"changes={enable_env['data']['changes']}",
                )

                if was_running and status_env["data"].get("bridge_healthy"):
                    health_data = status_env["data"]["bridge_health"]
                    log_step("PROCESS", f"Reusing already-running STS2 with healthy bridge (PID {health_data.get('pid')})")
                elif was_running:
                    raise SmokeTestFailure(
                        "SlayTheSpire2.exe is already running, but Sts2McpBridge is NOT reachable! "
                        "Close the running instance or restart it so the bridge mod loads."
                    )
                else:
                    log_step(
                        "PROCESS",
                        f"Launching SlayTheSpire2.exe (windowed=True, skip_intro=True, renderer={args.renderer}, "
                        f"timeout={args.launch_timeout}s)...",
                    )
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
                        launch_details = ((launch_env.get("error") or {}).get("details") or {}).get("launch") or {}
                        if launch_details.get("pid") and not launch_details.get("already_running"):
                            launched_by_script = True
                            launched_pid = int(launch_details["pid"])
                        raise SmokeTestFailure(f"sts2_process(launch) failed: {json.dumps(launch_env, ensure_ascii=False)}")
                    launched_by_script = not bool(launch_env["data"]["launch"].get("already_running"))
                    if launched_by_script and launch_env["data"]["launch"].get("pid"):
                        launched_pid = int(launch_env["data"]["launch"]["pid"])
                    health_data = launch_env["data"]["bridge_health"]
                    log_step(
                        "PROCESS",
                        f"Launched PID={launch_env['data']['launch']['pid']} | ready={health_data['ready']} | "
                        f"screen={health_data['screen']} | game_version={health_data['game_version']} | "
                        f"loaded_mods={health_data['loaded_mods']}",
                    )

                loaded_mods = health_data.get("loaded_mods") or []
                if "Sts2McpBridge" not in loaded_mods:
                    raise SmokeTestFailure(f"Sts2McpBridge not in loaded_mods: {loaded_mods}")
                summary["loaded_mods"] = loaded_mods
                summary["game_version"] = health_data.get("game_version")

                # ----------------------------------------------------------
                # 3. Logs Check (bridge ring buffer + godot.log)
                # ----------------------------------------------------------
                logs_env = await call_json(session, "sts2_logs", {"source": "both", "limit": 200})
                if not logs_env.get("ok"):
                    raise SmokeTestFailure(f"sts2_logs failed: {logs_env}")
                bridge_logs = logs_env["data"].get("bridge")
                godot_logs = logs_env["data"].get("godot_file")
                if not bridge_logs or bridge_logs.get("total_buffered", 0) <= 0:
                    raise SmokeTestFailure(f"Bridge log buffer is empty: {bridge_logs}")
                baseline_seq = int(bridge_logs.get("latest_seq", 0))
                bridge_boot_errors = [
                    e
                    for e in bridge_logs.get("entries", [])
                    if e.get("level") in ("error", "exception")
                    and any(
                        tok in (f"{e.get('category', '')} {e.get('message', '')} {e.get('stack_trace', '')}").lower()
                        for tok in _BRIDGE_ERROR_TOKENS
                    )
                ]
                if bridge_boot_errors:
                    raise SmokeTestFailure(f"Bridge logged startup errors: {bridge_boot_errors}")
                log_step(
                    "LOGS",
                    f"Bridge buffered={bridge_logs['total_buffered']} (latest_seq={baseline_seq}), "
                    f"godot.log entries={godot_logs.get('total_entries') if godot_logs else 'N/A'}, "
                    f"bridge_boot_errors=0",
                )

                # ----------------------------------------------------------
                # 4. Dynamic Catalog Discovery (Vanilla + optional custom mod)
                # ----------------------------------------------------------
                mods_cat = await call_json(session, "sts2_catalog", {"kind": "mods", "limit": 100})
                if not mods_cat.get("ok"):
                    raise SmokeTestFailure(f"catalog(mods) failed: {mods_cat}")
                mod_ids = [it["id"] for it in mods_cat["data"]["items"]]
                if "Sts2McpBridge" not in mod_ids:
                    raise SmokeTestFailure(f"Sts2McpBridge missing from catalog(mods): {mod_ids}")
                if args.mod and args.mod not in mod_ids:
                    raise SmokeTestFailure(f"Requested mod '{args.mod}' missing from catalog(mods): {mod_ids}")

                chars_cat = await call_json(session, "sts2_catalog", {"kind": "characters", "limit": 100})
                if not chars_cat.get("ok"):
                    raise SmokeTestFailure(f"catalog(characters) failed: {chars_cat}")
                all_chars = chars_cat["data"]["items"]
                vanilla_chars = [c for c in all_chars if not c.get("is_modded")]
                modded_chars = [c for c in all_chars if c.get("is_modded")]
                if not vanilla_chars:
                    raise SmokeTestFailure(f"No vanilla characters returned in catalog: {all_chars}")

                target_mod_char = None
                if args.mod:
                    mq = args.mod.strip().lower()
                    target_mod_char = next(
                        (
                            c
                            for c in all_chars
                            if mq in f"{c.get('id','')} {c.get('mod_id','')} {c.get('type_name','')}".lower()
                        ),
                        None,
                    )

                default_char = target_mod_char or next(
                    (c for c in vanilla_chars if "ironclad" in f"{c.get('id','')} {c.get('entry','')}".lower()),
                    vanilla_chars[0],
                )
                chosen_char_id = args.character or default_char["id"]

                cards_cat = await call_json(
                    session,
                    "sts2_catalog",
                    {"kind": "cards", "character_id": chosen_char_id, "mod_only": bool(args.mod), "limit": 200},
                )
                if not cards_cat.get("ok"):
                    raise SmokeTestFailure(f"catalog(cards) failed: {cards_cat}")
                candidate_cards = cards_cat["data"]["items"]
                if not candidate_cards:
                    fallback_cards = await call_json(session, "sts2_catalog", {"kind": "cards", "limit": 200})
                    candidate_cards = fallback_cards["data"]["items"] if fallback_cards.get("ok") else []
                if not candidate_cards:
                    raise SmokeTestFailure("No cards returned from catalog(cards)!")

                log_step(
                    "CATALOG",
                    f"mods={len(mod_ids)} | characters={len(all_chars)} (vanilla={len(vanilla_chars)}, "
                    f"modded={len(modded_chars)}, chosen={chosen_char_id}) | cards={len(candidate_cards)}",
                )
                summary["character_id"] = chosen_char_id
                summary["cards_count"] = len(candidate_cards)

                # ----------------------------------------------------------
                # 5. Main Menu State Check
                # ----------------------------------------------------------
                menu_state_env = await call_json(session, "sts2_state", {"detail": "standard"})
                if not menu_state_env.get("ok"):
                    raise SmokeTestFailure(f"sts2_state at main menu failed: {menu_state_env}")
                menu_state = menu_state_env["data"]
                menu_sv = int(menu_state_env.get("state_version", 0))
                if not was_running and menu_state.get("screen") != "main_menu":
                    raise SmokeTestFailure(
                        f"Expected screen='main_menu' after fresh launch, got '{menu_state.get('screen')}' "
                        f"(scene_path={menu_state.get('scene_path')})"
                    )
                if not isinstance(menu_state.get("legal_actions"), list) or len(menu_state["legal_actions"]) == 0:
                    raise SmokeTestFailure(f"Expected non-empty legal_actions at main menu, got: {menu_state}")
                if menu_sv < 1:
                    raise SmokeTestFailure(f"Expected state_version >= 1 after GET /state, got {menu_sv}")
                log_step(
                    "STATE",
                    f"Initial screen={menu_state['screen']} | is_idle={menu_state['is_idle']} | "
                    f"state_version={menu_sv} | legal_actions={[a['action'] for a in menu_state['legal_actions']]}",
                )

                # ----------------------------------------------------------
                # 6. Start Run (should_save: false for save isolation!)
                # ----------------------------------------------------------
                log_step("ACT", f"Starting run as {chosen_char_id} (seed={args.seed}, should_save=False)...")
                start_env = await call_json(
                    session,
                    "sts2_act",
                    {
                        "action": "start_run",
                        "params": {
                            "character_id": chosen_char_id,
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
                if not start_env.get("ok"):
                    raise SmokeTestFailure(f"start_run failed: {json.dumps(start_env, ensure_ascii=False)}")
                run_state = start_env["data"]["state"]
                if not run_state or not run_state.get("in_run"):
                    raise SmokeTestFailure(f"Expected in_run=True after start_run, got: {run_state}")
                actual_char = (run_state.get("run") or {}).get("character_id")
                log_step(
                    "ACT",
                    f"Entered run cleanly! character={actual_char} | screen={run_state['screen']} | "
                    f"floor={run_state['run']['floor']} | hp={run_state['run']['hp']}/{run_state['run']['max_hp']} | "
                    f"gold={run_state['run']['gold']} | relics={[r['id'] for r in run_state['run']['relics']]}",
                )

                # ----------------------------------------------------------
                # 7. Enter Real Combat (Neow/Dialogue -> Map -> Monster, fallback start_encounter)
                # ----------------------------------------------------------
                cur_state = run_state
                nav_steps = 0
                for step_i in range(12):
                    if cur_state.get("in_combat") and cur_state.get("screen") == "combat":
                        break

                    screen = cur_state.get("screen")
                    overlay = cur_state.get("overlay") or {}
                    ov_type = overlay.get("type")
                    options = overlay.get("options") or []
                    legal = cur_state.get("legal_actions") or []

                    action_to_run: str | None = None
                    action_params: dict[str, Any] = {}

                    if screen == "map":
                        map_info = cur_state.get("map") or {}
                        avail = map_info.get("available_nodes") or []
                        if avail:
                            monster_node = next((n for n in avail if n.get("type") == "monster"), avail[0])
                            action_to_run = "map_move"
                            action_params = {"index": monster_node["index"]}
                    elif ov_type == "dialogue":
                        action_to_run = "proceed"
                    elif screen == "event":
                        enabled_opts = [o for o in options if o.get("enabled")]
                        non_proceed = [o for o in enabled_opts if not (o.get("metadata") or {}).get("is_proceed")]
                        if non_proceed:
                            action_to_run = "choose_option"
                            action_params = {"index": non_proceed[0]["index"]}
                        elif overlay.get("can_proceed"):
                            action_to_run = "proceed"
                        elif enabled_opts:
                            action_to_run = "choose_option"
                            action_params = {"index": enabled_opts[0]["index"]}
                    elif ov_type in ("card_reward", "card_choice", "card_select", "hand_select"):
                        if overlay.get("can_skip"):
                            action_to_run = "skip"
                        elif options:
                            action_to_run = "choose_cards"
                            action_params = {"indices": [options[0]["index"]], "confirm": True}
                    elif overlay.get("can_proceed"):
                        action_to_run = "proceed"
                    elif overlay.get("can_skip"):
                        action_to_run = "skip"
                    elif options:
                        enabled_opts = [o for o in options if o.get("enabled")]
                        if enabled_opts:
                            action_to_run = "choose_option"
                            action_params = {"index": enabled_opts[0]["index"]}
                    elif legal:
                        action_to_run = legal[0]["action"]
                        action_params = legal[0].get("params") or {}

                    if not action_to_run:
                        log_step("NAV", f"No automatic navigation action on screen={screen}, stopping nav loop.")
                        break

                    nav_steps += 1
                    log_step("NAV", f"Step {step_i + 1}: screen={screen} ov={ov_type} -> {action_to_run}({action_params})")
                    nav_env = await call_json(
                        session,
                        "sts2_act",
                        {
                            "action": action_to_run,
                            "params": action_params,
                            "wait_for_idle": True,
                            "timeout_ms": 15000,
                            "return_state": "standard",
                        },
                    )
                    if not nav_env.get("ok"):
                        log_step("NAV", f"Navigation action returned non-ok: {nav_env.get('error')}")
                        break
                    cur_state = nav_env["data"]["state"]

                if not (cur_state.get("in_combat") and cur_state.get("screen") == "combat"):
                    log_step("NAV", f"Not in combat after {nav_steps} nav steps (screen={cur_state.get('screen')}); jumping via start_encounter...")
                    enc_cat = await call_json(session, "sts2_catalog", {"kind": "encounters", "limit": 50})
                    if not enc_cat.get("ok") or not enc_cat["data"]["items"]:
                        raise SmokeTestFailure(f"Could not list encounters for fallback: {enc_cat}")
                    weak_enc = next(
                        (
                            e
                            for e in enc_cat["data"]["items"]
                            if (e.get("metadata") or {}).get("room_type") == "monster"
                            and (e.get("metadata") or {}).get("is_weak")
                        ),
                        enc_cat["data"]["items"][0],
                    )
                    enc_env = await call_json(
                        session,
                        "sts2_debug",
                        {
                            "mode": "helper",
                            "helper": "start_encounter",
                            "params": {"encounter_id": weak_enc["id"]},
                            "wait_for_idle": True,
                            "timeout_ms": 15000,
                        },
                    )
                    if not enc_env.get("ok"):
                        raise SmokeTestFailure(f"start_encounter failed: {enc_env}")
                    # Wait briefly for combat startup to settle
                    await call_json(session, "sts2_act", {"action": "wait_idle", "timeout_ms": 10000})

                # ----------------------------------------------------------
                # 8. In Combat: Full State, Optimistic Concurrency, Debug, Scene, Screenshot, Actions
                # ----------------------------------------------------------
                full_state_env = await call_json(session, "sts2_state", {"detail": "full"})
                if not full_state_env.get("ok"):
                    raise SmokeTestFailure(f"sts2_state(detail='full') failed: {full_state_env}")
                full_state = full_state_env["data"]
                sv_combat = int(full_state_env.get("state_version", 0))

                if full_state.get("screen") != "combat" or not full_state.get("in_combat"):
                    raise SmokeTestFailure(
                        f"Expected active combat screen, got screen={full_state.get('screen')} in_combat={full_state.get('in_combat')}"
                    )

                combat = full_state["combat"]
                run_obj = full_state["run"]
                assert_checks = [
                    (full_state.get("is_idle") is True, f"combat is_idle expected True, got {full_state.get('is_idle')}"),
                    (combat["round"] >= 1, f"combat.round expected >= 1, got {combat['round']}"),
                    (combat["player"]["hp"] > 0, f"player hp expected > 0, got {combat['player']['hp']}"),
                    (isinstance(combat["hand"], list) and len(combat["hand"]) > 0, f"hand expected non-empty, got {combat['hand']}"),
                    (isinstance(combat["piles"]["draw"], list), "detail='full' expected combat.piles.draw list"),
                    (isinstance(combat["piles"]["discard"], list), "detail='full' expected combat.piles.discard list"),
                    (isinstance(combat["piles"]["exhaust"], list), "detail='full' expected combat.piles.exhaust list"),
                    (isinstance(run_obj["deck"], list) and len(run_obj["deck"]) > 0, "detail='full' expected non-empty run.deck"),
                    (isinstance(run_obj["relics"], list), "expected run.relics list"),
                    (isinstance(run_obj["potions"], list), "expected run.potions list"),
                    (isinstance(combat["enemies"], list) and len(combat["enemies"]) > 0, "expected >= 1 combat enemy"),
                    (any(e.get("is_alive") and e.get("is_targetable") for e in combat["enemies"]), "expected live targetable enemy"),
                    (isinstance(full_state.get("legal_actions"), list) and len(full_state["legal_actions"]) > 0, "expected legal_actions"),
                ]
                for cond, msg in assert_checks:
                    if not cond:
                        raise SmokeTestFailure(msg)

                enemies_desc = [
                    f"{e['name']}({e['hp']}/{e['max_hp']}, intent={e.get('intent')})"
                    for e in combat["enemies"]
                ]
                hand_desc = ", ".join(c["name"] for c in combat["hand"])
                log_step(
                    "COMBAT",
                    f"round={combat['round']} | player={combat['player']['hp']}/{combat['player']['max_hp']}HP "
                    f"E={combat['player']['energy']}/{combat['player']['max_energy']} | "
                    f"hand={len(combat['hand'])} ([{hand_desc}]) | "
                    f"piles=({combat['piles']['draw_count']}/{combat['piles']['discard_count']}/{combat['piles']['exhaust_count']}) | "
                    f"enemies={enemies_desc}",
                )

                # Verify optimistic concurrency guard (STATE_VERSION_MISMATCH)
                stale_env = await call_json(
                    session,
                    "sts2_act",
                    {
                        "action": "wait_idle",
                        "expected_state_version": 0,
                        "return_state": "none",
                    },
                )
                if stale_env.get("ok") or (stale_env.get("error") or {}).get("code") != "STATE_VERSION_MISMATCH":
                    raise SmokeTestFailure(f"Expected STATE_VERSION_MISMATCH for stale version 0, got: {stale_env}")
                log_step("CONCURRENCY", f"Verified expected_state_version guard (0 != {sv_combat} -> STATE_VERSION_MISMATCH)")

                # Verify sts2_scene in live combat (general tree + Spine search)
                scene_root_env = await call_json(
                    session,
                    "sts2_scene",
                    {"mode": "inspect", "path": "/root", "max_depth": 3, "include_props": True, "max_nodes": 200},
                )
                if not scene_root_env.get("ok") or scene_root_env["data"].get("node_count", 0) <= 0:
                    raise SmokeTestFailure(f"sts2_scene(/root) failed: {scene_root_env}")

                spine_scene_env = await call_json(
                    session,
                    "sts2_scene",
                    {
                        "mode": "inspect",
                        "path": "/root",
                        "max_depth": 12,
                        "filter": "Spine",
                        "include_props": True,
                        "max_nodes": 500,
                    },
                )
                if not spine_scene_env.get("ok"):
                    raise SmokeTestFailure(f"sts2_scene(filter='Spine') failed: {spine_scene_env}")
                spine_nodes = collect_nodes_matching(
                    spine_scene_env["data"].get("tree"),
                    lambda n: "spine" in (f"{n.get('name','')} {n.get('godot_class','')} {n.get('csharp_type','')}").lower(),
                )
                spine_with_anim = [n for n in spine_nodes if n.get("animation")]
                log_step(
                    "SCENE",
                    f"/root depth=3 nodes={scene_root_env['data']['node_count']} | "
                    f"Spine filter hits={len(spine_nodes)} (with animation info={len(spine_with_anim)})",
                )
                if spine_with_anim:
                    sample_spine = spine_with_anim[0]
                    log_step(
                        "SCENE",
                        f"Sample Spine node: {sample_spine['path']} | anim={sample_spine['animation']}",
                    )
                summary["spine_nodes_found"] = len(spine_nodes)

                # Verify sts2_screenshot (focusless Viewport PNG capture!) while in combat
                shot_path = Path(args.screenshot_out).resolve()
                shot_path.parent.mkdir(parents=True, exist_ok=True)
                if shot_path.exists():
                    shot_path.unlink()

                shot_raw = await session.call_tool(
                    "sts2_screenshot",
                    {"path": str(shot_path), "return_image": True},
                )
                shot_env = parse_tool_json(shot_raw, "sts2_screenshot")
                if not shot_env.get("ok"):
                    raise SmokeTestFailure(f"sts2_screenshot failed: {shot_env}")

                img_blocks = [b for b in shot_raw.content if isinstance(b, ImageContent)]
                if not img_blocks:
                    raise SmokeTestFailure("sts2_screenshot(return_image=True) did not return an MCP ImageContent block!")
                img_mime = getattr(img_blocks[0], "mime_type", None) or getattr(img_blocks[0], "mimeType", None)
                if img_mime != "image/png":
                    raise SmokeTestFailure(f"Expected mime_type='image/png', got {img_mime}")
                decoded_inline = base64.b64decode(img_blocks[0].data)
                if not decoded_inline.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise SmokeTestFailure("Inline MCP ImageContent is not a valid PNG!")

                saved_shot_path = Path(shot_env["data"]["path"])
                png_info = verify_png_non_blank(saved_shot_path)
                log_step(
                    "SCREENSHOT",
                    f"Focusless Viewport PNG verified! path={saved_shot_path} | "
                    f"{png_info['width']}x{png_info['height']} | {png_info['bytes']} bytes | "
                    f"unique_rgb={png_info['unique_rgb_samples']} | non_black={png_info['non_black_ratio']} | "
                    f"inline_mcp_image={len(decoded_inline)} bytes",
                )
                summary["screenshot"] = {"path": str(saved_shot_path), **png_info}

                if args.copy_screenshot:
                    copy_dest = Path(args.copy_screenshot).resolve()
                    copy_dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(saved_shot_path, copy_dest)
                    log_step("SCREENSHOT", f"Copied verified combat screenshot -> {copy_dest}")
                    summary["copied_screenshot"] = str(copy_dest)

                # Verify sts2_debug helpers & raw DevConsole command
                ts_env = await call_json(
                    session,
                    "sts2_debug",
                    {"mode": "helper", "helper": "set_timescale", "params": {"scale": 2.0}},
                )
                if not ts_env.get("ok"):
                    raise SmokeTestFailure(f"set_timescale failed: {ts_env}")
                timescale_changed = True

                energy_env = await call_json(
                    session,
                    "sts2_debug",
                    {"mode": "helper", "helper": "set_energy", "params": {"energy": 6}},
                )
                if not energy_env.get("ok") or energy_env["data"]["details"].get("energy") != 6:
                    raise SmokeTestFailure(f"set_energy(6) failed: {energy_env}")

                # Spawn a playable card into hand!
                hand_before = len(combat["hand"])
                spawn_candidate = next(
                    (
                        c
                        for c in candidate_cards
                        if (c.get("metadata") or {}).get("card_type") in ("attack", "skill")
                        and isinstance((c.get("metadata") or {}).get("cost"), int)
                        and 0 <= (c.get("metadata") or {}).get("cost") <= 2
                    ),
                    candidate_cards[0],
                )
                spawn_env = await call_json(
                    session,
                    "sts2_debug",
                    {
                        "mode": "helper",
                        "helper": "spawn_card",
                        "params": {"card_id": spawn_candidate["id"], "pile": "hand", "count": 1},
                    },
                )
                if not spawn_env.get("ok"):
                    raise SmokeTestFailure(f"spawn_card({spawn_candidate['id']}) failed: {spawn_env}")

                # Raw DevConsole command
                console_env = await call_json(
                    session,
                    "sts2_debug",
                    {"mode": "console", "command": "block 5"},
                )
                if not console_env.get("ok") or not console_env["data"].get("success"):
                    raise SmokeTestFailure(f"Raw DevConsole 'block 5' failed: {console_env}")

                post_dbg_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]
                post_dbg_combat = post_dbg_state["combat"]
                if len(post_dbg_combat["hand"]) < hand_before + 1:
                    raise SmokeTestFailure(
                        f"Expected hand size >= {hand_before + 1} after spawn_card, got {len(post_dbg_combat['hand'])}"
                    )
                if post_dbg_combat["player"]["block"] < 5:
                    raise SmokeTestFailure(
                        f"Expected player block >= 5 after DevConsole 'block 5', got {post_dbg_combat['player']['block']}"
                    )
                log_step(
                    "DEBUG",
                    f"set_timescale=2.0, set_energy=6, spawn_card={spawn_candidate['id']} "
                    f"(hand {hand_before}->{len(post_dbg_combat['hand'])}), "
                    f"console('block 5')='{console_env['data']['output']}' (block={post_dbg_combat['player']['block']})",
                )

                # Verify sts2_act: play_card (test both Self/non-targeted AND AnyEnemy if available!) + end_turn
                play_actions = [a for a in post_dbg_state.get("legal_actions", []) if a.get("action") == "play_card"]
                if not play_actions:
                    raise SmokeTestFailure(f"No playable card found in legal_actions: {post_dbg_state.get('legal_actions')}")

                # 1) Play a basic Self/non-targeted card first (e.g. Defend), or fallback to first playable
                hand_by_idx = {c["index"]: c for c in post_dbg_combat["hand"]}
                chosen_play = next(
                    (
                        a
                        for a in play_actions
                        if hand_by_idx.get(a["params"].get("card_index"), {}).get("rarity") == "basic"
                        and "target_index" not in a["params"]
                    ),
                    next(
                        (
                            a
                            for a in play_actions
                            if hand_by_idx.get(a["params"].get("card_index"), {}).get("rarity") == "basic"
                        ),
                        play_actions[0],
                    ),
                )
                log_step("ACT", f"Playing card #1: {chosen_play['label']} ({chosen_play['params']})")
                play_env = await call_json(
                    session,
                    "sts2_act",
                    {
                        "action": "play_card",
                        "params": chosen_play["params"],
                        "wait_for_idle": True,
                        "timeout_ms": 15000,
                        "return_state": "standard",
                    },
                )
                if not play_env.get("ok") or not play_env["data"]["results"][0]["ok"]:
                    raise SmokeTestFailure(f"play_card #1 failed: {json.dumps(play_env, ensure_ascii=False)}")
                after_play_state = play_env["data"]["state"]
                log_step(
                    "ACT",
                    f"play_card #1 succeeded: '{play_env['data']['results'][0]['message']}' | "
                    f"settled={play_env['data']['settled']} | is_idle={play_env['data']['is_idle']} | "
                    f"screen={after_play_state['screen']}",
                )

                # If playing the card opened a choice overlay (e.g. hand_select), resolve it
                if after_play_state.get("overlay"):
                    ov = after_play_state["overlay"]
                    opts = ov.get("options") or []
                    if ov.get("type") in ("hand_select", "card_select", "card_choice") and opts:
                        await call_json(
                            session,
                            "sts2_act",
                            {
                                "action": "choose_cards",
                                "params": {"indices": [opts[0]["index"]], "confirm": True},
                                "wait_for_idle": True,
                                "timeout_ms": 10000,
                            },
                        )
                        after_play_state = (await call_json(session, "sts2_state", {"detail": "standard"}))["data"]

                # 2) Also play an enemy-targeted attack card if still in combat (verifies AnyEnemy targeting path)
                if after_play_state.get("in_combat") and after_play_state.get("screen") == "combat":
                    enemy_play_actions = [
                        a
                        for a in after_play_state.get("legal_actions", [])
                        if a.get("action") == "play_card" and "target_index" in (a.get("params") or {})
                    ]
                    if enemy_play_actions:
                        hand2 = {c["index"]: c for c in (after_play_state.get("combat") or {}).get("hand", [])}
                        chosen_atk = next(
                            (
                                a
                                for a in enemy_play_actions
                                if hand2.get(a["params"].get("card_index"), {}).get("rarity") == "basic"
                            ),
                            enemy_play_actions[0],
                        )
                        log_step("ACT", f"Playing card #2 (targeted): {chosen_atk['label']} ({chosen_atk['params']})")
                        play2_env = await call_json(
                            session,
                            "sts2_act",
                            {
                                "action": "play_card",
                                "params": chosen_atk["params"],
                                "wait_for_idle": True,
                                "timeout_ms": 15000,
                                "return_state": "standard",
                            },
                        )
                        if not play2_env.get("ok") or not play2_env["data"]["results"][0]["ok"]:
                            raise SmokeTestFailure(f"play_card #2 failed: {json.dumps(play2_env, ensure_ascii=False)}")
                        after_play_state = play2_env["data"]["state"]
                        log_step(
                            "ACT",
                            f"play_card #2 succeeded: '{play2_env['data']['results'][0]['message']}' | "
                            f"settled={play2_env['data']['settled']} | is_idle={play2_env['data']['is_idle']}",
                        )

                if after_play_state.get("in_combat") and after_play_state.get("screen") == "combat":
                    round_before = after_play_state["combat"]["round"]
                    log_step("ACT", f"Ending turn (current round={round_before})...")
                    end_env = await call_json(
                        session,
                        "sts2_act",
                        {
                            "action": "end_turn",
                            "wait_for_idle": True,
                            "timeout_ms": 20000,
                            "return_state": "standard",
                        },
                    )
                    if not end_env.get("ok"):
                        raise SmokeTestFailure(f"end_turn failed: {json.dumps(end_env, ensure_ascii=False)}")
                    after_end = end_env["data"]["state"]
                    if after_end.get("in_combat") and after_end.get("combat"):
                        round_after = after_end["combat"]["round"]
                        if round_after <= round_before:
                            raise SmokeTestFailure(
                                f"Expected combat round to advance after end_turn ({round_before} -> {round_after})"
                            )
                        log_step(
                            "ACT",
                            f"end_turn settled! round {round_before} -> {round_after} | "
                            f"player_hp={after_end['combat']['player']['hp']} | is_idle={after_end['is_idle']}",
                        )
                    else:
                        log_step("ACT", f"end_turn completed combat -> screen={after_end.get('screen')}")
                else:
                    log_step("ACT", f"Combat already ended after play_card -> screen={after_play_state.get('screen')}")

                # ----------------------------------------------------------
                # 9. Verify Zero Bridge Exceptions Since Baseline
                # ----------------------------------------------------------
                post_logs_env = await call_json(
                    session,
                    "sts2_logs",
                    {
                        "source": "bridge",
                        "since_seq": baseline_seq,
                        "limit": 200,
                        "level": "error,exception",
                    },
                )
                if not post_logs_env.get("ok"):
                    raise SmokeTestFailure(f"Final sts2_logs check failed: {post_logs_env}")
                new_errors = post_logs_env["data"].get("entries", [])
                bridge_errors = [
                    e
                    for e in new_errors
                    if any(
                        tok in (f"{e.get('category','')} {e.get('message','')} {e.get('stack_trace','')}").lower()
                        for tok in _BRIDGE_ERROR_TOKENS
                    )
                ]
                if bridge_errors:
                    raise SmokeTestFailure(f"Bridge logged {len(bridge_errors)} error/exception entries: {bridge_errors}")
                log_step("LOGS", f"Final error/exception check: total_new_errors={len(new_errors)}, bridge_errors=0")
                if new_errors:
                    log_step("LOGS", f"Non-bridge game/mod errors observed: {new_errors[:3]}")

                # Restore timescale and abandon the unsaved test run cleanly
                await call_json(
                    session,
                    "sts2_debug",
                    {"mode": "helper", "helper": "set_timescale", "params": {"scale": 1.0}},
                )
                timescale_changed = False

                abandon_env = await call_json(
                    session,
                    "sts2_act",
                    {"action": "abandon_run", "wait_for_idle": True, "timeout_ms": 15000, "return_state": "summary"},
                )
                if not abandon_env.get("ok"):
                    raise SmokeTestFailure(f"abandon_run failed: {abandon_env}")
                log_step(
                    "CLEANUP",
                    f"abandon_run succeeded -> screen={(abandon_env['data'].get('state') or {}).get('screen')}",
                )

                log_step("PASS", "ALL LIVE SMOKE TEST CHECKS PASSED!")
                print("\nSUMMARY_JSON=" + json.dumps(summary, ensure_ascii=False), flush=True)
                return 0

            except Exception as exc:
                log_step("FAIL", f"{type(exc).__name__}: {exc}")
                traceback.print_exc()
                # Dump recent bridge + godot errors for immediate diagnosis
                try:
                    diag = await call_json(session, "sts2_logs", {"source": "both", "errors_only": True, "limit": 30})
                    print("\nDIAGNOSTIC_LOGS=" + json.dumps(diag, ensure_ascii=False, indent=2), flush=True)
                except Exception:
                    pass
                return 1

            finally:
                if timescale_changed and (args.keep_running or not launched_by_script):
                    try:
                        await call_json(
                            session,
                            "sts2_debug",
                            {"mode": "helper", "helper": "set_timescale", "params": {"scale": 1.0}},
                        )
                    except Exception:
                        pass

                if launched_by_script and not args.keep_running:
                    log_step("CLEANUP", f"Stopping SlayTheSpire2.exe launched by smoke test (pid={launched_pid})...")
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
        description="Live end-to-end smoke test for Slay the Spire 2 MCP server & C# bridge."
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
        help="Optional custom mod ID to verify in catalog and pull test cards from.",
    )
    parser.add_argument(
        "--character",
        default=None,
        help="Character ID to start run with (default: mod character if --mod is set, else IRONCLAD).",
    )
    parser.add_argument(
        "--seed",
        default="MCPSMOKE01",
        help="Deterministic seed for test run (default: MCPSMOKE01).",
    )
    parser.add_argument(
        "--launch-timeout",
        type=float,
        default=90.0,
        help="Seconds to wait for bridge readiness after launch (default: 90).",
    )
    parser.add_argument(
        "--screenshot-out",
        default=str(DEFAULT_SCREENSHOT_PATH),
        help="Output path for verified combat screenshot PNG.",
    )
    parser.add_argument(
        "--copy-screenshot",
        default=None,
        help="Optional secondary destination to copy the verified combat screenshot PNG.",
    )
    parser.add_argument(
        "--sts2-mcp-exe",
        default=str(DEFAULT_MCP_EXE),
        help="Path to sts2-mcp.exe entry point.",
    )
    parser.add_argument(
        "--keep-running",
        action="store_true",
        help="Leave SlayTheSpire2.exe running after the test finishes.",
    )
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    exit_code = asyncio.run(run_smoke_test(args))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
