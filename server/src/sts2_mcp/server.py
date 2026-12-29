"""MCPServer implementation exposing 13 STS2 tools, 8 resources, and 4 prompts (v0.4.1 / protocol v1.3)."""

from __future__ import annotations

import base64
import importlib.resources
import logging
import sys
import tempfile
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.types import ImageContent, TextContent, ToolAnnotations

from . import __protocol_version__, __version__
from .bridge_client import BridgeClient
from .code_inspector import CodeInspector
from .config import ServerConfig
from .models import make_error_envelope, make_ok_envelope, to_json
from .process_manager import ProcessManager, is_pid_running
from .scenario_runner import load_scenario_suite, render_scenario_markdown, run_scenario_suite
from .state_formatter import compute_state_diff, render_compact_state

logger = logging.getLogger("sts2_mcp")


def _annotations(
    title: str,
    *,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=False,
    )


async def _ctx_progress(
    ctx: Context | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    if message:
        logger.info("%s", message)
    if ctx is None:
        return
    try:
        await ctx.report_progress(progress, total, message)
    except Exception:
        pass


def configure_stderr_logging(level: str = "INFO") -> None:
    """Configure logging strictly to stderr so stdout remains reserved for MCP JSON-RPC."""
    numeric = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.handlers = [handler]
    root.setLevel(numeric)


def _card_id_matches(candidate_id: str, target_id: str) -> bool:
    """Match card IDs by exact match or `.`/`-` namespace boundary (never raw `.endswith`)."""
    cand = candidate_id.strip().lower()
    targ = target_id.strip().lower()
    if not cand or not targ:
        return False
    if cand == targ:
        return True
    return cand.endswith("." + targ) or cand.endswith("-" + targ)


def _catalog_match_count(cat_res: dict[str, Any]) -> int:
    data = cat_res.get("data") or {}
    if "filtered" in data and data["filtered"] is not None:
        return int(data["filtered"])
    items = data.get("items")
    return len(items) if isinstance(items, list) else 0


def create_server(
    config: ServerConfig | None = None,
    *,
    bridge_client: BridgeClient | None = None,
    process_manager: ProcessManager | None = None,
    code_inspector: CodeInspector | None = None,
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO",
) -> MCPServer:
    """Create and configure the sts2-mcp MCPServer instance (13 tools, 8 resources, 4 prompts)."""
    cfg = config or ServerConfig()
    bridge = bridge_client or BridgeClient(cfg.bridge_url, timeout_s=cfg.http_timeout_s)
    proc_mgr = process_manager or ProcessManager(cfg)
    inspector = code_inspector or CodeInspector(cfg)

    # Per-MCP-session bounded LRU state cache for incremental state diffing
    max_state_cache_sessions = 64
    state_caches: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _session_cache_key(ctx: Context | None) -> str:
        if ctx is not None:
            try:
                sess = getattr(ctx, "session", None)
                if sess is not None:
                    return f"session:{id(sess)}"
            except Exception:
                pass
        return "default"

    def _record_state(
        state_data: dict[str, Any] | None,
        version: int,
        ctx: Context | None = None,
    ) -> tuple[dict[str, Any] | None, int]:
        key = _session_cache_key(ctx)
        entry = state_caches.get(key)
        prev_state = entry["state"] if entry else None
        prev_ver = int(entry["version"]) if entry else 0
        if isinstance(state_data, dict):
            state_caches[key] = {"state": state_data, "version": int(version)}
            state_caches.move_to_end(key)
            while len(state_caches) > max_state_cache_sessions:
                state_caches.popitem(last=False)
        return prev_state, prev_ver

    def _invalidate_state_cache(ctx: Context | None = None, *, all_sessions: bool = False) -> None:
        if all_sessions:
            state_caches.clear()
            return
        state_caches.pop(_session_cache_key(ctx), None)

    def _resolve_default_screenshot_path(prefix: str) -> str | None:
        if cfg.screenshot_dir is None:
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:-3]
        filename = f"{prefix}_{stamp}.png"
        try:
            cfg.screenshot_dir.mkdir(parents=True, exist_ok=True)
            return str(cfg.screenshot_dir / filename)
        except OSError as exc:
            fallback_dir = Path(tempfile.gettempdir()) / "sts2_mcp_screenshots"
            logger.warning(
                "Could not create screenshot directory %s (%s); falling back to %s",
                cfg.screenshot_dir,
                exc,
                fallback_dir,
            )
            try:
                fallback_dir.mkdir(parents=True, exist_ok=True)
                return str(fallback_dir / filename)
            except OSError:
                return None

    @asynccontextmanager
    async def _lifespan(_server: MCPServer):
        try:
            yield
        finally:
            await bridge.aclose()

    mcp = MCPServer(
        name="sts2-mcp",
        version=__version__,
        instructions=(
            f"Slay the Spire 2 MCP Server (v{__version__} / protocol v{__protocol_version__}) for mod development, "
            "declarative scenario testing, offline assembly/diff & PCK audit inspection, visual UI/Spine debugging, "
            "co-op multiplayer automation, and singleplayer gameplay. "
            "Use sts2_process to build/enable/launch the game, sts2_state (supports format='compact', diff=True, "
            "coop_lobby, and run.multiplayer) and sts2_act (supports undo_end_turn, vote_next_act, and co-op wait_for "
            "predicates) for native gameplay, sts2_events for CombatHistory timelines, sts2_snapshot for isolated run "
            "checkpoints, sts2_debug (including pause_tree/step_frames and coop_* helpers) and sts2_catalog for mod "
            "testing, sts2_scene (refs, click/invoke, perf telemetry) and sts2_screenshot (crop & annotate_clickable) "
            "for focusless UI/Spine debugging, sts2_logs for bridge & godot.log diagnostics, sts2_inspect_code "
            "(decompile, callgraph, api_check, diff) and sts2_assets (offline .pck reader & audit), and "
            "sts2_test_flow (audit_mod_localization, card_play_matrix, run_scenarios, rebuild_and_retest)."
        ),
        log_level=log_level,
        lifespan=_lifespan,
    )

    # ------------------------------------------------------------------
    # Tool 1: sts2_process
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_process",
        title="STS2 Process & Mod Build Manager",
        description=(
            "Manage Slay the Spire 2 process, mod builds, and settings.save. "
            "Operations: 'status', 'launch' (supports optional bridge_port for multi-instance), "
            "'stop', 'restart', 'build_and_deploy', 'ensure_mod_enabled'."
        ),
        annotations=_annotations("STS2 Process & Mod Build Manager", read_only=False, destructive=True, idempotent=False),
        structured_output=True,
    )
    async def sts2_process(
        operation: Literal[
            "status",
            "launch",
            "stop",
            "restart",
            "build_and_deploy",
            "ensure_mod_enabled",
        ] = "status",
        renderer: Literal["vulkan", "d3d12", "opengl3", "opengl"] = "vulkan",
        windowed: bool = True,
        skip_intro: bool = True,
        width: int = 1280,
        height: int = 720,
        bridge_port: int | None = None,
        allow_multiple: bool = False,
        extra_args: list[str] | None = None,
        wait_ready: bool = True,
        timeout_s: float = 45.0,
        pid: int | None = None,
        force: bool = False,
        target: str = "bridge",
        project_path: str | None = None,
        configuration: str = "Release",
        deploy: bool = True,
        deploy_dir: str | None = None,
        mod_id: str | None = None,
        source: str | None = None,
        enabled: bool = True,
        full_console: bool | None = None,
        skip_intro_logo: bool | None = None,
        fullscreen: bool | None = None,
        settings_path: str | None = None,
        backup: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        if operation == "status":
            if bridge_port is not None and not (1024 <= int(bridge_port) <= 65535):
                return make_error_envelope(
                    "INVALID_ARGUMENT",
                    f"Invalid bridge_port {bridge_port}. Must be between 1024 and 65535.",
                )
            proc_status = proc_mgr.status()
            use_custom_client = bridge_port is not None and int(bridge_port) != int(cfg.bridge_port or 15526)
            if use_custom_client:
                target_url = f"http://127.0.0.1:{int(bridge_port)}"
                proc_status["bridge_url"] = target_url
                probe_client = BridgeClient(target_url, timeout_s=cfg.http_timeout_s)
                try:
                    health_res = await probe_client.health(timeout_s=2.0)
                finally:
                    await probe_client.aclose()
            else:
                health_res = await bridge.health(timeout_s=2.0)
            return make_ok_envelope(
                {
                    "process": proc_status,
                    "bridge_healthy": bool(health_res.get("ok")),
                    "bridge_health": health_res.get("data") if health_res.get("ok") else None,
                    "bridge_error": health_res.get("error") if not health_res.get("ok") else None,
                },
                state_version=health_res.get("state_version", 0),
            )

        if operation == "stop":
            res = await proc_mgr.stop(pid=pid, bridge_port=bridge_port, force=force, timeout_s=min(timeout_s, 30.0))
            _invalidate_state_cache(ctx, all_sessions=True)
            if res.get("ok"):
                return make_ok_envelope(res)
            return make_error_envelope(
                res.get("error_code", "STOP_FAILED"),
                res.get("message", "Failed to stop SlayTheSpire2.exe"),
                details=res,
            )

        async def _wait_bridge_on_port(launched_pid: int | None) -> dict[str, Any]:
            alive_check = (lambda: is_pid_running(int(launched_pid))) if launched_pid else None
            use_custom_client = bridge_port is not None and int(bridge_port) != int(cfg.bridge_port or 15526)
            probe_client = BridgeClient(f"http://127.0.0.1:{int(bridge_port)}", timeout_s=cfg.http_timeout_s) if use_custom_client else bridge
            try:
                return await probe_client.wait_for_health(
                    timeout_s=timeout_s,
                    require_ready=True,
                    is_process_alive=alive_check,
                )
            finally:
                if use_custom_client:
                    await probe_client.aclose()

        if operation == "launch":
            await _ctx_progress(ctx, 1, 3, f"Launching SlayTheSpire2.exe ({renderer})...")
            launch_res = proc_mgr.launch(
                renderer=renderer,
                windowed=windowed,
                skip_intro=skip_intro,
                width=width,
                height=height,
                bridge_port=bridge_port,
                extra_args=extra_args,
                allow_multiple=allow_multiple,
            )
            if not launch_res.get("ok"):
                return make_error_envelope(
                    launch_res.get("error_code", "LAUNCH_FAILED"),
                    launch_res.get("message", "Failed to launch SlayTheSpire2.exe"),
                    details=launch_res,
                )

            launched_pid = launch_res.get("pid")
            health_res: dict[str, Any] | None = None
            if wait_ready:
                await _ctx_progress(ctx, 2, 3, f"Waiting for bridge health (PID {launched_pid})...")
                health_res = await _wait_bridge_on_port(launched_pid)
                if not health_res.get("ok"):
                    godot_errors = proc_mgr.read_godot_log(tail_lines=50, errors_only=True)
                    return make_error_envelope(
                        (health_res.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                        (health_res.get("error") or {}).get("message", "Bridge failed to become ready."),
                        details={
                            "launch": launch_res,
                            "health_error": health_res.get("error"),
                            "recent_godot_errors": godot_errors.get("entries", []) if godot_errors.get("ok") else [],
                        },
                    )
            await _ctx_progress(ctx, 3, 3, "STS2 launch complete.")
            return make_ok_envelope(
                {
                    "launch": launch_res,
                    "bridge_health": health_res.get("data") if health_res else None,
                },
                state_version=(health_res or {}).get("state_version", 0),
            )

        if operation == "restart":
            await _ctx_progress(ctx, 1, 4, "Stopping existing SlayTheSpire2.exe process...")
            stop_res = await proc_mgr.stop(pid=pid, bridge_port=bridge_port, force=force, timeout_s=10.0)
            _invalidate_state_cache(ctx, all_sessions=True)
            if not stop_res.get("ok"):
                return make_error_envelope(
                    stop_res.get("error_code", "STOP_FAILED"),
                    stop_res.get("message", "Could not stop existing game before restart."),
                    details=stop_res,
                )
            await _ctx_progress(ctx, 2, 4, f"Relaunching SlayTheSpire2.exe ({renderer})...")
            launch_res = proc_mgr.launch(
                renderer=renderer,
                windowed=windowed,
                skip_intro=skip_intro,
                width=width,
                height=height,
                bridge_port=bridge_port,
                extra_args=extra_args,
                allow_multiple=allow_multiple,
            )
            if not launch_res.get("ok"):
                return make_error_envelope(
                    launch_res.get("error_code", "LAUNCH_FAILED"),
                    launch_res.get("message", "Failed to relaunch SlayTheSpire2.exe"),
                    details={"stop": stop_res, "launch": launch_res},
                )
            launched_pid = launch_res.get("pid")
            health_res = None
            if wait_ready:
                await _ctx_progress(ctx, 3, 4, f"Waiting for bridge health after restart (PID {launched_pid})...")
                health_res = await _wait_bridge_on_port(launched_pid)
                if not health_res.get("ok"):
                    godot_errors = proc_mgr.read_godot_log(tail_lines=50, errors_only=True)
                    return make_error_envelope(
                        (health_res.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                        (health_res.get("error") or {}).get("message", "Bridge did not become ready after restart."),
                        details={
                            "stop": stop_res,
                            "launch": launch_res,
                            "health_error": health_res.get("error"),
                            "recent_godot_errors": godot_errors.get("entries", []) if godot_errors.get("ok") else [],
                        },
                    )
            await _ctx_progress(ctx, 4, 4, "STS2 restart complete.")
            return make_ok_envelope(
                {
                    "stop": stop_res,
                    "launch": launch_res,
                    "bridge_health": health_res.get("data") if health_res else None,
                },
                state_version=(health_res or {}).get("state_version", 0),
            )

        if operation == "build_and_deploy":
            await _ctx_progress(ctx, 1, 2, f"Running dotnet build ({configuration}) for {project_path or target}...")
            res = await proc_mgr.build_and_deploy(
                target=target,
                project_path=project_path,
                configuration=configuration,
                deploy=deploy,
                deploy_dir=deploy_dir,
                mod_id=mod_id,
                timeout_s=max(timeout_s, 120.0),
            )
            await _ctx_progress(ctx, 2, 2, f"dotnet build finished (exit_code={res.get('exit_code')}).")
            if res.get("ok"):
                return make_ok_envelope(res)
            return make_error_envelope(
                res.get("error_code", "BUILD_FAILED"),
                res.get("message", f"dotnet build failed with exit code {res.get('exit_code')}"),
                details=res,
            )

        if operation == "ensure_mod_enabled":
            effective_mod_id = mod_id.strip() if isinstance(mod_id, str) and mod_id.strip() else "Sts2McpBridge"
            res = proc_mgr.ensure_mod_enabled(
                mod_id=effective_mod_id,
                source=source,
                enabled=enabled,
                full_console=full_console,
                skip_intro_logo=skip_intro_logo,
                fullscreen=fullscreen,
                settings_path=settings_path,
                backup=backup,
            )
            if res.get("ok"):
                return make_ok_envelope(res)
            return make_error_envelope(
                res.get("error_code", "SETTINGS_UPDATE_FAILED"),
                res.get("message", "Failed to update settings.save"),
                details=res,
            )

        return make_error_envelope("INVALID_ARGUMENT", f"Unknown operation: {operation}")

    # ------------------------------------------------------------------
    # Tool 2: sts2_logs
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_logs",
        title="STS2 Live & Offline Logs",
        description=(
            "Query STS2 logs and exceptions from the live in-game bridge ring buffer ('bridge'), "
            "the offline godot.log file ('godot_file'), or 'both' (default). Works even if the game crashed."
        ),
        annotations=_annotations("STS2 Live & Offline Logs", read_only=True, destructive=False, idempotent=True),
        structured_output=True,
    )
    async def sts2_logs(
        source: Literal["bridge", "godot_file", "both"] = "both",
        since_seq: int = 0,
        limit: int = 200,
        level: str = "",
        contains: str = "",
        category: str = "",
        errors_only: bool = False,
        log_file: str | None = None,
        list_files: bool = False,
    ) -> dict[str, Any]:
        effective_level = "error,exception" if (errors_only and not level.strip()) else level

        if source == "bridge":
            return await bridge.logs(
                since_seq=since_seq,
                limit=limit,
                level=effective_level,
                contains=contains,
                category=category,
            )

        if source == "godot_file":
            file_res = proc_mgr.read_godot_log(
                log_file=log_file,
                tail_lines=limit,
                level=effective_level,
                contains=contains,
                errors_only=errors_only,
                list_files=list_files,
            )
            if file_res.get("ok"):
                return make_ok_envelope({"godot_file": file_res})
            return make_error_envelope(
                file_res.get("error_code", "LOG_READ_FAILED"),
                file_res.get("message", "Failed to read godot.log"),
                details=file_res,
            )

        bridge_res = await bridge.logs(
            since_seq=since_seq,
            limit=limit,
            level=effective_level,
            contains=contains,
            category=category,
        )
        file_res = proc_mgr.read_godot_log(
            log_file=log_file,
            tail_lines=limit,
            level=effective_level,
            contains=contains,
            errors_only=errors_only,
            list_files=list_files,
        )
        return make_ok_envelope(
            {
                "bridge": bridge_res.get("data") if bridge_res.get("ok") else None,
                "bridge_error": bridge_res.get("error") if not bridge_res.get("ok") else None,
                "godot_file": file_res,
            },
            state_version=bridge_res.get("state_version", 0),
        )

    # ------------------------------------------------------------------
    # Tool 3: sts2_state
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_state",
        title="STS2 Game State Snapshot",
        description=(
            "Fetch current STS2 game state snapshot (screen, run with co-op players[], combat with "
            "incoming_damage/orbs/allies/hand/piles/enemies/intents/powers, map, active overlay, legal_actions, "
            "is_idle, state_version). Set format='compact' for 65-80% fewer tokens (dense Markdown) and/or "
            "diff=True for an incremental delta against the last observed state."
        ),
        annotations=_annotations("STS2 Game State Snapshot", read_only=True, destructive=False, idempotent=True),
        structured_output=True,
    )
    async def sts2_state(
        detail: Literal["summary", "standard", "full"] = "standard",
        format: Literal["json", "compact"] = "json",
        diff: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        res = await bridge.state(detail=detail)
        if not res.get("ok"):
            return res

        curr_state = res.get("data")
        curr_ver = int(res.get("state_version", 0))
        prev_state, prev_ver = _record_state(curr_state, curr_ver, ctx=ctx)

        state_diff = (
            compute_state_diff(prev_state, curr_state, from_version=prev_ver, to_version=curr_ver)
            if diff
            else None
        )

        if format == "compact":
            compact_md = render_compact_state(curr_state, state_version=curr_ver)
            payload: dict[str, Any] = {
                "format": "compact",
                "screen": (curr_state or {}).get("screen"),
                "is_idle": (curr_state or {}).get("is_idle"),
                "compact": compact_md,
            }
            if state_diff is not None:
                payload["state_diff"] = state_diff
            return make_ok_envelope(payload, state_version=curr_ver)

        if state_diff is not None:
            if not state_diff.get("full_refresh", True):
                return make_ok_envelope(
                    {
                        "format": "diff",
                        "screen": (curr_state or {}).get("screen"),
                        "is_idle": (curr_state or {}).get("is_idle"),
                        "state_diff": state_diff,
                        "legal_actions": (curr_state or {}).get("legal_actions", []),
                    },
                    state_version=curr_ver,
                )
            merged = dict(curr_state or {})
            merged["state_diff"] = state_diff
            return make_ok_envelope(merged, state_version=curr_ver)

        return res

    # ------------------------------------------------------------------
    # Tool 4: sts2_act
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_act",
        title="STS2 Execute Game Action",
        description=(
            "Execute one native STS2 game action or a sequential batch of actions "
            "(start_run, abandon_run, continue_run, play_card, use_potion, discard_potion, "
            "end_turn, undo_end_turn, choose_option, choose_cards, proceed, skip, map_move, "
            "open_map, close_map, vote_next_act, wait_idle, wait_for). "
            "wait_for supports standard and Co-op predicates (screen, overlay_type, in_combat, "
            "in_run, round_gte, state_version_gt, is_idle, log_contains, event_kind, node_path, "
            "lobby_player_count_gte, all_players_ready_end_turn, teammate_ended_turn, map_votes_count_gte). "
            "Supports expected_state_version guard, wait_for_idle, return_format='compact' / "
            "return_state='compact', and return_diff=True."
        ),
        annotations=_annotations("STS2 Execute Game Action", read_only=False, destructive=False, idempotent=False),
        structured_output=True,
    )
    async def sts2_act(
        action: str | None = None,
        params: dict[str, Any] | None = None,
        actions: list[dict[str, Any]] | None = None,
        expected_state_version: int | None = None,
        wait_for_idle: bool = True,
        timeout_ms: int = 10000,
        return_state: Literal["none", "summary", "standard", "full", "compact"] = "standard",
        return_format: Literal["json", "compact"] = "json",
        return_diff: bool = False,
        stop_on_error: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        want_compact = return_state == "compact" or return_format == "compact"
        bridge_return_state = "standard" if return_state == "compact" else return_state
        if return_diff and bridge_return_state == "none":
            bridge_return_state = "standard"

        res = await bridge.act(
            action=action,
            params=params,
            actions=actions,
            expected_state_version=expected_state_version,
            wait_for_idle=wait_for_idle,
            timeout_ms=timeout_ms,
            return_state=bridge_return_state,
            stop_on_error=stop_on_error,
        )
        if not res.get("ok"):
            _invalidate_state_cache(ctx)
            return res

        data = res.get("data")
        curr_ver = int(res.get("state_version", 0))
        if isinstance(data, dict) and isinstance(data.get("state"), dict):
            curr_state = data["state"]
            prev_state, prev_ver = _record_state(curr_state, curr_ver, ctx=ctx)
            if return_diff:
                data["state_diff"] = compute_state_diff(
                    prev_state, curr_state, from_version=prev_ver, to_version=curr_ver
                )
            if want_compact:
                data["compact_state"] = render_compact_state(curr_state, state_version=curr_ver)
                data["state"] = None
            elif return_diff and not data["state_diff"].get("full_refresh", True):
                data["legal_actions"] = curr_state.get("legal_actions", [])
                data["state"] = None
        else:
            _invalidate_state_cache(ctx)

        return res

    # ------------------------------------------------------------------
    # Tool 5: sts2_debug
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_debug",
        title="STS2 DevConsole & Test Helpers",
        description=(
            "Execute raw STS2 DevConsole commands (mode='console', e.g. command='card STRIKE_IRONCLAD') "
            "or high-level mod-testing helpers (mode='helper', e.g. set_timescale, spawn_card, spawn_relic, "
            "spawn_potion, set_hp, set_gold, set_energy, set_block, apply_power, kill_all_enemies, "
            "win_combat, start_encounter, open_room, draw_cards, heal_full, pause_tree, step_frames, "
            "coop_host, coop_join, coop_ready, coop_set_character, coop_disconnect, coop_status, list_helpers)."
        ),
        annotations=_annotations("STS2 DevConsole & Test Helpers", read_only=False, destructive=True, idempotent=False),
        structured_output=True,
    )
    async def sts2_debug(
        mode: Literal["helper", "console"] = "helper",
        command: str | None = None,
        helper: str | None = None,
        params: dict[str, Any] | None = None,
        wait_for_idle: bool = True,
        timeout_ms: int = 5000,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        resolved_mode = mode
        if command and not helper:
            resolved_mode = "console"
        elif helper and not command:
            resolved_mode = "helper"

        if resolved_mode == "console":
            if not command or not command.strip():
                return make_error_envelope("INVALID_ARGUMENT", "mode='console' requires a non-empty 'command'.")
            res = await bridge.debug_console(
                command.strip(),
                wait_for_idle=wait_for_idle,
                timeout_ms=timeout_ms,
            )
            _invalidate_state_cache(ctx)
            return res

        if not helper or not helper.strip():
            return make_error_envelope("INVALID_ARGUMENT", "mode='helper' requires a non-empty 'helper' name.")
        res = await bridge.debug_helper(
            helper.strip(),
            params=params,
            wait_for_idle=wait_for_idle,
            timeout_ms=timeout_ms,
        )
        _invalidate_state_cache(ctx)
        return res

    # ------------------------------------------------------------------
    # Tool 6: sts2_catalog
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_catalog",
        title="STS2 Runtime Entity Catalog",
        description=(
            "Search dynamically registered runtime STS2 entities from ModelDb (including custom modded entities). "
            "Kinds: characters, cards, relics, potions, powers, encounters, events, monsters, acts, mods."
        ),
        annotations=_annotations("STS2 Runtime Entity Catalog", read_only=True, destructive=False, idempotent=True),
        structured_output=True,
    )
    async def sts2_catalog(
        kind: Literal[
            "characters",
            "cards",
            "relics",
            "potions",
            "powers",
            "encounters",
            "events",
            "monsters",
            "acts",
            "mods",
        ] = "cards",
        query: str = "",
        mod_only: bool = False,
        character_id: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await bridge.catalog(
            kind,
            query=query,
            mod_only=mod_only,
            character_id=character_id,
            limit=limit,
            offset=offset,
        )

    # ------------------------------------------------------------------
    # Tool 7: sts2_scene
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_scene",
        title="STS2 Godot SceneTree, UI Actions & Perf",
        description=(
            "Inspect the live Godot SceneTree (with short node refs n0/n1, clickable_only/type_filter, "
            "Control global_rect, Spine animations list), mutate properties ('set'), interact with custom mod "
            "UI nodes ('click', 'focus', 'hover', 'set_text', safe 'invoke' via path or ref), or read live "
            "Godot/GC performance & orphan-node leak telemetry ('perf')."
        ),
        annotations=_annotations("STS2 Godot SceneTree, UI Actions & Perf", read_only=False, destructive=False, idempotent=False),
        structured_output=True,
    )
    async def sts2_scene(
        mode: Literal["inspect", "set", "click", "focus", "hover", "set_text", "invoke", "perf"] = "inspect",
        path: str | None = None,
        ref: str | None = None,
        max_depth: int = 3,
        filter: str = "",
        clickable_only: bool = False,
        type_filter: str = "",
        visible_only: bool = False,
        include_props: bool = True,
        max_nodes: int = 300,
        property: str | None = None,
        value: Any = None,
        text: str | None = None,
        method: str | None = None,
        args: list[Any] | None = None,
        reset_baseline: bool = False,
        diff_baseline: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        if mode == "perf":
            return await bridge.perf(reset_baseline=reset_baseline, diff_baseline=diff_baseline)

        if mode == "set":
            if not path and not ref:
                return make_error_envelope("INVALID_ARGUMENT", "mode='set' requires 'path' or 'ref'.")
            if not property or not property.strip():
                return make_error_envelope("INVALID_ARGUMENT", "mode='set' requires 'property'.")
            res = await bridge.scene_set(
                path=path,
                ref=ref,
                property_name=property.strip(),
                value=value,
            )
            _invalidate_state_cache(ctx)
            return res

        if mode in {"click", "focus", "hover", "set_text", "invoke"}:
            if not path and not ref:
                return make_error_envelope("INVALID_ARGUMENT", f"mode='{mode}' requires 'path' or 'ref'.")
            if mode == "invoke" and (not method or not method.strip()):
                return make_error_envelope("INVALID_ARGUMENT", "mode='invoke' requires 'method'.")
            if mode == "set_text" and text is None:
                return make_error_envelope("INVALID_ARGUMENT", "mode='set_text' requires 'text'.")
            res = await bridge.scene_action(
                action=mode,
                path=path,
                ref=ref,
                text=text,
                method=method.strip() if method else None,
                args=args,
            )
            _invalidate_state_cache(ctx)
            return res

        return await bridge.scene(
            path=path or ref or "/root",
            max_depth=max_depth,
            filter_text=filter,
            clickable_only=clickable_only,
            type_filter=type_filter,
            visible_only=visible_only,
            include_props=include_props,
            max_nodes=max_nodes,
        )

    # ------------------------------------------------------------------
    # Tool 8: sts2_screenshot
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_screenshot",
        title="STS2 Focusless Viewport Screenshot",
        description=(
            "Capture a focusless Godot Viewport PNG screenshot directly from the running game "
            "(does not require foreground window focus). Supports crop_node_path / crop_rect, "
            "offscreen bounding-box overlay (annotate_clickable / highlight_paths), max_width downscaling, "
            "and inline MCP image return."
        ),
        annotations=_annotations("STS2 Focusless Viewport Screenshot", read_only=True, destructive=False, idempotent=True),
    )
    async def sts2_screenshot(
        path: str | None = None,
        viewport_path: str | None = None,
        max_width: int | None = None,
        crop_node_path: str | None = None,
        crop_rect: dict[str, int] | None = None,
        annotate_clickable: bool = False,
        highlight_paths: list[str] | None = None,
        return_image: bool = True,
    ) -> list[TextContent | ImageContent]:
        if crop_node_path and crop_rect:
            return [
                TextContent(
                    type="text",
                    text=to_json(
                        make_error_envelope(
                            "INVALID_ARGUMENT",
                            "Provide either 'crop_node_path' or 'crop_rect', not both.",
                        )
                    ),
                )
            ]

        target_path = path
        if not target_path:
            target_path = _resolve_default_screenshot_path("sts2")

        res = await bridge.screenshot(
            path=target_path,
            viewport_path=viewport_path,
            max_width=max_width,
            crop_node_path=crop_node_path,
            crop_rect=crop_rect,
            annotate_clickable=annotate_clickable,
            highlight_paths=highlight_paths,
            include_base64=False,
        )

        if not res.get("ok"):
            return [TextContent(type="text", text=to_json(res))]

        data = res.get("data") or {}
        meta_text = TextContent(type="text", text=to_json(res))
        if not return_image:
            return [meta_text]

        saved_path = data.get("path")
        png_bytes: bytes | None = None
        if saved_path and Path(saved_path).is_file():
            try:
                png_bytes = Path(saved_path).read_bytes()
            except OSError as exc:
                logger.warning("Could not read screenshot file %s: %s", saved_path, exc)
        elif data.get("png_base64"):
            try:
                png_bytes = base64.b64decode(data["png_base64"])
            except Exception as exc:
                logger.warning("Could not decode png_base64: %s", exc)

        if png_bytes:
            img_content = Image(data=png_bytes, format="png").to_image_content()
            return [meta_text, img_content]

        return [meta_text]

    # ------------------------------------------------------------------
    # Tool 9: sts2_test_flow
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_test_flow",
        title="STS2 Mod Testing Closed-Loop Workflow",
        description=(
            "Run composite mod-testing workflows with live progress streaming: "
            "'launch_and_start_run', 'verify_mod_loaded', 'quick_combat_check', "
            "'audit_mod_localization' (runs /mod/diagnose incl. Harmony patch audit), "
            "'card_play_matrix' (spawns & plays cards in combat, resolves overlays, asserts 0 exceptions), "
            "'run_scenarios' (declarative JSON/YAML/dict behavior assertion engine with before/after state, "
            "events, logs, and orphan-node assertions), or "
            "'rebuild_and_retest' (build -> offline api_check + pck_audit -> restart -> diagnose -> perf+card matrix)."
        ),
        annotations=_annotations("STS2 Mod Testing Closed-Loop Workflow", read_only=False, destructive=True, idempotent=False),
        structured_output=True,
    )
    async def sts2_test_flow(
        flow: Literal[
            "launch_and_start_run",
            "verify_mod_loaded",
            "quick_combat_check",
            "audit_mod_localization",
            "card_play_matrix",
            "run_scenarios",
            "rebuild_and_retest",
        ] = "launch_and_start_run",
        character_id: str | None = None,
        mod_id: str | None = None,
        seed: str = "MCPTEST001",
        ascension: int = 0,
        restart: bool = False,
        ensure_enabled: bool = True,
        renderer: Literal["vulkan", "d3d12", "opengl3", "opengl"] = "vulkan",
        windowed: bool = True,
        timescale: float | None = None,
        encounter_id: str | None = None,
        spawn_cards: list[str] | None = None,
        spawn_relics: list[str] | None = None,
        max_cards: int = 10,
        include_vanilla: bool = False,
        project_path: str | None = None,
        deploy_dir: str | None = None,
        snapshot_name: str | None = None,
        scenario_path: str | None = None,
        scenario_spec: dict[str, Any] | None = None,
        capture_screenshot: bool = False,
        screenshot_path: str | None = None,
        timeout_s: float = 45.0,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []
        catalog_query = mod_id or (character_id.split(".")[-1] if character_id else None)
        _invalidate_state_cache(ctx, all_sessions=(flow == "rebuild_and_retest" or restart))

        preloaded_scenario: dict[str, Any] | None = None
        if flow == "run_scenarios":
            if scenario_path is None and scenario_spec is None:
                return make_error_envelope(
                    "INVALID_ARGUMENT",
                    "flow='run_scenarios' requires either 'scenario_path' or 'scenario_spec'.",
                )
            if scenario_path is not None and scenario_spec is not None:
                return make_error_envelope(
                    "INVALID_ARGUMENT",
                    "Provide either 'scenario_path' or 'scenario_spec', not both.",
                )
            try:
                preloaded_scenario = load_scenario_suite(scenario_spec if scenario_spec is not None else scenario_path)
            except (FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
                return make_error_envelope("INVALID_SCENARIO", str(exc))

        async def _run_card_matrix(cards_to_test: list[str], *, baseline_seq: int) -> dict[str, Any]:
            matrix_results: list[dict[str, Any]] = []
            bridge_failed = False
            bridge_error: dict[str, Any] | None = None
            total = len(cards_to_test)
            for idx, card_id in enumerate(cards_to_test, start=1):
                st_res = await bridge.state(detail="standard")
                if not st_res.get("ok"):
                    bridge_failed = True
                    bridge_error = st_res.get("error")
                    matrix_results.append(
                        {
                            "card_id": card_id,
                            "status": "fail",
                            "reason": "bridge_state_failed",
                            "error": st_res.get("error"),
                            "spawned": False,
                            "played": False,
                            "new_errors": [],
                        }
                    )
                    await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: fail (bridge state unreachable)")
                    continue

                st = st_res.get("data") or {}
                if not st.get("in_combat"):
                    if encounter_id:
                        await bridge.debug_helper("start_encounter", params={"encounter_id": encounter_id}, wait_for_idle=True, timeout_ms=15000)
                        st_res = await bridge.state(detail="standard")
                        if not st_res.get("ok"):
                            bridge_failed = True
                            bridge_error = st_res.get("error")
                            matrix_results.append(
                                {
                                    "card_id": card_id,
                                    "status": "fail",
                                    "reason": "bridge_state_failed",
                                    "error": st_res.get("error"),
                                    "spawned": False,
                                    "played": False,
                                    "new_errors": [],
                                }
                            )
                            await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: fail (bridge state unreachable)")
                            continue
                        st = st_res.get("data") or {}
                    if not st.get("in_combat"):
                        matrix_results.append(
                            {"card_id": card_id, "status": "skipped", "reason": "not_in_combat", "spawned": False, "played": False, "new_errors": []}
                        )
                        await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: skipped (not in combat)")
                        continue

                pre_log = await bridge.logs(since_seq=0, limit=1)
                if not pre_log.get("ok"):
                    bridge_failed = True
                    bridge_error = pre_log.get("error")
                    matrix_results.append(
                        {
                            "card_id": card_id,
                            "status": "fail",
                            "reason": "bridge_logs_failed",
                            "error": pre_log.get("error"),
                            "spawned": False,
                            "played": False,
                            "new_errors": [],
                        }
                    )
                    await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: fail (bridge logs unreachable)")
                    continue
                card_seq = int(((pre_log.get("data") or {}).get("latest_seq")) or 0)

                await bridge.debug_helper("heal_full", wait_for_idle=False)
                await bridge.debug_helper("set_energy", params={"energy": 9}, wait_for_idle=False)
                spawn_res = await bridge.debug_helper("spawn_card", params={"card_id": card_id, "pile": "hand"}, wait_for_idle=True)
                if not spawn_res.get("ok"):
                    matrix_results.append(
                        {"card_id": card_id, "status": "fail", "reason": "spawn_failed", "error": spawn_res.get("error"), "spawned": False, "played": False, "new_errors": []}
                    )
                    await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: fail (spawn)")
                    continue

                st_after_spawn_res = await bridge.state(detail="standard")
                if not st_after_spawn_res.get("ok"):
                    bridge_failed = True
                    bridge_error = st_after_spawn_res.get("error")
                    matrix_results.append(
                        {
                            "card_id": card_id,
                            "status": "fail",
                            "reason": "bridge_state_failed",
                            "error": st_after_spawn_res.get("error"),
                            "spawned": True,
                            "played": False,
                            "new_errors": [],
                        }
                    )
                    await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: fail (bridge state unreachable)")
                    continue
                st_after_spawn = st_after_spawn_res.get("data") or {}
                combat = st_after_spawn.get("combat") or {}
                hand = combat.get("hand") or []
                enemies = combat.get("enemies") or []

                matched_card = None
                for card_obj in reversed(hand):
                    cid = str(card_obj.get("id", ""))
                    if _card_id_matches(cid, card_id):
                        matched_card = card_obj
                        break

                if matched_card is None:
                    matrix_results.append(
                        {"card_id": card_id, "status": "fail", "reason": "not_found_in_hand", "spawned": True, "played": False, "new_errors": []}
                    )
                    await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: fail (missing from hand)")
                    continue

                card_name = matched_card.get("name")
                playable = bool(matched_card.get("playable", False))
                played = False
                overlay_resolved = False
                play_error = None

                if playable:
                    play_params: dict[str, Any] = {"card_index": matched_card["index"]}
                    if str(matched_card.get("target_type", "")).lower() == "any_enemy":
                        target_enemy = next((e for e in enemies if e.get("is_alive") and e.get("is_targetable", True)), None)
                        if target_enemy is not None:
                            play_params["target_index"] = target_enemy["index"]
                    play_res = await bridge.act(action="play_card", params=play_params, wait_for_idle=True, timeout_ms=10000, return_state="standard")
                    if play_res.get("ok"):
                        played = True
                        post_state = (play_res.get("data") or {}).get("state") or {}
                        ov = post_state.get("overlay") or {}
                        ov_type = str(ov.get("type", "none")).lower()
                        opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
                        ov_res: dict[str, Any] | None = None
                        if ov_type in {"hand_select", "card_select"}:
                            raw_min = ov.get("min_select")
                            min_sel = 1 if raw_min is None else int(raw_min)
                            if min_sel == 0:
                                if ov.get("can_skip"):
                                    ov_res = await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000)
                                elif ov.get("can_cancel"):
                                    ov_res = await bridge.act(action="choose_cards", params={"indices": [], "cancel": True, "confirm": False}, wait_for_idle=True, timeout_ms=10000)
                                else:
                                    ov_res = await bridge.act(action="choose_cards", params={"indices": [], "confirm": True}, wait_for_idle=True, timeout_ms=10000)
                            elif len(opts) >= min_sel:
                                pick = [int(o["index"]) for o in opts[:min_sel]]
                                ov_res = await bridge.act(action="choose_cards", params={"indices": pick, "confirm": True}, wait_for_idle=True, timeout_ms=10000)
                            elif ov.get("can_cancel"):
                                ov_res = await bridge.act(action="choose_cards", params={"indices": [], "cancel": True, "confirm": False}, wait_for_idle=True, timeout_ms=10000)
                            elif ov.get("can_skip"):
                                ov_res = await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000)
                            else:
                                pick = [int(o["index"]) for o in opts]
                                ov_res = await bridge.act(action="choose_cards", params={"indices": pick, "confirm": True}, wait_for_idle=True, timeout_ms=10000)
                        elif ov_type == "card_reward":
                            if ov.get("can_skip"):
                                ov_res = await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000)
                            elif opts:
                                ov_res = await bridge.act(action="choose_option", params={"index": int(opts[0]["index"])}, wait_for_idle=True, timeout_ms=10000)
                        elif ov_type == "modal":
                            if ov.get("can_skip"):
                                ov_res = await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000)
                            elif opts:
                                ov_res = await bridge.act(action="choose_option", params={"index": int(opts[0]["index"])}, wait_for_idle=True, timeout_ms=10000)
                            elif ov.get("can_proceed"):
                                ov_res = await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000)
                        if ov_res is not None:
                            overlay_resolved = bool(ov_res.get("ok"))
                    else:
                        play_error = play_res.get("error")

                card_errs_res = await bridge.logs(since_seq=card_seq, limit=50, level="error,exception")
                card_logs_ok = bool(card_errs_res.get("ok"))
                if card_logs_ok:
                    card_errs = list((card_errs_res.get("data") or {}).get("entries", []))
                else:
                    bridge_failed = True
                    bridge_error = card_errs_res.get("error")
                    card_errs = [
                        {
                            "level": "error",
                            "category": "BridgeClient",
                            "message": f"Failed to query /logs after card {card_id}: {card_errs_res.get('error')}",
                            "error": card_errs_res.get("error"),
                        }
                    ]

                if not card_logs_ok or card_errs or play_error is not None:
                    status = "fail"
                elif not playable:
                    status = "unplayable"
                else:
                    status = "pass"

                matrix_results.append(
                    {
                        "card_id": card_id,
                        "name": card_name,
                        "spawned": True,
                        "playable": playable,
                        "unplayable_reason": matched_card.get("unplayable_reason"),
                        "played": played,
                        "overlay_resolved": overlay_resolved,
                        "play_error": play_error,
                        "new_errors": card_errs,
                        "status": status,
                    }
                )
                await _ctx_progress(ctx, idx, max(total, 1), f"[{idx}/{total}] {card_id}: {status}")

            final_state_res = await bridge.state(detail="standard")
            final_state_ok = bool(final_state_res.get("ok"))
            all_err_res = await bridge.logs(since_seq=baseline_seq, limit=200, level="error,exception")
            all_err_ok = bool(all_err_res.get("ok"))
            all_new_errors = list((all_err_res.get("data") or {}).get("entries", [])) if all_err_ok else []
            if not all_err_ok:
                bridge_failed = True
                bridge_error = all_err_res.get("error")
                all_new_errors.append(
                    {
                        "level": "error",
                        "category": "BridgeClient",
                        "message": f"Failed to query final /logs: {all_err_res.get('error')}",
                        "error": all_err_res.get("error"),
                    }
                )
            if not final_state_ok:
                bridge_failed = True
                bridge_error = bridge_error or final_state_res.get("error")
                all_new_errors.append(
                    {
                        "level": "error",
                        "category": "BridgeClient",
                        "message": f"Failed to query final /state: {final_state_res.get('error')}",
                        "error": final_state_res.get("error"),
                    }
                )
            played_count = sum(1 for r in matrix_results if r.get("played"))
            failed_count = sum(1 for r in matrix_results if r["status"] == "fail")
            passed = (
                not bridge_failed
                and final_state_ok
                and all_err_ok
                and failed_count == 0
                and len(all_new_errors) == 0
                and played_count > 0
            )
            return {
                "passed": passed,
                "total_tested": len(matrix_results),
                "played_count": played_count,
                "unplayable_count": sum(1 for r in matrix_results if r["status"] == "unplayable"),
                "skipped_count": sum(1 for r in matrix_results if r["status"] == "skipped"),
                "failed_count": failed_count,
                "new_error_count": len(all_new_errors),
                "new_errors": all_new_errors,
                "bridge_error": bridge_error,
                "results": matrix_results,
                "state": final_state_res.get("data") if final_state_ok else None,
                "state_version": final_state_res.get("state_version", 0),
            }

        # Special Flow: rebuild_and_retest — build (deploy=False) -> offline api_check + pck_audit -> stop -> deploy -> launch
        if flow == "rebuild_and_retest":
            await _ctx_progress(ctx, 1, 6, "Step 1/6: Building project offline (without touching locked mods/ DLLs)...")
            build_target = "bridge" if not project_path else "custom"
            build_res = await proc_mgr.build_and_deploy(
                target=build_target,
                project_path=project_path,
                configuration="Release",
                deploy=False,
                deploy_dir=deploy_dir,
                mod_id=mod_id if project_path else None,
                timeout_s=max(timeout_s, 120.0),
            )
            steps.append({"step": "build_and_deploy", "ok": bool(build_res.get("ok")), "result": build_res})
            if not build_res.get("ok"):
                return make_error_envelope(
                    build_res.get("error_code", "BUILD_FAILED"),
                    "Build failed during rebuild_and_retest (running game was left untouched).",
                    details={"flow": flow, "steps": steps, "diagnostics": build_res.get("structured_diagnostics", [])},
                )

            # Step 2: Offline API-drift & PCK audit against freshly built bin/Release/ DLL/PCK
            await _ctx_progress(ctx, 2, 6, "Step 2/6: Running offline API-drift and PCK audit checks...")
            built_files = [str(p) for p in (build_res.get("built_files") or [])]
            artifact_files = built_files if built_files else [str(p) for p in (build_res.get("deployed_files") or [])]
            built_dll = next(
                (p for p in artifact_files if p.lower().endswith(".dll") and Path(p).is_file()),
                None,
            )
            api_target = built_dll or mod_id or (Path(project_path).stem if project_path else "Sts2McpBridge")
            api_check_res: dict[str, Any] | None = None
            if inspector.resolve_target_dll(api_target) is not None and cfg.inspector_exe_path.is_file():
                api_check_res = await inspector.inspect(mode="api_check", target=api_target)
                api_ok = bool(api_check_res.get("ok")) and (api_check_res.get("compatible") is not False)
                steps.append({"step": "api_check", "ok": api_ok, "result": api_check_res.get("report") or api_check_res})
                if api_check_res.get("compatible") is False or not api_check_res.get("ok"):
                    return make_ok_envelope(
                        {
                            "flow": flow,
                            "passed": False,
                            "reason": "api_drift_detected" if api_check_res.get("compatible") is False else "api_check_failed",
                            "api_check": api_check_res.get("report") or api_check_res,
                            "steps": steps,
                        }
                    )
            else:
                steps.append({"step": "api_check", "ok": True, "result": {"skipped": True, "reason": "inspector_or_dll_not_found"}})

            # Offline PCK audit if a .pck exists alongside the freshly built mod DLL or via mod_id
            pck_audit_res: dict[str, Any] | None = None
            candidate_pck: Path | None = None
            built_pck = next(
                (Path(p) for p in artifact_files if p.lower().endswith(".pck") and Path(p).is_file()),
                None,
            )
            if built_pck is not None:
                candidate_pck = built_pck
            elif built_dll is not None:
                sibling_pck = Path(built_dll).with_suffix(".pck")
                if sibling_pck.is_file():
                    candidate_pck = sibling_pck
            if candidate_pck is None and mod_id and mod_id.strip().lower() not in {"sts2", "base", "game", "sts2mcpbridge"}:
                resolved_mod_pck = inspector.resolve_target_pck(mod_id)
                if (
                    resolved_mod_pck is not None
                    and resolved_mod_pck.is_file()
                    and resolved_mod_pck.resolve() != cfg.base_pck_path.resolve()
                ):
                    candidate_pck = resolved_mod_pck

            if candidate_pck is not None and cfg.inspector_exe_path.is_file():
                pck_audit_res = await inspector.pck_audit(
                    target=str(candidate_pck),
                    dll_target=api_target if inspector.resolve_target_dll(api_target) is not None else None,
                )
                pck_ok = bool(pck_audit_res.get("ok")) and (pck_audit_res.get("healthy") is not False)
                steps.append({"step": "pck_audit", "ok": pck_ok, "result": pck_audit_res.get("report") or pck_audit_res})

            # Step 3: Stop running game, THEN deploy freshly built files (DLLs are now unlocked!), THEN launch
            await _ctx_progress(ctx, 3, 6, "Step 3/6: Stopping game, deploying built files, and relaunching...")
            stop_res = await proc_mgr.stop(timeout_s=10.0)
            steps.append({"step": "stop_game", "ok": bool(stop_res.get("ok")), "result": stop_res})
            if not stop_res.get("ok"):
                return make_error_envelope(
                    "STOP_FAILED",
                    "Failed to stop running SlayTheSpire2.exe during rebuild_and_retest.",
                    details={"flow": flow, "steps": steps},
                )

            resolved_proj_path = build_res.get("project") or project_path
            should_deploy_after_stop = bool(built_files) or (
                resolved_proj_path is not None and Path(resolved_proj_path).is_file()
            ) or (not project_path and cfg.bridge_project_path.is_file())
            if should_deploy_after_stop:
                deploy_res = proc_mgr.deploy_built_files(
                    target=build_target,
                    project_path=resolved_proj_path,
                    configuration="Release",
                    deploy_dir=deploy_dir,
                    mod_id=mod_id if project_path else None,
                    source_files=built_files or None,
                )
                steps.append({"step": "deploy_built_files", "ok": bool(deploy_res.get("ok")), "result": deploy_res})
                if not deploy_res.get("ok"):
                    return make_error_envelope(
                        deploy_res.get("error_code", "DEPLOY_IO_ERROR"),
                        deploy_res.get("message", "Failed to deploy built mod files after stopping game."),
                        details={"flow": flow, "steps": steps},
                    )

            if ensure_enabled:
                settings_file = cfg.resolve_settings_path()
                if settings_file.is_file():
                    proc_mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", enabled=True)
                    if mod_id and mod_id.lower() != "sts2mcpbridge":
                        proc_mgr.ensure_mod_enabled(mod_id=mod_id, enabled=True)

            launch_res = proc_mgr.launch(renderer=renderer, windowed=windowed, skip_intro=True)
            steps.append({"step": "launch_game", "ok": bool(launch_res.get("ok")), "result": launch_res})
            if not launch_res.get("ok"):
                return make_error_envelope(
                    launch_res.get("error_code", "LAUNCH_FAILED"),
                    "Failed to launch STS2 during rebuild_and_retest.",
                    details={"flow": flow, "steps": steps},
                )
            pid = launch_res.get("pid")
            health = await bridge.wait_for_health(
                timeout_s=timeout_s,
                require_ready=True,
                is_process_alive=(lambda: is_pid_running(int(pid))) if pid else None,
            )
            steps.append({"step": "wait_health", "ok": bool(health.get("ok")), "result": health.get("data") or health.get("error")})
            if not health.get("ok"):
                return make_error_envelope(
                    (health.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                    "Bridge failed to become ready after rebuild_and_retest restart.",
                    details={"flow": flow, "steps": steps},
                )

            # Step 4: Live /mod/diagnose (load + localization + Harmony audit)
            await _ctx_progress(ctx, 4, 6, "Step 4/6: Running live /mod/diagnose audit...")
            diag_res = await bridge.mod_diagnose(mod_id=mod_id or "", include_vanilla=include_vanilla)
            diag_data = diag_res.get("data") if diag_res.get("ok") else None
            diag_ok = bool(diag_res.get("ok")) and bool((diag_data or {}).get("healthy", False))
            steps.append({"step": "mod_diagnose", "ok": diag_ok, "result": diag_data or diag_res.get("error")})

            # Step 5: Baseline perf + optional snapshot load / unsaved run + card matrix
            await _ctx_progress(ctx, 5, 6, "Step 5/6: Capturing perf baseline & running combat checks...")
            if timescale is not None:
                await bridge.debug_helper("set_timescale", params={"scale": timescale})
            perf_before = await bridge.perf(reset_baseline=True, diff_baseline=False)
            ev_before = await bridge.events(since_seq=0, limit=1)
            ev_baseline_seq = int(((ev_before.get("data") or {}).get("latest_seq")) or 0)
            log_before = await bridge.logs(since_seq=0, limit=1)
            log_baseline_seq = int(((log_before.get("data") or {}).get("latest_seq")) or 0)

            if snapshot_name:
                snap_res = await bridge.snapshot_load(snapshot_name, wait_for_idle=True, timeout_ms=15000, return_state="standard")
                steps.append({"step": "snapshot_load", "ok": bool(snap_res.get("ok")), "result": snap_res.get("error") or "loaded"})
            elif character_id:
                start_res = await bridge.act(
                    action="start_run",
                    params={"character_id": character_id, "seed": seed, "ascension": ascension, "should_save": False, "force": True},
                    wait_for_idle=True,
                    timeout_ms=20000,
                    return_state="standard",
                )
                steps.append({"step": "start_run", "ok": bool(start_res.get("ok")), "result": start_res.get("error") or "ok"})
                if encounter_id and start_res.get("ok"):
                    enc_res = await bridge.debug_helper("start_encounter", params={"encounter_id": encounter_id}, wait_for_idle=True, timeout_ms=15000)
                    steps.append({"step": "start_encounter", "ok": bool(enc_res.get("ok")), "result": enc_res.get("data") or enc_res.get("error")})

            matrix_summary: dict[str, Any] | None = None
            if spawn_cards or character_id or snapshot_name:
                cards_list = list(spawn_cards or [])
                if not cards_list and (mod_id or character_id):
                    cat_res = await bridge.catalog("cards", query=catalog_query or "", mod_only=not include_vanilla, limit=max(1, min(int(max_cards), 200)))
                    if cat_res.get("ok"):
                        cards_list = [str(it["id"]) for it in (cat_res.get("data") or {}).get("items", []) if it.get("id")]
                if cards_list:
                    matrix_summary = await _run_card_matrix(cards_list[: max(1, min(int(max_cards), 200))], baseline_seq=log_baseline_seq)
                    steps.append({"step": "card_play_matrix", "ok": bool(matrix_summary["passed"]), "result": {"played": matrix_summary["played_count"], "failed": matrix_summary["failed_count"]}})

            # Step 6: Post-test perf delta, events, and new errors
            await _ctx_progress(ctx, 6, 6, "Step 6/6: Collecting perf delta, events, and error logs...")
            perf_after = await bridge.perf(reset_baseline=False, diff_baseline=True)
            ev_after = await bridge.events(since_seq=ev_baseline_seq, limit=200)
            err_after = await bridge.logs(since_seq=log_baseline_seq, limit=200, level="error,exception")
            err_after_ok = bool(err_after.get("ok"))
            new_errors = list((err_after.get("data") or {}).get("entries", [])) if err_after_ok else [
                {
                    "level": "error",
                    "category": "BridgeClient",
                    "message": f"Failed to query /logs after rebuild_and_retest: {err_after.get('error')}",
                    "error": err_after.get("error"),
                }
            ]

            all_ok = err_after_ok and all(bool(s.get("ok")) for s in steps) and len(new_errors) == 0
            return make_ok_envelope(
                {
                    "flow": flow,
                    "passed": all_ok,
                    "api_check": api_check_res.get("report") if api_check_res else None,
                    "pck_audit": pck_audit_res.get("report") or pck_audit_res if pck_audit_res else None,
                    "diagnose": diag_data,
                    "harmony_conflict_count": (diag_data or {}).get("harmony_conflict_count", 0),
                    "card_matrix": matrix_summary,
                    "perf_before": perf_before.get("data") if perf_before.get("ok") else None,
                    "perf_after": perf_after.get("data") if perf_after.get("ok") else None,
                    "perf_delta": (perf_after.get("data") or {}).get("delta") if perf_after.get("ok") else None,
                    "event_count": len((ev_after.get("data") or {}).get("entries", [])) if ev_after.get("ok") else 0,
                    "new_error_count": len(new_errors),
                    "new_errors": new_errors,
                    "steps": steps,
                },
                state_version=(matrix_summary or {}).get("state_version", diag_res.get("state_version", 0)),
            )

        # Step 1: Ensure bridge & explicitly requested mod_id enabled in settings.save
        if ensure_enabled:
            settings_file = cfg.resolve_settings_path()
            if settings_file.is_file():
                bridge_enable = proc_mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", enabled=True)
                steps.append({"step": "ensure_bridge_enabled", "ok": bridge_enable.get("ok"), "result": bridge_enable})
                if mod_id and mod_id.lower() != "sts2mcpbridge":
                    mod_enable = proc_mgr.ensure_mod_enabled(mod_id=mod_id, enabled=True)
                    steps.append({"step": "ensure_mod_enabled", "ok": mod_enable.get("ok"), "result": mod_enable})

        # Step 2: Ensure game is running & bridge is healthy
        health = await bridge.health(timeout_s=2.0)
        if restart or not (health.get("ok") and (health.get("data") or {}).get("ready")):
            if restart:
                stop_res = await proc_mgr.stop(timeout_s=10.0)
                steps.append({"step": "stop_game", "ok": bool(stop_res.get("ok")), "result": stop_res})
                if not stop_res.get("ok"):
                    return make_error_envelope(
                        "STOP_FAILED",
                        "Failed to stop running SlayTheSpire2.exe before restart in test flow.",
                        details={"flow": flow, "steps": steps},
                    )
            launch_res = proc_mgr.launch(renderer=renderer, windowed=windowed, skip_intro=True)
            steps.append({"step": "launch_game", "ok": launch_res.get("ok"), "result": launch_res})
            if not launch_res.get("ok"):
                return make_error_envelope(
                    launch_res.get("error_code", "LAUNCH_FAILED"),
                    launch_res.get("message", "Failed to launch STS2 in test flow."),
                    details={"flow": flow, "steps": steps},
                )
            pid = launch_res.get("pid")
            health = await bridge.wait_for_health(
                timeout_s=timeout_s,
                require_ready=True,
                is_process_alive=(lambda: is_pid_running(int(pid))) if pid else None,
            )
            steps.append({"step": "wait_health", "ok": health.get("ok"), "result": health.get("data") or health.get("error")})
            if not health.get("ok"):
                godot_errors = proc_mgr.read_godot_log(tail_lines=50, errors_only=True)
                return make_error_envelope(
                    (health.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                    "Game bridge did not become ready during test flow.",
                    details={
                        "flow": flow,
                        "steps": steps,
                        "godot_errors": godot_errors.get("entries", []) if godot_errors.get("ok") else [],
                    },
                )
        else:
            steps.append({"step": "reuse_healthy_bridge", "ok": True, "result": health.get("data")})

        # Flow A: audit_mod_localization (incl. Harmony patches & conflicts in v1.2)
        if flow == "audit_mod_localization":
            await _ctx_progress(ctx, 1, 2, f"Running /mod/diagnose for {mod_id or 'all mods'}...")
            diag_res = await bridge.mod_diagnose(mod_id=mod_id or "", include_vanilla=include_vanilla)
            steps.append(
                {
                    "step": "mod_diagnose",
                    "ok": bool(diag_res.get("ok")),
                    "result": diag_res.get("data") if diag_res.get("ok") else diag_res.get("error"),
                }
            )
            err_res = await bridge.logs(since_seq=0, limit=200, level="error,exception", contains=mod_id or "")
            err_ok = bool(err_res.get("ok"))
            mod_errors = list((err_res.get("data") or {}).get("entries", [])) if err_ok else [
                {
                    "level": "error",
                    "category": "BridgeClient",
                    "message": f"Failed to query /logs during audit_mod_localization: {err_res.get('error')}",
                    "error": err_res.get("error"),
                }
            ]
            diag_data = diag_res.get("data") or {}
            passed = bool(diag_res.get("ok")) and err_ok and bool(diag_data.get("healthy", False)) and len(mod_errors) == 0
            await _ctx_progress(ctx, 2, 2, f"Mod audit finished (passed={passed}).")
            return make_ok_envelope(
                {
                    "flow": flow,
                    "passed": passed,
                    "mod_id": mod_id or None,
                    "diagnose": diag_data if diag_res.get("ok") else None,
                    "diagnose_error": diag_res.get("error") if not diag_res.get("ok") else None,
                    "harmony_patches": diag_data.get("harmony_patches", []) if diag_res.get("ok") else [],
                    "harmony_conflict_count": diag_data.get("harmony_conflict_count", 0) if diag_res.get("ok") else 0,
                    "mod_error_count": len(mod_errors),
                    "mod_errors": mod_errors,
                    "steps": steps,
                },
                state_version=diag_res.get("state_version", 0),
            )

        # Flow B2: run_scenarios (v0.4.0 declarative mod/card assertion suite)
        if flow == "run_scenarios":
            assert preloaded_scenario is not None
            if timescale is not None and preloaded_scenario.get("timescale") is None:
                preloaded_scenario["timescale"] = timescale
            if character_id and not preloaded_scenario.get("character"):
                preloaded_scenario["character"] = character_id
            if snapshot_name and not preloaded_scenario.get("snapshot_name"):
                preloaded_scenario["snapshot_name"] = snapshot_name

            async def _scenario_progress(index: int, total: int, message: str) -> None:
                await _ctx_progress(ctx, index, max(total, 1), message)

            suite_res = await run_scenario_suite(
                bridge,
                preloaded_scenario,
                progress_callback=_scenario_progress,
            )
            markdown_report = render_scenario_markdown(suite_res)
            final_st = await bridge.state(detail="summary")
            steps.append(
                {
                    "step": "run_scenarios",
                    "ok": bool(suite_res.get("passed")),
                    "result": {
                        "suite_name": suite_res.get("suite_name"),
                        "passed_cases": suite_res.get("passed_cases"),
                        "total_cases": suite_res.get("total_cases"),
                    },
                }
            )
            return make_ok_envelope(
                {
                    "flow": flow,
                    **suite_res,
                    "markdown": markdown_report,
                    "steps": steps,
                },
                state_version=final_st.get("state_version", 0),
            )

        baseline_logs = await bridge.logs(since_seq=0, limit=1)
        baseline_seq = int(((baseline_logs.get("data") or {}).get("latest_seq")) or 0)

        # Flow B: card_play_matrix
        if flow == "card_play_matrix":
            if timescale is not None:
                ts_res = await bridge.debug_helper("set_timescale", params={"scale": timescale})
                steps.append({"step": "set_timescale", "ok": bool(ts_res.get("ok")), "result": ts_res.get("data") or ts_res.get("error")})

            cards_to_test: list[str] = list(spawn_cards or [])
            if not cards_to_test:
                cat_res = await bridge.catalog(
                    "cards",
                    query=catalog_query or "",
                    mod_only=not include_vanilla,
                    limit=max(1, min(int(max_cards), 200)),
                )
                steps.append({"step": "fetch_cards", "ok": bool(cat_res.get("ok")), "result": {"count": len((cat_res.get("data") or {}).get("items", []))}})
                if cat_res.get("ok"):
                    cards_to_test = [str(it["id"]) for it in (cat_res.get("data") or {}).get("items", []) if it.get("id")]
            cards_to_test = cards_to_test[: max(1, min(int(max_cards), 200))]

            cur_state_res = await bridge.state(detail="standard")
            cur_state = cur_state_res.get("data") if cur_state_res.get("ok") else {}
            if not (cur_state or {}).get("in_combat"):
                if character_id and (not (cur_state or {}).get("in_run") or restart):
                    start_res = await bridge.act(
                        action="start_run",
                        params={"character_id": character_id, "seed": seed, "ascension": ascension, "should_save": False, "force": True},
                        wait_for_idle=True,
                        timeout_ms=20000,
                        return_state="standard",
                    )
                    steps.append({"step": "start_run", "ok": bool(start_res.get("ok")), "result": start_res.get("error") or "ok"})
                    if start_res.get("ok"):
                        cur_state = (start_res.get("data") or {}).get("state") or {}
                if not (cur_state or {}).get("in_combat") and encounter_id:
                    enc_res = await bridge.debug_helper("start_encounter", params={"encounter_id": encounter_id}, wait_for_idle=True, timeout_ms=15000)
                    steps.append({"step": "start_encounter", "ok": bool(enc_res.get("ok")), "result": enc_res.get("data") or enc_res.get("error")})

            matrix = await _run_card_matrix(cards_to_test, baseline_seq=baseline_seq)
            sv = matrix.pop("state_version", 0)
            return make_ok_envelope(
                {
                    "flow": flow,
                    **matrix,
                    "steps": steps,
                },
                state_version=sv,
            )

        # Standard Flows: verify_mod_loaded / launch_and_start_run / quick_combat_check
        mod_verification: dict[str, Any] = {}
        mods_cat = await bridge.catalog("mods", query=mod_id or "", limit=100)
        mod_verification["mods"] = mods_cat.get("data") if mods_cat.get("ok") else mods_cat.get("error")
        mods_ok = bool(mods_cat.get("ok"))
        if mod_id:
            mods_ok = mods_ok and _catalog_match_count(mods_cat) > 0

        chars_ok = True
        if character_id:
            chars_cat = await bridge.catalog("characters", query=character_id, limit=50)
            cards_cat = await bridge.catalog("cards", query=catalog_query or character_id, mod_only=True, limit=50)
            mod_verification["characters"] = chars_cat.get("data") if chars_cat.get("ok") else chars_cat.get("error")
            mod_verification["modded_cards_count"] = (
                (cards_cat.get("data") or {}).get("filtered", 0) if cards_cat.get("ok") else None
            )
            chars_ok = bool(chars_cat.get("ok")) and _catalog_match_count(chars_cat) > 0
        steps.append({"step": "verify_catalog", "ok": mods_ok and chars_ok, "result": mod_verification})

        if timescale is not None:
            ts_res = await bridge.debug_helper("set_timescale", params={"scale": timescale})
            steps.append({"step": "set_timescale", "ok": bool(ts_res.get("ok")), "result": ts_res.get("data") or ts_res.get("error")})

        final_state: dict[str, Any] | None = None

        if flow in {"launch_and_start_run", "quick_combat_check"}:
            if not character_id:
                return make_error_envelope(
                    "INVALID_ARGUMENT",
                    f"flow='{flow}' requires 'character_id' (e.g. 'IRONCLAD' or 'CHARACTER.SAMPLE_HERO').",
                    details={"flow": flow, "steps": steps},
                )
            start_res = await bridge.act(
                action="start_run",
                params={
                    "character_id": character_id,
                    "seed": seed,
                    "ascension": ascension,
                    "should_save": False,
                    "force": True,
                },
                wait_for_idle=True,
                timeout_ms=20000,
                return_state="standard",
            )
            steps.append(
                {
                    "step": "start_run",
                    "ok": bool(start_res.get("ok")),
                    "result": start_res.get("data") if start_res.get("ok") else start_res.get("error"),
                }
            )
            if start_res.get("ok"):
                final_state = (start_res.get("data") or {}).get("state")

            if flow == "quick_combat_check" and start_res.get("ok"):
                if encounter_id:
                    enc_res = await bridge.debug_helper(
                        "start_encounter",
                        params={"encounter_id": encounter_id},
                        wait_for_idle=True,
                        timeout_ms=15000,
                    )
                    steps.append(
                        {
                            "step": "start_encounter",
                            "ok": bool(enc_res.get("ok")),
                            "result": enc_res.get("data") or enc_res.get("error"),
                        }
                    )
                for relic_id in spawn_relics or []:
                    r_res = await bridge.debug_helper("spawn_relic", params={"relic_id": relic_id})
                    steps.append({"step": f"spawn_relic:{relic_id}", "ok": bool(r_res.get("ok")), "result": r_res.get("data") or r_res.get("error")})
                for card_id in spawn_cards or []:
                    c_res = await bridge.debug_helper("spawn_card", params={"card_id": card_id, "pile": "hand"})
                    steps.append({"step": f"spawn_card:{card_id}", "ok": bool(c_res.get("ok")), "result": c_res.get("data") or c_res.get("error")})

        state_res = await bridge.state(detail="standard")
        if state_res.get("ok"):
            final_state = state_res.get("data")

        shot_data: dict[str, Any] | None = None
        if capture_screenshot:
            shot_target = screenshot_path
            if not shot_target:
                shot_target = _resolve_default_screenshot_path(f"flow_{flow}")
            shot_res = await bridge.screenshot(path=shot_target)
            shot_data = shot_res.get("data") if shot_res.get("ok") else shot_res.get("error")
            steps.append({"step": "screenshot", "ok": bool(shot_res.get("ok")), "result": shot_data})

        err_logs = await bridge.logs(since_seq=baseline_seq, limit=200, level="error,exception")
        err_logs_ok = bool(err_logs.get("ok"))
        new_errors = list((err_logs.get("data") or {}).get("entries", [])) if err_logs_ok else [
            {
                "level": "error",
                "category": "BridgeClient",
                "message": f"Failed to query /logs during {flow}: {err_logs.get('error')}",
                "error": err_logs.get("error"),
            }
        ]

        all_steps_ok = all(bool(s.get("ok")) for s in steps)
        passed = err_logs_ok and all_steps_ok and len(new_errors) == 0

        return make_ok_envelope(
            {
                "flow": flow,
                "passed": passed,
                "new_error_count": len(new_errors),
                "new_errors": new_errors,
                "mod_verification": mod_verification,
                "steps": steps,
                "state": final_state,
                "screenshot": shot_data,
            },
            state_version=state_res.get("state_version", 0),
        )

    # ------------------------------------------------------------------
    # Tool 10: sts2_snapshot
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_snapshot",
        title="STS2 Isolated Run Checkpoints",
        description=(
            "Save, load, list, or delete isolated STS2 run checkpoints in STS2_MCP_SNAPSHOT_DIR "
            "(never overwrites the player's real current_run.save). Operations: 'save', 'load', 'list', 'delete'."
        ),
        annotations=_annotations("STS2 Isolated Run Checkpoints", read_only=False, destructive=True, idempotent=False),
        structured_output=True,
    )
    async def sts2_snapshot(
        operation: Literal["save", "load", "list", "delete"] = "list",
        name: str | None = None,
        overwrite: bool = True,
        wait_for_idle: bool = True,
        timeout_ms: int = 15000,
        return_state: Literal["none", "summary", "standard", "full"] = "standard",
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        if operation == "list":
            return await bridge.snapshot_list()

        if not name or not name.strip():
            return make_error_envelope("INVALID_ARGUMENT", f"operation='{operation}' requires a non-empty snapshot 'name'.")
        clean_name = name.strip()

        if operation == "save":
            return await bridge.snapshot_save(clean_name, overwrite=overwrite)
        if operation == "load":
            res = await bridge.snapshot_load(
                clean_name,
                wait_for_idle=wait_for_idle,
                timeout_ms=timeout_ms,
                return_state=return_state,
            )
            _invalidate_state_cache(ctx)
            return res
        if operation == "delete":
            return await bridge.snapshot_delete(clean_name)

        return make_error_envelope("INVALID_ARGUMENT", f"Unknown snapshot operation: {operation}")

    # ------------------------------------------------------------------
    # Tool 11: sts2_inspect_code (offline)
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_inspect_code",
        title="STS2 Offline Code, Diff & API-Drift Inspector",
        description=(
            "Inspect and decompile Slay the Spire 2 (sts2.dll) or any mod DLL completely offline via Sts2Inspector.exe. "
            "Modes: 'find', 'subclasses', 'members', 'decompile' (`Type` or `Type::Method`), 'strings', 'refs', "
            "'callgraph' (callers/callees), 'api_check' (offline TypeRef/MemberRef + Harmony target drift check), "
            "and 'diff' (compare baseline `compare_to` DLL against `target` DLL, optionally filtered by `namespace`, "
            "`query`, `mod_target`, and `include_private`). Supports batch queries[] for fewer round-trips."
        ),
        annotations=_annotations("STS2 Offline Code, Diff & API-Drift Inspector", read_only=True, destructive=False, idempotent=True),
        structured_output=True,
    )
    async def sts2_inspect_code(
        mode: Literal["find", "subclasses", "members", "decompile", "strings", "refs", "callgraph", "api_check", "diff"] = "find",
        query: str = "",
        queries: list[str] | None = None,
        target: str = "sts2",
        compare_to: str | None = None,
        namespace: str | None = None,
        mod_target: str | None = None,
        include_private: bool = False,
        include_all: bool = False,
        direction: Literal["callers", "callees", "both"] = "both",
        depth: int = 2,
        max_results: int = 200,
        max_chars: int = 40000,
    ) -> dict[str, Any]:
        res = await inspector.inspect(
            mode=mode,
            query=query,
            queries=queries,
            target=target,
            compare_to=compare_to,
            namespace=namespace,
            mod_target=mod_target,
            include_private=include_private,
            include_all=include_all,
            direction=direction,
            depth=depth,
            max_results=max_results,
            max_chars=max_chars,
        )
        if res.get("ok"):
            return make_ok_envelope(res)
        return make_error_envelope(
            res.get("error_code", "INSPECT_FAILED"),
            res.get("message") or res.get("stderr") or f"Sts2Inspector exited with code {res.get('exit_code')}",
            details=res,
        )

    # ------------------------------------------------------------------
    # Tool 12: sts2_events (v0.3.0)
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_events",
        title="STS2 Combat & Run Event Timeline",
        description=(
            "Query structured combat and run event history from the bridge ring buffer "
            "(all 17 CombatManager.History entry types + combat lifecycle + screen transitions + optional "
            "MapPointHistory). Filter by since_seq, kind, round, and actor."
        ),
        annotations=_annotations("STS2 Combat & Run Event Timeline", read_only=True, destructive=False, idempotent=True),
        structured_output=True,
    )
    async def sts2_events(
        since_seq: int = 0,
        limit: int = 100,
        kind: str = "",
        round: int | None = None,
        actor: str = "",
        include_run_history: bool = False,
    ) -> dict[str, Any]:
        return await bridge.events(
            since_seq=since_seq,
            limit=limit,
            kind=kind,
            round_num=round,
            actor=actor,
            include_run_history=include_run_history,
        )

    # ------------------------------------------------------------------
    # Tool 13: sts2_assets (v0.3.0 / v0.4.0 audit, offline)
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_assets",
        title="STS2 Offline Godot PCK, Audit & Localization Inspector",
        description=(
            "Inspect Godot 4 .pck archives (base game SlayTheSpire2.pck or any mod .pck) completely offline "
            "via Sts2Inspector.exe. Modes: 'list', 'search', 'read_text', 'localization', 'check_loc', and "
            "'audit' (comprehensive offline .pck integrity, missing res:// reference, UID, and localization audit "
            "with optional `dll_target` and `base_pck`)."
        ),
        annotations=_annotations("STS2 Offline Godot PCK, Audit & Localization Inspector", read_only=True, destructive=False, idempotent=True),
        structured_output=True,
    )
    async def sts2_assets(
        mode: Literal["list", "search", "read_text", "localization", "check_loc", "audit"] = "list",
        query: str = "",
        path: str = "",
        target: str = "sts2",
        extensions: str = "",
        lang: str = "eng",
        dll_target: str | None = None,
        base_pck: str | None = None,
        max_results: int = 100,
        max_chars: int = 40000,
    ) -> dict[str, Any]:
        res = await inspector.inspect_assets(
            mode=mode,
            query=query,
            path=path,
            target=target,
            extensions=extensions,
            lang=lang,
            dll_target=dll_target,
            base_pck=base_pck,
            max_results=max_results,
            max_chars=max_chars,
        )
        if res.get("ok"):
            return make_ok_envelope(res)
        return make_error_envelope(
            res.get("error_code", "ASSETS_FAILED"),
            res.get("message") or res.get("stderr") or f"Sts2Inspector exited with code {res.get('exit_code')}",
            details=res,
        )

    # ------------------------------------------------------------------
    # MCP Resources (8: 7 static + 1 template)
    # ------------------------------------------------------------------
    @mcp.resource(
        "sts2://health",
        name="sts2_health",
        description="Live STS2 bridge health status combined with local process status.",
        mime_type="application/json",
    )
    async def resource_health() -> str:
        proc_status = proc_mgr.status()
        health_res = await bridge.health(timeout_s=2.0)
        return to_json(
            make_ok_envelope(
                {
                    "process": proc_status,
                    "bridge_healthy": bool(health_res.get("ok")),
                    "bridge_health": health_res.get("data") if health_res.get("ok") else None,
                    "bridge_error": health_res.get("error") if not health_res.get("ok") else None,
                },
                state_version=health_res.get("state_version", 0),
            )
        )

    @mcp.resource(
        "sts2://state",
        name="sts2_state_snapshot",
        description="Live STS2 game state snapshot (standard detail) with legal_actions.",
        mime_type="application/json",
    )
    async def resource_state() -> str:
        return to_json(await bridge.state(detail="standard"))

    @mcp.resource(
        "sts2://logs/errors",
        name="sts2_error_logs",
        description="Error and exception entries from the live bridge buffer and offline godot.log.",
        mime_type="application/json",
    )
    async def resource_log_errors() -> str:
        bridge_res = await bridge.logs(since_seq=0, limit=200, level="error,exception")
        file_res = proc_mgr.read_godot_log(tail_lines=200, errors_only=True)
        return to_json(
            make_ok_envelope(
                {
                    "bridge": bridge_res.get("data") if bridge_res.get("ok") else None,
                    "bridge_error": bridge_res.get("error") if not bridge_res.get("ok") else None,
                    "godot_file": file_res,
                },
                state_version=bridge_res.get("state_version", 0),
            )
        )

    @mcp.resource(
        "sts2://events",
        name="sts2_recent_events",
        description="Recent structured combat and run event history from GET /events.",
        mime_type="application/json",
    )
    async def resource_events() -> str:
        return to_json(await bridge.events(since_seq=0, limit=100, include_run_history=False))

    @mcp.resource(
        "sts2://perf",
        name="sts2_perf_telemetry",
        description="Live Godot performance, orphan-node, and .NET GC telemetry from GET /perf.",
        mime_type="application/json",
    )
    async def resource_perf() -> str:
        return to_json(await bridge.perf(reset_baseline=False, diff_baseline=True))

    @mcp.resource(
        "sts2://catalog/{kind}",
        name="sts2_catalog_by_kind",
        description="Runtime ModelDb catalog for a given kind (characters, cards, relics, potions, powers, encounters, events, monsters, acts, mods).",
        mime_type="application/json",
    )
    async def resource_catalog(kind: str) -> str:
        return to_json(await bridge.catalog(kind, limit=200))

    def _read_doc_resource(path: Path, filename: str, title: str, github_rel_path: str) -> str:
        if path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                pass
        try:
            bundled = importlib.resources.files("sts2_mcp").joinpath("docs", filename)
            if bundled.is_file():
                return bundled.read_text(encoding="utf-8")
        except Exception:
            pass
        return (
            f"# {title}\n\n"
            f"- **Server Version:** `{__version__}`\n"
            f"- **Protocol Version:** `{__protocol_version__}`\n\n"
            f"The local markdown document (`docs/{filename}`) is not present in this standalone package "
            f"environment (looked at `{path}`).\n\n"
            f"Read the canonical document online at:\n"
            f"https://github.com/just1cez/sts2_mcp/blob/main/{github_rel_path}\n"
        )

    @mcp.resource(
        "sts2://docs/protocol",
        name="sts2_protocol_doc",
        description="Canonical STS2 MCP Bridge HTTP Protocol Specification (docs/protocol.md).",
        mime_type="text/markdown",
    )
    def resource_protocol_doc() -> str:
        return _read_doc_resource(
            cfg.protocol_doc_path,
            "protocol.md",
            "STS2 MCP Bridge HTTP Protocol Specification",
            "docs/protocol.md",
        )

    @mcp.resource(
        "sts2://docs/api-notes",
        name="sts2_api_notes_doc",
        description="Verified Slay the Spire 2 sts2.dll decompilation reference (docs/sts2-api-notes.md).",
        mime_type="text/markdown",
    )
    def resource_api_notes_doc() -> str:
        return _read_doc_resource(
            cfg.api_notes_doc_path,
            "sts2-api-notes.md",
            "Slay the Spire 2 API Notes",
            "docs/sts2-api-notes.md",
        )

    # ------------------------------------------------------------------
    # MCP Prompts (4)
    # ------------------------------------------------------------------
    @mcp.prompt(
        name="test_character_mod",
        description="End-to-end testing workflow for a Slay the Spire 2 custom character mod.",
    )
    def prompt_test_character_mod(
        mod_id: str,
        character_id: str = "",
        seed: str = "MCPTEST001",
    ) -> str:
        char_hint = character_id or f"discover via sts2_catalog(kind='characters', mod_only=True, query='{mod_id}')"
        return (
            f"Run a complete automated mod test for `{mod_id}` (character: `{char_hint}`, seed: `{seed}`):\n"
            f"1. Offline preflight: call `sts2_inspect_code(mode='api_check', target='{mod_id}')` and `sts2_assets(mode='check_loc', target='{mod_id}')`.\n"
            f"2. Call `sts2_process(operation='status')`. If the game isn't running, call "
            f"`sts2_process(operation='ensure_mod_enabled', mod_id='{mod_id}')` and `sts2_process(operation='launch', windowed=True, skip_intro=True)`.\n"
            f"3. Run `sts2_test_flow(flow='audit_mod_localization', mod_id='{mod_id}')` to verify load status, localization, and Harmony patch conflicts.\n"
            f"4. Query `sts2_catalog` for `characters`, `cards`, `relics`, and `powers` with `mod_only=True, query='{mod_id}'`.\n"
            f"5. Capture a perf baseline via `sts2_scene(mode='perf', reset_baseline=True)`, start an unsaved test run (`should_save: false`), and run `sts2_test_flow(flow='card_play_matrix', mod_id='{mod_id}', timescale=3.0)`.\n"
            f"6. Inspect character Spine visuals via `sts2_scene(filter='Spine', max_depth=8)`, test switching animations, and capture full + cropped/annotated `sts2_screenshot` images.\n"
            f"7. Check `sts2_scene(mode='perf')` for orphan-node leaks, `sts2_events` for any failed card triggers, and `sts2_logs(source='both', errors_only=True)`."
        )

    @mcp.prompt(
        name="diagnose_mod_crash",
        description="Structured crash & exception triage playbook for STS2 mods (works online or offline).",
    )
    def prompt_diagnose_mod_crash(
        mod_id: str = "",
        symptom: str = "",
    ) -> str:
        mod_clause = f" focused on mod `{mod_id}`" if mod_id else ""
        symptom_clause = f" Symptom reported: {symptom}" if symptom else ""
        return (
            f"Diagnose a Slay the Spire 2 mod crash or error{mod_clause}.{symptom_clause}\n"
            f"1. Pull offline and live logs immediately with `sts2_logs(source='both', errors_only=True, list_files=True)`.\n"
            f"2. Run `sts2_inspect_code(mode='api_check', target='{mod_id or '<ModId>'}')` to catch missing sts2.dll types/members or broken Harmony targets immediately.\n"
            f"3. Use `sts2_inspect_code(mode='callgraph', target='sts2', query='<Namespace.Type::Method>')` and `mode='decompile'` to trace exact vanilla call flows.\n"
            f"4. If the game is running, inspect `sts2_events(limit=50)` for exact combat events leading up to the error, `sts2_test_flow(flow='audit_mod_localization', mod_id='{mod_id}')`, and `sts2_scene(mode='perf')`.\n"
            f"5. Summarize the root cause with exact file/method references and concrete code fix recommendations."
        )

    @mcp.prompt(
        name="play_sts2_run",
        description="Tactical gameplay loop instructions for playing Slay the Spire 2 via native MCP tools.",
    )
    def prompt_play_sts2_run(
        character_id: str = "IRONCLAD",
        seed: str = "",
        goal: str = "complete Act 1",
    ) -> str:
        seed_note = f", seed `{seed}`" if seed else ""
        return (
            f"Play a Slay the Spire 2 run as `{character_id}`{seed_note} with goal: {goal}.\n"
            f"1. Call `sts2_state(format='compact')` (or `diff=True` on consecutive turns) to inspect screen, `state_version`, `incoming_damage`, `orbs`, `allies`, `legal_actions`, and co-op `players[]` with minimal token usage.\n"
            f"2. Pass `expected_state_version=<state_version>`, `wait_for_idle=True`, and `return_format='compact'` on `sts2_act` calls.\n"
            f"3. Use `sts2_act(action='wait_for', params={{...}})` instead of blind polling when waiting for transitions or combat events, and inspect `sts2_events` to verify combat outcomes.\n"
            f"4. Before elites/bosses or risky events, checkpoint safely with `sts2_snapshot(operation='save', name='floor_N')` (isolated from real saves).\n"
            f"5. Handle combat, `hand_select`, `rewards`, `card_reward` alternatives, `rest_site`, `shop`, `treasure`, `event`/`dialogue`, and `map_move` cleanly."
        )

    @mcp.prompt(
        name="migrate_mod_after_game_update",
        description="Guided Early Access migration checklist when a Slay the Spire 2 patch breaks a mod.",
    )
    def prompt_migrate_mod_after_game_update(
        mod_id: str,
        game_version: str = "",
    ) -> str:
        ver_note = f" to STS2 `{game_version}`" if game_version else " after a Slay the Spire 2 game update"
        return (
            f"Migrate mod `{mod_id}`{ver_note}:\n"
            f"1. Run offline API-drift analysis: `sts2_inspect_code(mode='api_check', target='{mod_id}')` and (if you have a backup of the previous `sts2.dll`) `sts2_inspect_code(mode='diff', compare_to='<path/to/old_sts2.dll>', target='sts2', mod_target='{mod_id}')` to list every broken `TypeRef`, `MemberRef`, signature change, and `[HarmonyPatch]` target.\n"
            f"2. For each missing or changed symbol, search replacements with `sts2_inspect_code(mode='find', target='sts2', query='...')`, inspect signatures via `mode='members'` / `mode='callgraph'`, and `mode='decompile'` the updated vanilla methods.\n"
            f"3. Check localization & asset integrity offline using `sts2_assets(mode='audit', target='{mod_id}', dll_target='{mod_id}')`, `sts2_assets(mode='localization', target='sts2', query='...')`, and `sts2_assets(mode='check_loc', target='{mod_id}')`.\n"
            f"4. Apply code fixes in the mod project, then run `sts2_test_flow(flow='rebuild_and_retest', mod_id='{mod_id}', project_path='<path/to/Mod.csproj>')` and `sts2_test_flow(flow='run_scenarios', scenario_path='<path/to/scenarios.json>')` to verify clean build, zero API drift, zero PCK/localization errors, zero Harmony conflicts, and passing scenario assertions."
        )

    return mcp
