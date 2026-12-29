r"""Standalone character/mod card regression harness for Slay the Spire 2 (v0.4.1 / Protocol v1.3).

Runs offline `api-check` & `pck-audit` (via `Sts2Inspector.exe`), launches or reuses a live STS2
instance with `Sts2McpBridge`, runs `/mod/diagnose` (localization + Harmony patch/conflict
audit), captures a pre-test `/perf` baseline, starts an unsaved combat (`should_save: false`),
iterates through every custom mod card (or vanilla character card pool when `--mod` is omitted),
asserts zero new runtime exceptions per card, attaches per-card `/events` combat traces on
failure, checks post-test `/perf` orphan-node leak delta, inspects Spine animations & captures
screenshots, and writes both Markdown and JSON reports.

Usage (PowerShell, from repository root):
    # Test vanilla IRONCLAD card pool (first 15 cards):
    .\server\.venv\Scripts\python.exe .\scripts\mod_card_tester.py --character IRONCLAD --max-cards 15

    # Test a custom character mod:
    .\server\.venv\Scripts\python.exe .\scripts\mod_card_tester.py `
        --mod SampleMod --character CHARACTER.SAMPLE_HERO
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import struct
import sys
import time
import traceback
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SRC = REPO_ROOT / "server" / "src"
if str(SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(SERVER_SRC))

from sts2_mcp.bridge_client import BridgeClient
from sts2_mcp.code_inspector import CodeInspector
from sts2_mcp.config import ServerConfig
from sts2_mcp.process_manager import ProcessManager, find_game_processes, is_pid_running

DEFAULT_REPORT_DIR = REPO_ROOT / "reports" / "mod_card_tester"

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


def _extract_log_errors(logs_res: dict[str, Any], context: str) -> list[dict[str, Any]]:
    """Extract error entries from GET /logs; record an explicit error if GET /logs failed."""
    if not logs_res.get("ok"):
        return [
            {
                "category": "Sts2McpBridge.LogAudit",
                "level": "error",
                "message": f"GET /logs audit failed ({context}): {logs_res.get('error') or 'unknown error'}",
            }
        ]
    entries = (logs_res.get("data") or {}).get("entries")
    if not isinstance(entries, list):
        return [
            {
                "category": "Sts2McpBridge.LogAudit",
                "level": "error",
                "message": f"GET /logs returned malformed response ({context}): missing entries list.",
            }
        ]
    return entries


def log_msg(tag: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


@dataclass
class CardTestResult:
    card_id: str
    name: str
    card_type: str
    rarity: str
    cost: Any
    target_type: str
    status: str  # passed | skipped_unplayable | spawn_failed | play_failed | error
    elapsed_ms: int = 0
    overlays_resolved: list[str] = field(default_factory=list)
    unplayable_reason: str | None = None
    unplayable_preventer: str | None = None
    message: str = ""
    new_errors: list[dict[str, Any]] = field(default_factory=list)
    event_count: int = 0
    events_trace: list[dict[str, Any]] = field(default_factory=list)


def verify_png_basic(path: Path) -> dict[str, Any]:
    """Pure-stdlib PNG validator returning width, height, bytes, and non-blank flag."""
    if not path.is_file():
        return {"valid": False, "error": f"File missing: {path}"}
    raw = path.read_bytes()
    if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return {"valid": False, "error": f"Invalid PNG header ({len(raw)} bytes)"}
    pos = 8
    width = height = 0
    idat: list[bytes] = []
    while pos + 8 <= len(raw):
        chunk_len, chunk_type = struct.unpack(">I4s", raw[pos : pos + 8])
        pos += 8
        chunk_data = raw[pos : pos + chunk_len]
        pos += chunk_len + 4
        if chunk_type == b"IHDR":
            width, height = struct.unpack(">II", chunk_data[:8])
        elif chunk_type == b"IDAT":
            idat.append(chunk_data)
        elif chunk_type == b"IEND":
            break
    if width <= 0 or height <= 0:
        return {"valid": False, "error": f"Bad dimensions {width}x{height}"}
    decompressed = zlib.decompress(b"".join(idat))
    unique_samples = len(set(decompressed[:: max(1, len(decompressed) // 2048)]))
    return {
        "valid": unique_samples > 2,
        "width": width,
        "height": height,
        "bytes": len(raw),
        "unique_samples": unique_samples,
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


async def call_mod_diagnose(bridge: BridgeClient, mod_id: str) -> dict[str, Any]:
    return await bridge.mod_diagnose(mod_id=mod_id)


async def call_screenshot(
    bridge: BridgeClient,
    *,
    path: str,
    crop_node_path: str | None = None,
    crop_rect: dict[str, int] | None = None,
) -> dict[str, Any]:
    return await bridge.screenshot(
        path=path,
        crop_node_path=crop_node_path,
        crop_rect=crop_rect,
        include_base64=False,
    )


_TRANSIENT_OVERLAY_TYPES = {
    "hand_select",
    "card_select",
    "card_choice",
    "card_reward",
    "rewards",
    "modal",
}


async def resolve_active_overlays(
    bridge: BridgeClient,
    state: dict[str, Any],
    *,
    max_steps: int = 6,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve transient card/hand selection, reward, or modal overlays opened during testing (never leaves room overlays)."""
    resolved: list[str] = []
    cur = state
    for _ in range(max_steps):
        overlay = cur.get("overlay") or {}
        ov_type = overlay.get("type")
        screen = cur.get("screen")
        if ov_type not in _TRANSIENT_OVERLAY_TYPES:
            if screen not in ("overlay", "card_reward", "rewards"):
                break
            if not ov_type or ov_type == "none":
                break

        options = overlay.get("options") or []
        enabled = [o for o in options if o.get("enabled", True)]
        resolved.append(str(ov_type or screen))

        action: str | None = None
        params: dict[str, Any] = {}

        if ov_type in ("hand_select", "card_select", "card_choice"):
            min_sel = max(0, int(overlay.get("min_select") or 0))
            max_sel = max(min_sel, int(overlay.get("max_select") or max(1, min_sel)))
            selected = set(int(i) for i in (overlay.get("selected_indices") or []))
            target_n = min(max(1, min_sel), max_sel, len(enabled)) if enabled else 0
            if target_n > 0:
                if len(selected) >= target_n:
                    action, params = "choose_cards", {"indices": [], "confirm": True}
                else:
                    unpicked = [o for o in enabled if int(o["index"]) not in selected] or enabled
                    need = max(1, target_n - len(selected))
                    action = "choose_cards"
                    params = {"indices": [int(o["index"]) for o in unpicked[:need]], "confirm": True}
            elif overlay.get("can_skip"):
                action, params = "skip", {}
            elif overlay.get("can_proceed"):
                action, params = "proceed", {}
            elif overlay.get("can_cancel"):
                action, params = "choose_cards", {"indices": [], "cancel": True}
        elif ov_type == "card_reward" or screen == "card_reward":
            if overlay.get("can_skip"):
                action, params = "skip", {}
            elif enabled:
                action, params = "choose_cards", {"indices": [int(enabled[0]["index"])], "confirm": True}
        elif ov_type == "rewards" or screen == "rewards":
            if overlay.get("can_proceed"):
                action, params = "proceed", {}
            elif enabled:
                action, params = "choose_option", {"index": int(enabled[0]["index"])}
        elif overlay.get("can_proceed"):
            action, params = "proceed", {}
        elif overlay.get("can_skip"):
            action, params = "skip", {}
        elif enabled:
            action, params = "choose_option", {"index": int(enabled[0]["index"])}
        else:
            break

        if not action:
            break

        res = await bridge.act(
            action=action,
            params=params,
            wait_for_idle=True,
            timeout_ms=12000,
            return_state="standard",
        )
        next_st = (res.get("data") or {}).get("state")
        if next_st is None:
            st_env = await bridge.state(detail="standard")
            next_st = st_env.get("data") if st_env.get("ok") else cur
        cur = next_st or cur

    return cur, resolved


async def ensure_combat_ready(
    bridge: BridgeClient,
    *,
    character_id: str,
    seed: str,
    encounter_id: str,
    force_restart_combat: bool = False,
) -> dict[str, Any]:
    """Guarantee an active, healthy combat with room in hand, high energy, and alive enemy."""
    st_env = await bridge.state(detail="standard")
    state = st_env.get("data") if st_env.get("ok") else {}

    # Clear any stray overlays first
    if state and (state.get("overlay") or {}).get("type"):
        state, _ = await resolve_active_overlays(bridge, state)

    # Restart run if we died or dropped out of run
    if not state or not state.get("in_run") or state.get("screen") in ("game_over", "victory", "main_menu"):
        if state and state.get("screen") in ("game_over", "victory"):
            await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="none")
        start_res = await bridge.act(
            action="start_run",
            params={
                "character_id": character_id,
                "seed": seed,
                "ascension": 0,
                "should_save": False,
                "force": True,
            },
            wait_for_idle=True,
            timeout_ms=25000,
            return_state="standard",
        )
        if not start_res.get("ok"):
            raise RuntimeError(f"start_run failed: {start_res.get('error')}")
        state = (start_res.get("data") or {}).get("state") or (await bridge.state(detail="standard")).get("data")

    combat = (state or {}).get("combat") or {}
    alive_enemies = [e for e in (combat.get("enemies") or []) if e.get("is_alive") and e.get("is_targetable")]
    hand_len = len(combat.get("hand") or [])

    need_combat = (
        force_restart_combat
        or not (state or {}).get("in_combat")
        or (state or {}).get("screen") != "combat"
        or len(alive_enemies) == 0
        or hand_len >= 9
    )

    if need_combat:
        enc_res = await bridge.debug_helper(
            "start_encounter",
            params={"encounter_id": encounter_id},
            wait_for_idle=True,
            timeout_ms=15000,
        )
        if not enc_res.get("ok"):
            raise RuntimeError(f"start_encounter({encounter_id}) failed: {enc_res.get('error')}")
        await bridge.act(action="wait_idle", timeout_ms=10000, return_state="none")
        st_env = await bridge.state(detail="standard")
        state = st_env.get("data") if st_env.get("ok") else {}
        combat = (state or {}).get("combat") or {}
        alive_enemies = [e for e in (combat.get("enemies") or []) if e.get("is_alive") and e.get("is_targetable")]

    # Heal player if below 70% HP
    player = combat.get("player") or {}
    hp = int(player.get("hp") or 0)
    max_hp = max(1, int(player.get("max_hp") or 1))
    if hp < int(max_hp * 0.7):
        await bridge.debug_helper("heal_full", wait_for_idle=True, timeout_ms=5000)

    # Top up combat energy to 10
    await bridge.debug_helper("set_energy", params={"energy": 10}, wait_for_idle=True, timeout_ms=5000)

    # Keep primary target enemy sturdy so cards don't constantly end combat
    if alive_enemies:
        first_enemy = alive_enemies[0]
        if int(first_enemy.get("hp") or 0) < 250:
            await bridge.debug_helper(
                "set_hp",
                params={"target": "enemy", "enemy_index": int(first_enemy["index"]), "hp": 500, "max_hp": 500},
                wait_for_idle=True,
                timeout_ms=5000,
            )

    st_env = await bridge.state(detail="standard")
    return st_env.get("data") or {}


def render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    diag = report.get("mod_diagnostics") or {}
    api_check = report.get("api_check") or {}
    pck_audit = report.get("pck_audit") or {}
    perf = report.get("perf_telemetry") or {}
    counts = report["counts"]
    spine = report.get("spine_inspection") or {}
    shots = report.get("screenshots") or []
    cards = report.get("cards") or []
    loc_issues = diag.get("localization_issues") or []
    harmony_patches = diag.get("harmony_patches") or []

    target_label = meta.get("mod_id") or meta["character_id"]
    lines: list[str] = [
        f"# STS2 Card Regression Report — `{target_label}`",
        "",
        f"- **Generated (UTC):** `{meta['generated_utc']}`",
        f"- **Game Version:** `{meta.get('game_version')}`",
        f"- **Mod ID:** `{meta.get('mod_id') or 'vanilla'}`",
        f"- **Character ID:** `{meta['character_id']}`",
        f"- **Seed:** `{meta['seed']}`",
        f"- **Encounter:** `{meta['encounter_id']}`",
        f"- **Elapsed:** `{meta['elapsed_s']:.2f}s`",
        f"- **Overall Result:** `{'PASS' if report['passed'] else 'FAIL'}`",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Total Cards Discovered | {counts['total_discovered']} |",
        f"| Cards Tested | {counts['tested']} |",
        f"| Passed | {counts['passed']} |",
        f"| Skipped (Unplayable by Design) | {counts['skipped_unplayable']} |",
        f"| Play / Spawn Failures | {counts['play_or_spawn_failed']} |",
        f"| Runtime Exceptions / Errors | {counts['error_cards']} |",
        f"| Bridge Errors | {counts['bridge_errors']} |",
        f"| Localization Issues (`/mod/diagnose`) | {counts['localization_issues']} |",
        f"| Harmony Patches / Multi-Mod Conflicts | {counts['harmony_patches']} / {counts['harmony_conflicts']} |",
        f"| Orphan-Node Delta (`/perf`) | {counts.get('orphan_node_delta', 'N/A')} |",
        f"| Offline `api-check` Compatible | {counts.get('api_check_compatible', 'N/A')} |",
        f"| Offline `pck-audit` Healthy | {counts.get('pck_audit_healthy', 'N/A')} |",
        "",
        "## Offline API-Drift Check (`Sts2Inspector api-check`)",
        "",
    ]
    if api_check.get("skipped"):
        lines.append(f"- **Status:** Skipped (`{api_check.get('reason')}`)")
    elif api_check.get("report"):
        ar = api_check["report"]
        lines.append(f"- **Target:** `{api_check.get('target')}`")
        lines.append(f"- **Compatible:** `{ar.get('compatible')}`")
        lines.append(f"- **Checked Refs:** `{ar.get('checked_refs_count')}` | **Checked Harmony Patches:** `{ar.get('checked_harmony_patches_count')}`")
        lines.append(
            f"- **Missing Types:** `{len(ar.get('missing_types') or [])}` | "
            f"**Missing Members:** `{len(ar.get('missing_members') or [])}` | "
            f"**Broken Harmony Patches:** `{len(ar.get('broken_harmony_patches') or [])}`"
        )
    else:
        lines.append(f"- **Status:** `{api_check.get('message') or api_check.get('error_code') or 'unavailable'}`")

    lines.extend(["", "## Offline PCK Asset Integrity Audit (`Sts2Inspector pck-audit`)", ""])
    if pck_audit.get("skipped"):
        lines.append(f"- **Status:** Skipped (`{pck_audit.get('reason')}`)")
    elif pck_audit.get("report"):
        pr = pck_audit["report"]
        lines.append(f"- **Target:** `{pck_audit.get('target')}`")
        lines.append(
            f"- **Healthy:** `{pr.get('healthy')}` | **Errors:** `{pr.get('error_count', 0)}` | "
            f"**Warnings:** `{pr.get('warning_count', 0)}` | **Total Entries:** `{pr.get('total_entries', 0)}`"
        )
    else:
        lines.append(f"- **Status:** `{pck_audit.get('message') or pck_audit.get('error_code') or 'unavailable'}`")

    lines.extend(
        [
            "",
            "## Mod Diagnostics (`/mod/diagnose`)",
            "",
            f"- **Healthy:** `{diag.get('healthy')}`",
        ]
    )
    for m in diag.get("mods") or []:
        lines.append(
            f"- **Mod `{m.get('id')}`** (`{m.get('version')}`): loaded=`{m.get('loaded')}`, "
            f"load_errors=`{len(m.get('load_errors') or [])}`, entities=`{json.dumps(m.get('entity_counts') or {})}`"
        )
    if loc_issues:
        lines.extend(
            [
                "",
                "### Localization Issues",
                "",
                "| Kind | Entity ID | Field | Issue Type | Message |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for li in loc_issues[:100]:
            msg = str(li.get("message") or "").replace("|", "\\|")
            lines.append(
                f"| `{li.get('kind')}` | `{li.get('id')}` | `{li.get('field')}` | `{li.get('issue_type')}` | {msg} |"
            )
    else:
        lines.append("- **Localization Issues:** None (0)")

    lines.extend(["", "### Harmony Patch & Conflict Audit", ""])
    if harmony_patches:
        lines.extend(
            [
                f"- **Patched Methods:** `{len(harmony_patches)}` | **Multi-Mod Conflicts:** `{diag.get('harmony_conflict_count', 0)}`",
                "",
                "| Target Type | Method | Owners | Pre/Post/Trans/Fin | Conflict |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for hp in harmony_patches[:100]:
            owners = ", ".join(hp.get("owners") or [])
            counts_s = f"{hp.get('prefix_count', 0)}/{hp.get('postfix_count', 0)}/{hp.get('transpiler_count', 0)}/{hp.get('finalizer_count', 0)}"
            conflict_flag = "**YES**" if hp.get("has_multi_mod_conflict") else "no"
            lines.append(
                f"| `{hp.get('target_type')}` | `{hp.get('target_method')}` | {owners} | {counts_s} | {conflict_flag} |"
            )
    else:
        lines.append("- **Harmony Patches Audited:** 0")

    lines.extend(["", "## Runtime Performance & Leak Telemetry (`/perf`)", ""])
    perf_base = perf.get("baseline") or {}
    perf_post = perf.get("post") or {}
    perf_delta = perf.get("delta") or {}
    if perf_post:
        lines.extend(
            [
                f"- **FPS:** `{perf_post.get('fps')}` | **Nodes:** `{perf_base.get('node_count')} -> {perf_post.get('node_count')}` (delta `{perf_delta.get('node_delta')}`)",
                f"- **Orphan Nodes:** `{perf_base.get('orphan_node_count')} -> {perf_post.get('orphan_node_count')}` (delta `{perf_delta.get('orphan_node_delta')}`, threshold `{perf.get('max_orphan_delta')}`)",
                f"- **GC Heap Delta:** `{perf_delta.get('gc_heap_delta_bytes')}` bytes | **Working Set Delta:** `{perf_delta.get('working_set_delta_bytes')}` bytes",
            ]
        )
        if perf.get("orphan_leak_warning"):
            lines.append(f"- **WARNING:** {perf['orphan_leak_warning']}")
    else:
        lines.append("- `/perf` telemetry not available.")

    lines.extend(
        [
            "",
            "## Spine Animation Inspection & Screenshots",
            "",
            f"- **Spine Nodes Found:** `{spine.get('spine_node_count', 0)}`",
        ]
    )
    if spine.get("sample_node"):
        sn = spine["sample_node"]
        lines.append(f"- **Sample Spine Node:** `{sn.get('path')}`")
        lines.append(f"- **Current Animation:** `{sn.get('current_animation')}`")
        lines.append(f"- **Available Animations:** `{sn.get('animations')}`")
    if spine.get("animation_switch_test"):
        sw = spine["animation_switch_test"]
        lines.append(
            f"- **Animation Switch Test:** `{sw.get('target_animation')}` -> ok=`{sw.get('ok')}`"
        )
    for sh in shots:
        lines.append(
            f"- **Screenshot (`{sh.get('label')}`):** `{sh.get('path')}` "
            f"({sh.get('width')}x{sh.get('height')}, {sh.get('bytes')} bytes, valid=`{sh.get('valid')}`)"
        )

    lines.extend(
        [
            "",
            "## Per-Card Regression Results",
            "",
            "| # | Card ID | Name | Type | Cost | Status | Overlays | Events | Time (ms) | Notes |",
            "| ---: | --- | --- | --- | --- | --- | --- | ---: | ---: | --- |",
        ]
    )
    for idx, c in enumerate(cards, start=1):
        ovs = ", ".join(c.get("overlays_resolved") or []) or "-"
        note = (c.get("message") or c.get("unplayable_reason") or "").replace("|", "\\|").replace("\n", " ")
        if c.get("new_errors"):
            first_err = c["new_errors"][0]
            note = f"ERROR: {first_err.get('exception_type') or first_err.get('level')}: {first_err.get('message', '')[:120]}".replace("|", "\\|")
        lines.append(
            f"| {idx} | `{c['card_id']}` | {c['name']} | {c['card_type']} | {c['cost']} | "
            f"`{c['status']}` | {ovs} | {c.get('event_count', 0)} | {c['elapsed_ms']} | {note} |"
        )

    failed_cards = [c for c in cards if c["status"] in ("error", "spawn_failed", "play_failed")]
    if failed_cards:
        lines.extend(["", "## Failure & Exception Details", ""])
        for fc in failed_cards:
            lines.append(f"### `{fc['card_id']}` ({fc['name']}) — `{fc['status']}`")
            if fc.get("message"):
                lines.append(f"- Message: {fc['message']}")
            for err in fc.get("new_errors") or []:
                lines.append(f"- **[{err.get('level')}]** `{err.get('exception_type')}`: {err.get('message')}")
                if err.get("stack_trace"):
                    lines.append("```text")
                    lines.append(str(err["stack_trace"])[:1500])
                    lines.append("```")
            if fc.get("events_trace"):
                lines.append("- **Combat Events Trace (`/events`):**")
                for ev in fc["events_trace"][:30]:
                    lines.append(f"  - `#{ev.get('seq')}` [R{ev.get('round')}] `{ev.get('kind')}` ({ev.get('actor_name')}): {ev.get('summary')}")
            lines.append("")

    return "\n".join(lines) + "\n"


async def run_mod_card_tester(args: argparse.Namespace) -> int:
    cfg = ServerConfig(bridge_url=args.bridge_url or "")
    proc_mgr = ProcessManager(cfg)
    bridge = BridgeClient(cfg.bridge_url, timeout_s=max(cfg.http_timeout_s, 20.0))

    report_dir = Path(args.report_dir).resolve()
    shots_dir = report_dir / "screenshots"
    report_dir.mkdir(parents=True, exist_ok=True)
    shots_dir.mkdir(parents=True, exist_ok=True)

    launched_by_script = False
    launched_pid: int | None = None
    timescale_changed = False
    started_run = False
    t0 = time.monotonic()

    raw_mod = (args.mod or "").strip()
    is_vanilla_mode = not raw_mod or raw_mod.lower() == "vanilla"
    effective_mod_id = "" if is_vanilla_mode else raw_mod

    try:
        # --------------------------------------------------------------
        # 0. Offline API-Drift Check (Sts2Inspector api-check)
        # --------------------------------------------------------------
        api_check_data: dict[str, Any] = {"skipped": True, "reason": "skipped_by_flag"}
        if not args.skip_api_check:
            inspector = CodeInspector(cfg)
            api_target = effective_mod_id or "Sts2McpBridge"
            log_msg("API_CHECK", f"Running offline Sts2Inspector api-check on '{api_target}'...")
            api_res = await inspector.inspect(mode="api_check", target=api_target)
            if api_res.get("ok") and api_res.get("report"):
                ar = api_res["report"]
                api_check_data = {
                    "skipped": False,
                    "target": api_target,
                    "dll_path": api_res.get("dll_path"),
                    "compatible": bool(ar.get("compatible")),
                    "elapsed_ms": api_res.get("elapsed_ms"),
                    "report": ar,
                }
                log_msg(
                    "API_CHECK",
                    f"target={api_target} | compatible={ar.get('compatible')} | "
                    f"refs={ar.get('checked_refs_count')} | harmony_patches={ar.get('checked_harmony_patches_count')} | "
                    f"missing_types={len(ar.get('missing_types') or [])} | missing_members={len(ar.get('missing_members') or [])} | "
                    f"broken_harmony={len(ar.get('broken_harmony_patches') or [])}",
                )
            elif api_res.get("error_code") == "TARGET_DLL_NOT_FOUND":
                api_check_data = {
                    "skipped": True,
                    "target": api_target,
                    "reason": api_res.get("message") or "no_dll_found",
                }
                log_msg("API_CHECK", f"Skipped api-check for '{api_target}': {api_check_data['reason']}")
            else:
                api_check_data = {
                    "skipped": False,
                    "target": api_target,
                    "compatible": False,
                    "error_code": api_res.get("error_code"),
                    "message": api_res.get("message") or api_res.get("stderr"),
                }
                log_msg("WARN", f"Offline api-check returned error: {api_check_data}")

        # --------------------------------------------------------------
        # 0b. Offline PCK Asset Integrity Audit (Sts2Inspector pck-audit)
        # --------------------------------------------------------------
        pck_audit_data: dict[str, Any] = {"skipped": True, "reason": "no_mod_pck"}
        if not args.skip_pck_audit and effective_mod_id:
            inspector = CodeInspector(cfg)
            mod_pck = inspector.resolve_target_pck(effective_mod_id)
            if mod_pck is not None and mod_pck.is_file():
                log_msg("PCK_AUDIT", f"Running offline Sts2Inspector pck-audit on '{effective_mod_id}' ({mod_pck.name})...")
                pa_res = await inspector.pck_audit(
                    target=effective_mod_id,
                    dll_target=effective_mod_id if inspector.resolve_target_dll(effective_mod_id) else None,
                    as_json=True,
                )
                if pa_res.get("ok") and pa_res.get("report"):
                    pr = pa_res["report"]
                    pck_audit_data = {
                        "skipped": False,
                        "target": effective_mod_id,
                        "pck_path": pa_res.get("pck_path"),
                        "healthy": bool(pr.get("healthy")),
                        "elapsed_ms": pa_res.get("elapsed_ms"),
                        "report": pr,
                    }
                    log_msg(
                        "PCK_AUDIT",
                        f"target={effective_mod_id} | healthy={pr.get('healthy')} | "
                        f"errors={pr.get('error_count', 0)} | warnings={pr.get('warning_count', 0)}",
                    )
                else:
                    pck_audit_data = {
                        "skipped": False,
                        "target": effective_mod_id,
                        "healthy": False,
                        "error_code": pa_res.get("error_code"),
                        "message": pa_res.get("message") or pa_res.get("stderr"),
                    }
                    log_msg("WARN", f"Offline pck-audit returned error: {pck_audit_data}")
            else:
                pck_audit_data = {"skipped": True, "target": effective_mod_id, "reason": "mod_has_no_pck"}
        elif args.skip_pck_audit:
            pck_audit_data = {"skipped": True, "reason": "skipped_by_flag"}

        # --------------------------------------------------------------
        # 1. Reuse Healthy Bridge or Launch SlayTheSpire2.exe
        # --------------------------------------------------------------
        health = await bridge.health(timeout_s=2.5)
        if health.get("ok") and (health.get("data") or {}).get("ready"):
            hdata = health["data"]
            log_msg(
                "INIT",
                f"Reusing live STS2 bridge PID={hdata.get('pid')} | version={hdata.get('game_version')} | "
                f"mods={hdata.get('loaded_mods')}",
            )
        else:
            existing_procs = find_game_processes()
            if existing_procs:
                log_msg(
                    "ERROR",
                    f"SlayTheSpire2.exe is already running (PIDs={[p['pid'] for p in existing_procs]}) "
                    "but Sts2McpBridge is NOT reachable. Close it or restart with Sts2McpBridge enabled.",
                )
                return 2
            if args.no_launch:
                log_msg("ERROR", f"Bridge not reachable at {cfg.bridge_url} and --no-launch was passed.")
                return 2

            settings_path = cfg.resolve_settings_path()
            if settings_path.is_file():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                bak = settings_path.with_name(f"{settings_path.name}.modtest_bak.{stamp}")
                shutil.copy2(settings_path, bak)
                log_msg("SAFETY", f"Backed up settings.save -> {bak}")
                proc_mgr.ensure_mod_enabled(
                    mod_id="Sts2McpBridge",
                    source="mods_directory",
                    enabled=True,
                    backup=False,
                )
                if effective_mod_id and effective_mod_id.lower() != "sts2mcpbridge":
                    proc_mgr.ensure_mod_enabled(
                        mod_id=effective_mod_id,
                        source=None,
                        enabled=True,
                        backup=False,
                    )

            log_msg(
                "LAUNCH",
                f"Launching SlayTheSpire2.exe (renderer={args.renderer}, windowed=True, skip_intro=True)...",
            )
            launch_res = proc_mgr.launch(
                renderer=args.renderer,
                windowed=True,
                skip_intro=True,
                width=1280,
                height=720,
            )
            if not launch_res.get("ok"):
                log_msg("ERROR", f"Launch failed: {launch_res}")
                return 2
            launched_by_script = not bool(launch_res.get("already_running"))
            launched_pid = int(launch_res["pid"]) if launch_res.get("pid") else None
            health = await bridge.wait_for_health(
                timeout_s=args.launch_timeout,
                require_ready=True,
                is_process_alive=(lambda: is_pid_running(launched_pid)) if launched_pid else None,
            )
            if not health.get("ok"):
                log_msg("ERROR", f"Bridge did not become ready: {health.get('error')}")
                return 2
            hdata = health["data"]
            log_msg(
                "LAUNCH",
                f"Bridge ready! PID={hdata.get('pid')} | version={hdata.get('game_version')} | mods={hdata.get('loaded_mods')}",
            )

        game_version = hdata.get("game_version")
        base_logs = await bridge.logs(since_seq=0, limit=1)
        global_baseline_seq = int(((base_logs.get("data") or {}).get("latest_seq")) or 0)

        # --------------------------------------------------------------
        # 2. Run /mod/diagnose Localization & Harmony Patch Audit
        # --------------------------------------------------------------
        log_msg("DIAGNOSE", f"Running /mod/diagnose for '{effective_mod_id or 'all loaded mods'}'...")
        diag_res = await call_mod_diagnose(bridge, effective_mod_id)
        if not diag_res.get("ok"):
            log_msg("ERROR", f"/mod/diagnose failed: {diag_res.get('error')}")
            return 1
        diag_data = diag_res["data"]
        loc_issues = diag_data.get("localization_issues") or []
        harmony_patches = diag_data.get("harmony_patches") or []
        harmony_conflicts = int(diag_data.get("harmony_conflict_count") or 0)
        log_msg(
            "DIAGNOSE",
            f"healthy={diag_data.get('healthy')} | mods_checked={len(diag_data.get('mods') or [])} | "
            f"localization_issues={len(loc_issues)} | harmony_patches={len(harmony_patches)} "
            f"(conflicts={harmony_conflicts}) | summary={diag_data.get('summary')}",
        )

        # --------------------------------------------------------------
        # 3. Discover Character, Target Cards, and Combat Encounter
        # --------------------------------------------------------------
        chars_res = await bridge.catalog("characters", limit=200)
        if not chars_res.get("ok"):
            log_msg("ERROR", f"catalog(characters) failed: {chars_res.get('error')}")
            return 1
        all_chars = chars_res["data"]["items"]

        if is_vanilla_mode:
            requested_char = (args.character or "IRONCLAD").strip()
            q = requested_char.lower()
            matched_char = next(
                (
                    c
                    for c in all_chars
                    if q == str(c.get("id") or "").lower()
                    or q == str(c.get("entry") or "").lower()
                    or q in f"{c.get('id','')} {c.get('entry','')} {c.get('name','')}".lower()
                ),
                None,
            )
            if matched_char is None:
                log_msg("ERROR", f"Character '{requested_char}' not found in catalog: {[c['id'] for c in all_chars]}")
                return 1
            character_id = matched_char["id"]
            char_entry = str(matched_char.get("entry") or character_id.split(".")[-1]).lower()

            cards_res = await bridge.catalog("cards", character_id=character_id, mod_only=False, limit=1000)
            if not cards_res.get("ok"):
                log_msg("ERROR", f"catalog(cards, character_id={character_id}) failed: {cards_res.get('error')}")
                return 1
            target_cards = [c for c in (cards_res["data"]["items"] or []) if not c.get("is_modded")]
            if not target_cards:
                all_cards_res = await bridge.catalog("cards", mod_only=False, limit=1000)
                if all_cards_res.get("ok"):
                    target_cards = [
                        c
                        for c in (all_cards_res["data"]["items"] or [])
                        if not c.get("is_modded")
                        and char_entry in str((c.get("metadata") or {}).get("pool") or "").lower()
                    ]
            if not target_cards:
                log_msg("ERROR", f"No vanilla cards found for character '{character_id}'!")
                return 1
            target_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", char_entry).lower()
        else:
            mod_needle = effective_mod_id.lower()
            if args.character:
                character_id = args.character
            else:
                matched_char = next(
                    (
                        c
                        for c in all_chars
                        if mod_needle in f"{c.get('id','')} {c.get('mod_id','')} {c.get('type_name','')}".lower()
                    ),
                    None,
                )
                if matched_char is None:
                    log_msg("ERROR", f"Could not auto-discover character for mod '{effective_mod_id}'. Pass --character explicitly.")
                    return 1
                character_id = matched_char["id"]

            cards_res = await bridge.catalog("cards", mod_only=True, limit=1000)
            if not cards_res.get("ok"):
                log_msg("ERROR", f"catalog(cards, mod_only=true) failed: {cards_res.get('error')}")
                return 1
            all_mod_cards = cards_res["data"]["items"]
            char_token = character_id.split(".")[-1].lower()
            target_cards = [
                c
                for c in all_mod_cards
                if (
                    mod_needle in str(c.get("mod_id") or "").lower()
                    or mod_needle in str(c.get("id") or "").lower()
                    or mod_needle in str(c.get("type_name") or "").lower()
                    or char_token in str((c.get("metadata") or {}).get("pool") or "").lower()
                )
            ]
            if not target_cards:
                log_msg("ERROR", f"No custom cards found for mod '{effective_mod_id}' / character '{character_id}'!")
                return 1
            target_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", effective_mod_id).lower()

        total_discovered = len(target_cards)
        if args.max_cards and args.max_cards > 0:
            target_cards = target_cards[: args.max_cards]

        enc_res = await bridge.catalog("encounters", limit=200)
        if not enc_res.get("ok") or not enc_res["data"]["items"]:
            log_msg("ERROR", f"catalog(encounters) failed: {enc_res.get('error')}")
            return 1
        encounters = enc_res["data"]["items"]
        if args.encounter:
            encounter_id = args.encounter
        else:
            weak_enc = next(
                (
                    e
                    for e in encounters
                    if (e.get("metadata") or {}).get("room_type") == "monster"
                    and (e.get("metadata") or {}).get("is_weak")
                ),
                next(
                    (e for e in encounters if (e.get("metadata") or {}).get("room_type") == "monster"),
                    encounters[0],
                ),
            )
            encounter_id = weak_enc["id"]

        log_msg(
            "CATALOG",
            f"character={character_id} | mod_cards={total_discovered} (testing {len(target_cards)}) | "
            f"encounter={encounter_id}",
        )

        # --------------------------------------------------------------
        # 4. Start Unsaved Run & Combat
        # --------------------------------------------------------------
        if args.timescale and abs(args.timescale - 1.0) > 1e-3:
            ts_res = await bridge.debug_helper("set_timescale", params={"scale": float(args.timescale)})
            if ts_res.get("ok"):
                timescale_changed = True
                log_msg("SPEED", f"Set timescale={args.timescale:.2f}x")

        start_res = await bridge.act(
            action="start_run",
            params={
                "character_id": character_id,
                "seed": args.seed,
                "ascension": 0,
                "should_save": False,
                "force": True,
            },
            wait_for_idle=True,
            timeout_ms=25000,
            return_state="standard",
        )
        if not start_res.get("ok"):
            log_msg("ERROR", f"start_run failed: {start_res.get('error')}")
            return 1
        started_run = True

        await ensure_combat_ready(
            bridge,
            character_id=character_id,
            seed=args.seed,
            encounter_id=encounter_id,
            force_restart_combat=True,
        )
        log_msg("COMBAT", f"Combat ready for card regression loop ({encounter_id}).")

        # --------------------------------------------------------------
        # 5. Inspect Spine Animations & Capture Visual Screenshots
        # --------------------------------------------------------------
        screenshots_info: list[dict[str, Any]] = []
        spine_info: dict[str, Any] = {"spine_node_count": 0, "sample_node": None, "animation_switch_test": None}

        full_shot_path = shots_dir / f"{target_slug}_combat_full.png"
        shot_res = await call_screenshot(bridge, path=str(full_shot_path))
        if shot_res.get("ok"):
            png_check = verify_png_basic(full_shot_path)
            screenshots_info.append({"label": "combat_full", "path": str(full_shot_path), **png_check})
            log_msg("SCREENSHOT", f"Full combat PNG: {full_shot_path} ({png_check})")

        spine_scene = await bridge.scene(
            path="/root",
            max_depth=12,
            filter_text="Spine",
            include_props=True,
            max_nodes=500,
        )
        if spine_scene.get("ok"):
            spine_nodes = collect_nodes(
                spine_scene["data"].get("tree"),
                lambda n: n.get("godot_class") == "SpineSprite"
                or "spine" in f"{n.get('name','')} {n.get('godot_class','')}".lower(),
            )
            spine_info["spine_node_count"] = len(spine_nodes)
            rich_spine = [
                n for n in spine_nodes if isinstance(n.get("animation"), dict) and (n["animation"].get("animations") or n["animation"].get("current_animation"))
            ]
            if rich_spine:
                # Prefer a player/character spine node if recognizable
                chosen_spine = next(
                    (
                        n
                        for n in rich_spine
                        if any(k in str(n.get("path", "")).lower() for k in ("player", "character", "ally", "creaturevisuals"))
                    ),
                    rich_spine[0],
                )
                anim_obj = chosen_spine.get("animation") or {}
                avail_anims = list(anim_obj.get("animations") or [])
                cur_anim = anim_obj.get("current_animation")
                spine_info["sample_node"] = {
                    "path": chosen_spine.get("path"),
                    "godot_class": chosen_spine.get("godot_class"),
                    "current_animation": cur_anim,
                    "animations": avail_anims,
                    "skin": anim_obj.get("skin"),
                }
                log_msg(
                    "SPINE",
                    f"Found {len(spine_nodes)} Spine nodes | sample={chosen_spine.get('path')} | "
                    f"current={cur_anim} | animations={avail_anims[:8]}",
                )
                alt_anim = next((a for a in avail_anims if a and a != cur_anim), None)
                if alt_anim:
                    sw_res = await bridge.scene_set(
                        path=chosen_spine["path"],
                        property_name="current_animation",
                        value=alt_anim,
                    )
                    spine_info["animation_switch_test"] = {
                        "path": chosen_spine["path"],
                        "target_animation": alt_anim,
                        "ok": bool(sw_res.get("ok")),
                        "result": sw_res.get("data") or sw_res.get("error"),
                    }
                    if sw_res.get("ok"):
                        safe_anim = re.sub(r"[^A-Za-z0-9_-]+", "_", alt_anim)[:32]
                        anim_shot_path = shots_dir / f"{target_slug}_spine_{safe_anim}.png"
                        as_res = await call_screenshot(bridge, path=str(anim_shot_path))
                        if as_res.get("ok"):
                            screenshots_info.append(
                                {"label": f"spine_{safe_anim}", "path": str(anim_shot_path), **verify_png_basic(anim_shot_path)}
                            )
                        if cur_anim:
                            await bridge.scene_set(
                                path=chosen_spine["path"],
                                property_name="current_animation",
                                value=cur_anim,
                            )

        # Also test cropped screenshot on a visible Control node if present
        ctrl_scene = await bridge.scene(path="/root", max_depth=8, visible_only=True, include_props=True, max_nodes=400)
        if ctrl_scene.get("ok"):
            controls = collect_nodes(
                ctrl_scene["data"].get("tree"),
                lambda n: isinstance((n.get("props") or {}).get("global_rect"), dict)
                and 80 <= float((n["props"]["global_rect"]).get("width", 0)) <= 900
                and 80 <= float((n["props"]["global_rect"]).get("height", 0)) <= 600,
            )
            if controls:
                crop_target = controls[0]["path"]
                crop_shot_path = shots_dir / f"{target_slug}_combat_crop.png"
                cr_res = await call_screenshot(bridge, path=str(crop_shot_path), crop_node_path=crop_target)
                if cr_res.get("ok"):
                    c_png = verify_png_basic(crop_shot_path)
                    screenshots_info.append(
                        {
                            "label": "combat_crop",
                            "crop_node_path": crop_target,
                            "path": str(crop_shot_path),
                            **c_png,
                        }
                    )
                    log_msg("SCREENSHOT", f"Cropped PNG ({crop_target}): {c_png}")

        # --------------------------------------------------------------
        # 5b. Capture Pre-Test /perf Baseline for Leak Detection
        # --------------------------------------------------------------
        perf_baseline_res = await bridge.perf(reset_baseline=True, diff_baseline=False)
        perf_baseline = perf_baseline_res.get("data") if perf_baseline_res.get("ok") else None
        if perf_baseline:
            log_msg(
                "PERF",
                f"Baseline captured: fps={perf_baseline.get('fps')} | nodes={perf_baseline.get('node_count')} | "
                f"orphans={perf_baseline.get('orphan_node_count')} | gc_heap={perf_baseline.get('gc_heap_bytes')}",
            )

        async def _collect_card_events(ev_seq_before: int, keep_trace: bool) -> tuple[int, list[dict[str, Any]]]:
            ev_res = await bridge.events(since_seq=ev_seq_before, limit=100)
            if not ev_res.get("ok"):
                return 0, []
            entries = (ev_res.get("data") or {}).get("entries") or []
            if not keep_trace and not args.record_all_events:
                return len(entries), []
            compact_trace = [
                {
                    "seq": e.get("seq"),
                    "round": e.get("round"),
                    "kind": e.get("kind"),
                    "actor_id": e.get("actor_id"),
                    "actor_name": e.get("actor_name"),
                    "summary": e.get("summary"),
                }
                for e in entries
            ]
            return len(entries), compact_trace

        # --------------------------------------------------------------
        # 6. Iterate Through Target Cards
        # --------------------------------------------------------------
        card_results: list[CardTestResult] = []
        for idx, card_item in enumerate(target_cards, start=1):
            c_id = card_item["id"]
            c_name = card_item.get("name") or card_item.get("entry") or c_id
            c_meta = card_item.get("metadata") or {}
            c_type = str(c_meta.get("card_type") or "unknown")
            c_rarity = str(c_meta.get("rarity") or "unknown")
            c_cost = c_meta.get("cost")
            c_target = str(c_meta.get("target_type") or "unknown")

            card_t0 = time.monotonic()
            before_logs = await bridge.logs(since_seq=0, limit=1)
            seq_before = int(((before_logs.get("data") or {}).get("latest_seq")) or 0)
            before_evs = await bridge.events(since_seq=0, limit=1)
            ev_seq_before = int(((before_evs.get("data") or {}).get("latest_seq")) or 0) if before_evs.get("ok") else 0

            try:
                state = await ensure_combat_ready(
                    bridge,
                    character_id=character_id,
                    seed=args.seed,
                    encounter_id=encounter_id,
                )

                # Spawn card into hand
                spawn_res = await bridge.debug_helper(
                    "spawn_card",
                    params={"card_id": c_id, "pile": "hand", "count": 1, "upgraded": args.upgraded},
                    wait_for_idle=True,
                    timeout_ms=8000,
                )
                if not spawn_res.get("ok"):
                    after_errs = await bridge.logs(since_seq=seq_before, limit=100, level="error,exception")
                    new_errs = _extract_log_errors(after_errs, f"spawn_card:{c_id}")
                    ev_cnt, ev_trace = await _collect_card_events(ev_seq_before, keep_trace=True)
                    res_rec = CardTestResult(
                        card_id=c_id,
                        name=c_name,
                        card_type=c_type,
                        rarity=c_rarity,
                        cost=c_cost,
                        target_type=c_target,
                        status="error" if new_errs else "spawn_failed",
                        elapsed_ms=int((time.monotonic() - card_t0) * 1000),
                        message=f"spawn_card failed: {spawn_res.get('error')}",
                        new_errors=new_errs,
                        event_count=ev_cnt,
                        events_trace=ev_trace,
                    )
                    card_results.append(res_rec)
                    log_msg("CARD", f"[{idx}/{len(target_cards)}] {c_id} -> {res_rec.status}: {res_rec.message}")
                    continue

                st_env = await bridge.state(detail="standard")
                state = st_env.get("data") or {}
                combat = state.get("combat") or {}
                hand = combat.get("hand") or []
                spawned = next((c for c in reversed(hand) if c.get("id") == c_id), None)

                if spawned is None:
                    after_errs = await bridge.logs(since_seq=seq_before, limit=100, level="error,exception")
                    new_errs = _extract_log_errors(after_errs, f"spawn_missing:{c_id}")
                    ev_cnt, ev_trace = await _collect_card_events(ev_seq_before, keep_trace=True)
                    res_rec = CardTestResult(
                        card_id=c_id,
                        name=c_name,
                        card_type=c_type,
                        rarity=c_rarity,
                        cost=c_cost,
                        target_type=c_target,
                        status="error" if new_errs else "spawn_failed",
                        elapsed_ms=int((time.monotonic() - card_t0) * 1000),
                        message="Spawned card not found in combat.hand",
                        new_errors=new_errs,
                        event_count=ev_cnt,
                        events_trace=ev_trace,
                    )
                    card_results.append(res_rec)
                    log_msg("CARD", f"[{idx}/{len(target_cards)}] {c_id} -> {res_rec.status}: not in hand")
                    continue

                # If star cost or card-count prevents playing, top up stars/hand once and recheck
                if not spawned.get("playable"):
                    if int(spawned.get("star_cost") or 0) > int((combat.get("player") or {}).get("stars") or 0):
                        await bridge.debug_console("stars 10", wait_for_idle=True, timeout_ms=5000)
                        st_env = await bridge.state(detail="standard")
                        state = st_env.get("data") or {}
                        combat = state.get("combat") or {}
                        hand = combat.get("hand") or []
                        spawned = next((c for c in reversed(hand) if c.get("id") == c_id), spawned)

                if not spawned.get("playable"):
                    after_errs = await bridge.logs(since_seq=seq_before, limit=100, level="error,exception")
                    new_errs = _extract_log_errors(after_errs, f"unplayable:{c_id}")
                    res_rec = CardTestResult(
                        card_id=c_id,
                        name=c_name,
                        card_type=c_type,
                        rarity=c_rarity,
                        cost=spawned.get("cost"),
                        target_type=str(spawned.get("target_type") or c_target),
                        status="error" if new_errs else "skipped_unplayable",
                        elapsed_ms=int((time.monotonic() - card_t0) * 1000),
                        unplayable_reason=spawned.get("unplayable_reason"),
                        unplayable_preventer=spawned.get("unplayable_preventer"),
                        message=f"Unplayable: {spawned.get('unplayable_reason')}",
                        new_errors=new_errs,
                    )
                    card_results.append(res_rec)
                    log_msg(
                        "CARD",
                        f"[{idx}/{len(target_cards)}] {c_id} ({c_name}) -> {res_rec.status} "
                        f"(reason={res_rec.unplayable_reason})",
                    )
                    continue

                # Build play_card params
                play_params: dict[str, Any] = {"card_index": int(spawned["index"])}
                t_type = str(spawned.get("target_type") or "").lower()
                if t_type == "any_enemy":
                    alive = [e for e in (combat.get("enemies") or []) if e.get("is_alive") and e.get("is_targetable")]
                    if alive:
                        play_params["target_index"] = int(alive[0]["index"])

                play_res = await bridge.act(
                    action="play_card",
                    params=play_params,
                    wait_for_idle=True,
                    timeout_ms=15000,
                    return_state="standard",
                )
                play_ok = bool(play_res.get("ok")) and (
                    not (play_res.get("data") or {}).get("results")
                    or bool(play_res["data"]["results"][0].get("ok", True))
                )
                after_state = (play_res.get("data") or {}).get("state")
                if after_state is None:
                    after_state = (await bridge.state(detail="standard")).get("data") or {}

                # Resolve any hand_select / card_select / card_choice popups triggered by playing the card
                resolved_ovs: list[str] = []
                if (after_state.get("overlay") or {}).get("type") or after_state.get("screen") in ("overlay", "card_reward"):
                    after_state, resolved_ovs = await resolve_active_overlays(bridge, after_state)

                after_errs = await bridge.logs(since_seq=seq_before, limit=100, level="error,exception")
                new_errs = _extract_log_errors(after_errs, f"play_card:{c_id}")

                if new_errs:
                    status = "error"
                    msg = f"{len(new_errs)} new error(s)/exception(s) logged"
                elif not play_ok:
                    status = "play_failed"
                    err_obj = play_res.get("error") or ((play_res.get("data") or {}).get("results") or [{}])[0].get("error")
                    msg = f"play_card failed: {err_obj}"
                else:
                    status = "passed"
                    msg = (
                        ((play_res.get("data") or {}).get("results") or [{}])[0].get("message")
                        or "Played cleanly"
                    )

                ev_cnt, ev_trace = await _collect_card_events(ev_seq_before, keep_trace=(status != "passed"))
                res_rec = CardTestResult(
                    card_id=c_id,
                    name=c_name,
                    card_type=c_type,
                    rarity=c_rarity,
                    cost=spawned.get("cost"),
                    target_type=str(spawned.get("target_type") or c_target),
                    status=status,
                    elapsed_ms=int((time.monotonic() - card_t0) * 1000),
                    overlays_resolved=resolved_ovs,
                    message=msg,
                    new_errors=new_errs,
                    event_count=ev_cnt,
                    events_trace=ev_trace,
                )
                card_results.append(res_rec)
                log_msg(
                    "CARD",
                    f"[{idx}/{len(target_cards)}] {c_id} ({c_name}) -> {status} "
                    f"({res_rec.elapsed_ms}ms, overlays={resolved_ovs or 'none'}, events={ev_cnt}, errors={len(new_errs)})",
                )

            except Exception as card_exc:
                after_errs = await bridge.logs(since_seq=seq_before, limit=100, level="error,exception")
                new_errs = _extract_log_errors(after_errs, f"card_exception:{c_id}")
                ev_cnt, ev_trace = await _collect_card_events(ev_seq_before, keep_trace=True)
                res_rec = CardTestResult(
                    card_id=c_id,
                    name=c_name,
                    card_type=c_type,
                    rarity=c_rarity,
                    cost=c_cost,
                    target_type=c_target,
                    status="error",
                    elapsed_ms=int((time.monotonic() - card_t0) * 1000),
                    message=f"Harness exception: {type(card_exc).__name__}: {card_exc}",
                    new_errors=new_errs,
                    event_count=ev_cnt,
                    events_trace=ev_trace,
                )
                card_results.append(res_rec)
                log_msg("CARD", f"[{idx}/{len(target_cards)}] {c_id} -> ERROR: {res_rec.message}")

        # --------------------------------------------------------------
        # 7. Post-Test /perf Leak Check, Final Log Audit & Reports
        # --------------------------------------------------------------
        perf_post_res = await bridge.perf(reset_baseline=False, diff_baseline=True)
        perf_post = perf_post_res.get("data") if perf_post_res.get("ok") else None
        perf_delta = (perf_post or {}).get("delta") or {}
        orphan_delta = perf_delta.get("orphan_node_delta")
        orphan_leak_warning: str | None = None
        if isinstance(orphan_delta, int) and orphan_delta > args.max_orphan_delta:
            orphan_leak_warning = (
                f"Orphan-node count increased by +{orphan_delta} (threshold {args.max_orphan_delta}); "
                "possible Godot node leak in card VFX/UI."
            )
            log_msg("WARN", orphan_leak_warning)
        elif perf_post:
            log_msg(
                "PERF",
                f"Post-test: fps={perf_post.get('fps')} | orphans={perf_post.get('orphan_node_count')} "
                f"(delta={orphan_delta}) | node_delta={perf_delta.get('node_delta')} | "
                f"gc_heap_delta={perf_delta.get('gc_heap_delta_bytes')}",
            )

        perf_telemetry = {
            "baseline": perf_baseline,
            "post": perf_post,
            "delta": perf_delta,
            "max_orphan_delta": args.max_orphan_delta,
            "orphan_leak_warning": orphan_leak_warning,
        }

        final_logs = await bridge.logs(since_seq=global_baseline_seq, limit=500, level="error,exception")
        all_new_errors = _extract_log_errors(final_logs, "final_audit")
        bridge_errors = [
            e
            for e in all_new_errors
            if any(
                tok in f"{e.get('category', '')} {e.get('message', '')} {e.get('stack_trace', '')}".lower()
                for tok in _BRIDGE_ERROR_TOKENS
            )
        ]

        passed_cnt = sum(1 for r in card_results if r.status == "passed")
        unplayable_cnt = sum(1 for r in card_results if r.status == "skipped_unplayable")
        play_fail_cnt = sum(1 for r in card_results if r.status in ("spawn_failed", "play_failed"))
        error_cnt = sum(1 for r in card_results if r.status == "error")

        api_compatible = api_check_data.get("compatible") if not api_check_data.get("skipped") else None
        api_ok = (api_compatible is not False) or (not args.strict_api_check)
        pck_healthy = pck_audit_data.get("healthy") if not pck_audit_data.get("skipped") else None
        pck_ok = (pck_healthy is not False) or (not args.strict_pck_audit)

        overall_passed = (
            error_cnt == 0
            and play_fail_cnt == 0
            and len(bridge_errors) == 0
            and api_ok
            and pck_ok
            and (not args.strict_localization or len(loc_issues) == 0)
        )

        report = {
            "passed": overall_passed,
            "meta": {
                "generated_utc": datetime.now(timezone.utc).isoformat(),
                "mod_id": effective_mod_id or None,
                "character_id": character_id,
                "seed": args.seed,
                "encounter_id": encounter_id,
                "game_version": game_version,
                "upgraded": args.upgraded,
                "elapsed_s": round(time.monotonic() - t0, 2),
            },
            "counts": {
                "total_discovered": total_discovered,
                "tested": len(card_results),
                "passed": passed_cnt,
                "skipped_unplayable": unplayable_cnt,
                "play_or_spawn_failed": play_fail_cnt,
                "error_cards": error_cnt,
                "total_new_errors": len(all_new_errors),
                "bridge_errors": len(bridge_errors),
                "localization_issues": len(loc_issues),
                "harmony_patches": len(harmony_patches),
                "harmony_conflicts": harmony_conflicts,
                "orphan_node_delta": orphan_delta,
                "api_check_compatible": api_compatible,
                "pck_audit_healthy": pck_healthy,
            },
            "api_check": api_check_data,
            "pck_audit": pck_audit_data,
            "mod_diagnostics": diag_data,
            "perf_telemetry": perf_telemetry,
            "spine_inspection": spine_info,
            "screenshots": screenshots_info,
            "bridge_errors": bridge_errors,
            "cards": [asdict(r) for r in card_results],
        }

        json_path = report_dir / f"{target_slug}_card_report.json"
        md_path = report_dir / f"{target_slug}_card_report.md"

        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(render_markdown_report(report), encoding="utf-8")

        log_msg(
            "REPORT",
            f"Wrote Markdown report -> {md_path}\n"
            f"                      JSON report     -> {json_path}",
        )
        log_msg(
            "RESULT",
            f"overall={'PASS' if overall_passed else 'FAIL'} | tested={len(card_results)}/{total_discovered} | "
            f"passed={passed_cnt} | unplayable={unplayable_cnt} | failed={play_fail_cnt} | "
            f"errors={error_cnt} | bridge_errors={len(bridge_errors)} | loc_issues={len(loc_issues)} | "
            f"harmony={len(harmony_patches)} (conflicts={harmony_conflicts}) | orphan_delta={orphan_delta} | "
            f"api_check={api_compatible}",
        )
        print(f"REPORT_MD={md_path}", flush=True)
        print(f"REPORT_JSON={json_path}", flush=True)
        print("SUMMARY_JSON=" + json.dumps({"passed": overall_passed, "counts": report["counts"]}, ensure_ascii=False), flush=True)

        return 0 if overall_passed else 1

    except Exception as exc:
        log_msg("FAIL", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1

    finally:
        try:
            if timescale_changed and not (launched_by_script and not args.keep_running) and not args.stop_on_exit:
                await bridge.debug_helper("set_timescale", params={"scale": 1.0})
        except Exception:
            pass

        try:
            if started_run and not args.keep_run and not (launched_by_script and not args.keep_running) and not args.stop_on_exit:
                st = await bridge.state(detail="summary")
                if st.get("ok") and (st.get("data") or {}).get("in_run"):
                    await bridge.act(action="abandon_run", wait_for_idle=True, timeout_ms=12000, return_state="none")
                    log_msg("CLEANUP", "Abandoned unsaved run -> main_menu")
        except Exception:
            pass

        await bridge.aclose()

        should_stop = args.stop_on_exit or (launched_by_script and not args.keep_running)
        if should_stop:
            log_msg("CLEANUP", f"Stopping SlayTheSpire2.exe (pid={launched_pid})...")
            try:
                stop_res = await proc_mgr.stop(pid=launched_pid if launched_by_script else None, timeout_s=10.0)
                log_msg("CLEANUP", f"Stop result: {stop_res}")
            except Exception as stop_exc:
                log_msg("CLEANUP", f"Failed to stop game: {stop_exc}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Standalone STS2 character/mod card regression harness "
            "(offline api-check, /mod/diagnose + Harmony audit, /perf orphan-node leak delta, "
            "per-card play + /events traces, Spine & screenshot report)."
        )
    )
    parser.add_argument(
        "--mod",
        default=None,
        help="Optional target mod ID to audit and test (e.g., SampleMod). Omit to test a vanilla character card pool.",
    )
    parser.add_argument(
        "--character",
        default=None,
        help="Explicit character ID or name (default: auto-discovered from --mod, or IRONCLAD when --mod is omitted).",
    )
    parser.add_argument(
        "--seed",
        default="MODTEST001",
        help="Deterministic run seed (default: MODTEST001).",
    )
    parser.add_argument(
        "--max-cards",
        type=int,
        default=0,
        help="Optional maximum number of cards to test (0 = all discovered cards, default: 0).",
    )
    parser.add_argument(
        "--report-dir",
        default=str(DEFAULT_REPORT_DIR),
        help=f"Output directory for Markdown/JSON reports and screenshots (default: {DEFAULT_REPORT_DIR}).",
    )
    parser.add_argument(
        "--encounter",
        default=None,
        help="Optional encounter ID for combat testing (default: auto-selected weak monster encounter).",
    )
    parser.add_argument(
        "--upgraded",
        action="store_true",
        help="Spawn and test upgraded (+) versions of each card.",
    )
    parser.add_argument(
        "--timescale",
        type=float,
        default=4.0,
        help="Engine timescale during card testing (default: 4.0).",
    )
    parser.add_argument(
        "--skip-api-check",
        action="store_true",
        help="Skip offline Sts2Inspector api-check preflight.",
    )
    parser.add_argument(
        "--strict-api-check",
        action="store_true",
        help="Fail with non-zero exit code if offline api-check reports incompatibility.",
    )
    parser.add_argument(
        "--skip-pck-audit",
        action="store_true",
        help="Skip offline Sts2Inspector pck-audit preflight for custom mods with a .pck archive.",
    )
    parser.add_argument(
        "--strict-pck-audit",
        action="store_true",
        help="Fail with non-zero exit code if offline pck-audit reports errors.",
    )
    parser.add_argument(
        "--strict-localization",
        action="store_true",
        help="Fail with non-zero exit code if /mod/diagnose reports any localization issues.",
    )
    parser.add_argument(
        "--max-orphan-delta",
        type=int,
        default=50,
        help="Warn if Godot orphan_node_count increases by more than this delta across the card run (default: 50).",
    )
    parser.add_argument(
        "--record-all-events",
        action="store_true",
        help="Include per-card /events combat traces on passing cards too (default: failing cards only).",
    )
    parser.add_argument(
        "--renderer",
        choices=["vulkan", "d3d12", "opengl3"],
        default="vulkan",
        help="Godot rendering driver when launching STS2 (default: vulkan).",
    )
    parser.add_argument(
        "--launch-timeout",
        type=float,
        default=90.0,
        help="Seconds to wait for bridge readiness after launch (default: 90).",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Do not launch SlayTheSpire2.exe if not already running.",
    )
    parser.add_argument(
        "--keep-running",
        action="store_true",
        help="Leave SlayTheSpire2.exe running even if launched by this harness.",
    )
    parser.add_argument(
        "--stop-on-exit",
        action="store_true",
        help="Always stop SlayTheSpire2.exe cleanly on exit.",
    )
    parser.add_argument(
        "--keep-run",
        action="store_true",
        help="Do not abandon the unsaved test run on exit.",
    )
    parser.add_argument(
        "--bridge-url",
        default=None,
        help="Optional bridge base URL override.",
    )
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    sys.exit(asyncio.run(run_mod_card_tester(args)))


if __name__ == "__main__":
    main()
