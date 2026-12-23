"""MCPServer implementation exposing 11 STS2 tools, 6 resources, and 3 prompts."""

from __future__ import annotations

import base64
import logging
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ImageContent, TextContent

from . import __version__
from .bridge_client import BridgeClient
from .code_inspector import CodeInspector
from .config import ServerConfig
from .models import make_error_envelope, make_ok_envelope, to_json
from .process_manager import ProcessManager, is_pid_running

logger = logging.getLogger("sts2_mcp")


def configure_stderr_logging(level: str = "INFO") -> None:
    """Configure logging strictly to stderr so stdout remains reserved for MCP JSON-RPC."""
    numeric = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "stream", None) is sys.stdout:
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.handlers = [handler]
    root.setLevel(numeric)


def create_server(
    config: ServerConfig | None = None,
    *,
    bridge_client: BridgeClient | None = None,
    process_manager: ProcessManager | None = None,
    code_inspector: CodeInspector | None = None,
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO",
) -> MCPServer:
    """Create and configure the sts2-mcp MCPServer instance (11 tools, 6 resources, 3 prompts)."""
    cfg = config or ServerConfig()
    bridge = bridge_client or BridgeClient(cfg.bridge_url, timeout_s=cfg.http_timeout_s)
    proc_mgr = process_manager or ProcessManager(cfg)
    inspector = code_inspector or CodeInspector(cfg)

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
            "Slay the Spire 2 MCP Server (protocol v1.1) for mod testing, code inspection, and gameplay automation. "
            "Use sts2_process to build/enable/launch the game, sts2_state and sts2_act for native gameplay across all "
            "rooms & overlays, sts2_snapshot for isolated run checkpoints, sts2_debug and sts2_catalog for mod testing, "
            "sts2_scene and sts2_screenshot (full or node-cropped) for focusless UI/Spine debugging, sts2_logs for "
            "live bridge & offline godot.log diagnostics, sts2_inspect_code for offline sts2.dll/mod decompilation, "
            "and sts2_test_flow for end-to-end mod verification, localization audits, and card play matrices."
        ),
        log_level=log_level,
        lifespan=_lifespan,
    )

    # ------------------------------------------------------------------
    # Tool 1: sts2_process
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_process",
        description=(
            "Manage Slay the Spire 2 process, mod builds, and settings.save. "
            "Operations: 'status', 'launch', 'stop', 'restart', 'build_and_deploy', 'ensure_mod_enabled'."
        ),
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
        mod_id: str = "Sts2McpBridge",
        source: str | None = None,
        enabled: bool = True,
        full_console: bool | None = None,
        skip_intro_logo: bool | None = None,
        fullscreen: bool | None = None,
        settings_path: str | None = None,
        backup: bool = True,
    ) -> str:
        if operation == "status":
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

        if operation == "stop":
            res = await proc_mgr.stop(pid=pid, force=force, timeout_s=min(timeout_s, 30.0))
            if res.get("ok"):
                return to_json(make_ok_envelope(res))
            return to_json(make_error_envelope("STOP_FAILED", "Failed to stop SlayTheSpire2.exe", details=res))

        if operation == "launch":
            launch_res = proc_mgr.launch(
                renderer=renderer,
                windowed=windowed,
                skip_intro=skip_intro,
                width=width,
                height=height,
                extra_args=extra_args,
            )
            if not launch_res.get("ok"):
                return to_json(
                    make_error_envelope(
                        launch_res.get("error_code", "LAUNCH_FAILED"),
                        launch_res.get("message", "Failed to launch SlayTheSpire2.exe"),
                        details=launch_res,
                    )
                )

            launched_pid = launch_res.get("pid")
            health_res: dict[str, Any] | None = None
            if wait_ready:
                alive_check = (lambda: is_pid_running(int(launched_pid))) if launched_pid else None
                health_res = await bridge.wait_for_health(
                    timeout_s=timeout_s,
                    require_ready=True,
                    is_process_alive=alive_check,
                )
                if not health_res.get("ok"):
                    godot_errors = proc_mgr.read_godot_log(tail_lines=50, errors_only=True)
                    return to_json(
                        make_error_envelope(
                            (health_res.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                            (health_res.get("error") or {}).get("message", "Bridge failed to become ready."),
                            details={
                                "launch": launch_res,
                                "health_error": health_res.get("error"),
                                "recent_godot_errors": godot_errors.get("entries", []) if godot_errors.get("ok") else [],
                            },
                        )
                    )

            return to_json(
                make_ok_envelope(
                    {
                        "launch": launch_res,
                        "bridge_health": health_res.get("data") if health_res else None,
                    },
                    state_version=(health_res or {}).get("state_version", 0),
                )
            )

        if operation == "restart":
            stop_res = await proc_mgr.stop(pid=pid, force=force, timeout_s=10.0)
            if not stop_res.get("ok"):
                return to_json(
                    make_error_envelope("STOP_FAILED", "Could not stop existing game before restart.", details=stop_res)
                )
            launch_res = proc_mgr.launch(
                renderer=renderer,
                windowed=windowed,
                skip_intro=skip_intro,
                width=width,
                height=height,
                extra_args=extra_args,
            )
            if not launch_res.get("ok"):
                return to_json(
                    make_error_envelope(
                        launch_res.get("error_code", "LAUNCH_FAILED"),
                        launch_res.get("message", "Failed to relaunch SlayTheSpire2.exe"),
                        details={"stop": stop_res, "launch": launch_res},
                    )
                )
            launched_pid = launch_res.get("pid")
            health_res = None
            if wait_ready:
                alive_check = (lambda: is_pid_running(int(launched_pid))) if launched_pid else None
                health_res = await bridge.wait_for_health(
                    timeout_s=timeout_s,
                    require_ready=True,
                    is_process_alive=alive_check,
                )
                if not health_res.get("ok"):
                    godot_errors = proc_mgr.read_godot_log(tail_lines=50, errors_only=True)
                    return to_json(
                        make_error_envelope(
                            (health_res.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                            (health_res.get("error") or {}).get("message", "Bridge did not become ready after restart."),
                            details={
                                "stop": stop_res,
                                "launch": launch_res,
                                "health_error": health_res.get("error"),
                                "recent_godot_errors": godot_errors.get("entries", []) if godot_errors.get("ok") else [],
                            },
                        )
                    )
            return to_json(
                make_ok_envelope(
                    {
                        "stop": stop_res,
                        "launch": launch_res,
                        "bridge_health": health_res.get("data") if health_res else None,
                    },
                    state_version=(health_res or {}).get("state_version", 0),
                )
            )

        if operation == "build_and_deploy":
            custom_mod_id = None
            if (project_path or target.strip().lower() != "bridge") and mod_id != "Sts2McpBridge":
                custom_mod_id = mod_id
            res = await proc_mgr.build_and_deploy(
                target=target,
                project_path=project_path,
                configuration=configuration,
                deploy=deploy,
                deploy_dir=deploy_dir,
                mod_id=custom_mod_id,
                timeout_s=max(timeout_s, 120.0),
            )
            if res.get("ok"):
                return to_json(make_ok_envelope(res))
            return to_json(
                make_error_envelope(
                    res.get("error_code", "BUILD_FAILED"),
                    res.get("message", f"dotnet build failed with exit code {res.get('exit_code')}"),
                    details=res,
                )
            )

        if operation == "ensure_mod_enabled":
            res = proc_mgr.ensure_mod_enabled(
                mod_id=mod_id,
                source=source,
                enabled=enabled,
                full_console=full_console,
                skip_intro_logo=skip_intro_logo,
                fullscreen=fullscreen,
                settings_path=settings_path,
                backup=backup,
            )
            if res.get("ok"):
                return to_json(make_ok_envelope(res))
            return to_json(
                make_error_envelope(
                    res.get("error_code", "SETTINGS_UPDATE_FAILED"),
                    res.get("message", "Failed to update settings.save"),
                    details=res,
                )
            )

        return to_json(make_error_envelope("INVALID_ARGUMENT", f"Unknown operation: {operation}"))

    # ------------------------------------------------------------------
    # Tool 2: sts2_logs
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_logs",
        description=(
            "Query STS2 logs and exceptions from the live in-game bridge ring buffer ('bridge'), "
            "the offline godot.log file ('godot_file'), or 'both' (default). Works even if the game crashed."
        ),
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
    ) -> str:
        effective_level = "error,exception" if (errors_only and not level.strip()) else level

        if source == "bridge":
            res = await bridge.logs(
                since_seq=since_seq,
                limit=limit,
                level=effective_level,
                contains=contains,
                category=category,
            )
            return to_json(res)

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
                return to_json(make_ok_envelope({"godot_file": file_res}))
            return to_json(
                make_error_envelope(
                    file_res.get("error_code", "LOG_READ_FAILED"),
                    file_res.get("message", "Failed to read godot.log"),
                    details=file_res,
                )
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

    # ------------------------------------------------------------------
    # Tool 3: sts2_state
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_state",
        description=(
            "Fetch current STS2 game state snapshot (screen, run, combat with incoming_damage/orbs/allies/"
            "hand/piles/enemies/intents/powers, map, active overlay/options/alternatives/selected_indices, "
            "legal_actions, is_idle, and state_version)."
        ),
    )
    async def sts2_state(
        detail: Literal["summary", "standard", "full"] = "standard",
    ) -> str:
        return to_json(await bridge.state(detail=detail))

    # ------------------------------------------------------------------
    # Tool 4: sts2_act
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_act",
        description=(
            "Execute one native STS2 game action or a sequential batch of actions "
            "(start_run, abandon_run, continue_run, play_card, use_potion, discard_potion, "
            "end_turn, choose_option, choose_cards, proceed, skip, map_move, open_map, close_map, wait_idle) "
            "with optional expected_state_version guard and wait_for_idle settlement."
        ),
    )
    async def sts2_act(
        action: str | None = None,
        params: dict[str, Any] | None = None,
        actions: list[dict[str, Any]] | None = None,
        expected_state_version: int | None = None,
        wait_for_idle: bool = True,
        timeout_ms: int = 10000,
        return_state: Literal["none", "summary", "standard", "full"] = "standard",
        stop_on_error: bool = True,
    ) -> str:
        res = await bridge.act(
            action=action,
            params=params,
            actions=actions,
            expected_state_version=expected_state_version,
            wait_for_idle=wait_for_idle,
            timeout_ms=timeout_ms,
            return_state=return_state,
            stop_on_error=stop_on_error,
        )
        return to_json(res)

    # ------------------------------------------------------------------
    # Tool 5: sts2_debug
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_debug",
        description=(
            "Execute raw STS2 DevConsole commands (mode='console', e.g. command='card STRIKE_IRONCLAD') "
            "or high-level mod-testing helpers (mode='helper', e.g. set_timescale, spawn_card, spawn_relic, "
            "spawn_potion, set_hp, set_gold, set_energy, set_block, apply_power, kill_all_enemies, "
            "win_combat, start_encounter, open_room, draw_cards, heal_full, list_helpers)."
        ),
    )
    async def sts2_debug(
        mode: Literal["helper", "console"] = "helper",
        command: str | None = None,
        helper: str | None = None,
        params: dict[str, Any] | None = None,
        wait_for_idle: bool = True,
        timeout_ms: int = 5000,
    ) -> str:
        resolved_mode = mode
        if command and not helper:
            resolved_mode = "console"
        elif helper and not command:
            resolved_mode = "helper"

        if resolved_mode == "console":
            if not command or not command.strip():
                return to_json(make_error_envelope("INVALID_ARGUMENT", "mode='console' requires a non-empty 'command'."))
            return to_json(
                await bridge.debug_console(
                    command.strip(),
                    wait_for_idle=wait_for_idle,
                    timeout_ms=timeout_ms,
                )
            )

        if not helper or not helper.strip():
            return to_json(make_error_envelope("INVALID_ARGUMENT", "mode='helper' requires a non-empty 'helper' name."))
        return to_json(
            await bridge.debug_helper(
                helper.strip(),
                params=params,
                wait_for_idle=wait_for_idle,
                timeout_ms=timeout_ms,
            )
        )

    # ------------------------------------------------------------------
    # Tool 6: sts2_catalog
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_catalog",
        description=(
            "Search dynamically registered runtime STS2 entities from ModelDb (including custom modded entities). "
            "Kinds: characters, cards, relics, potions, powers, encounters, events, monsters, acts, mods."
        ),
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
    ) -> str:
        return to_json(
            await bridge.catalog(
                kind,
                query=query,
                mod_only=mod_only,
                character_id=character_id,
                limit=limit,
                offset=offset,
            )
        )

    # ------------------------------------------------------------------
    # Tool 7: sts2_scene
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_scene",
        description=(
            "Inspect the live Godot SceneTree (node hierarchy, transforms, Control global_rect, visibility, "
            "Control text, AnimationPlayer & SpineSprite state including full animations list) or safely set "
            "a node property / trigger an animation on the main thread."
        ),
    )
    async def sts2_scene(
        mode: Literal["inspect", "set"] = "inspect",
        path: str = "/root",
        max_depth: int = 3,
        filter: str = "",
        visible_only: bool = False,
        include_props: bool = True,
        max_nodes: int = 300,
        property: str | None = None,
        value: Any = None,
    ) -> str:
        if mode == "set":
            if not property or not property.strip():
                return to_json(make_error_envelope("INVALID_ARGUMENT", "mode='set' requires 'property'."))
            return to_json(await bridge.scene_set(path=path, property_name=property.strip(), value=value))

        return to_json(
            await bridge.scene(
                path=path,
                max_depth=max_depth,
                filter_text=filter,
                visible_only=visible_only,
                include_props=include_props,
                max_nodes=max_nodes,
            )
        )

    # ------------------------------------------------------------------
    # Tool 8: sts2_screenshot
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_screenshot",
        description=(
            "Capture a focusless Godot Viewport PNG screenshot directly from the running game "
            "(does not require foreground window focus). Supports optional crop_node_path (Control global_rect) "
            "or crop_rect ({x,y,width,height}), max_width downscaling, and inline MCP image return."
        ),
    )
    async def sts2_screenshot(
        path: str | None = None,
        viewport_path: str | None = None,
        max_width: int | None = None,
        crop_node_path: str | None = None,
        crop_rect: dict[str, int] | None = None,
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
        if not target_path and cfg.screenshot_dir is not None:
            cfg.screenshot_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:-3]
            target_path = str(cfg.screenshot_dir / f"sts2_{stamp}.png")

        res = await bridge.screenshot(
            path=target_path,
            viewport_path=viewport_path,
            max_width=max_width,
            crop_node_path=crop_node_path,
            crop_rect=crop_rect,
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
        description=(
            "Run composite mod-testing closed-loop workflows: "
            "'launch_and_start_run', 'verify_mod_loaded', 'quick_combat_check', "
            "'audit_mod_localization' (runs /mod/diagnose localization & load audit), or "
            "'card_play_matrix' (spawns & plays modded cards in combat, resolves overlays, asserts zero exceptions)."
        ),
    )
    async def sts2_test_flow(
        flow: Literal[
            "launch_and_start_run",
            "verify_mod_loaded",
            "quick_combat_check",
            "audit_mod_localization",
            "card_play_matrix",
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
        capture_screenshot: bool = False,
        screenshot_path: str | None = None,
        timeout_s: float = 45.0,
    ) -> str:
        steps: list[dict[str, Any]] = []
        catalog_query = mod_id or (character_id.split(".")[-1] if character_id else None)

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
                steps.append({"step": "stop_game", "ok": stop_res.get("ok"), "result": stop_res})
            launch_res = proc_mgr.launch(renderer=renderer, windowed=windowed, skip_intro=True)
            steps.append({"step": "launch_game", "ok": launch_res.get("ok"), "result": launch_res})
            if not launch_res.get("ok"):
                return to_json(
                    make_error_envelope(
                        launch_res.get("error_code", "LAUNCH_FAILED"),
                        launch_res.get("message", "Failed to launch STS2 in test flow."),
                        details={"flow": flow, "steps": steps},
                    )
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
                return to_json(
                    make_error_envelope(
                        (health.get("error") or {}).get("code", "HEALTH_TIMEOUT"),
                        "Game bridge did not become ready during test flow.",
                        details={
                            "flow": flow,
                            "steps": steps,
                            "godot_errors": godot_errors.get("entries", []) if godot_errors.get("ok") else [],
                        },
                    )
                )
        else:
            steps.append({"step": "reuse_healthy_bridge", "ok": True, "result": health.get("data")})

        # Flow A: audit_mod_localization (v1.1)
        if flow == "audit_mod_localization":
            diag_res = await bridge.mod_diagnose(mod_id=mod_id or "", include_vanilla=include_vanilla)
            steps.append(
                {
                    "step": "mod_diagnose",
                    "ok": bool(diag_res.get("ok")),
                    "result": diag_res.get("data") if diag_res.get("ok") else diag_res.get("error"),
                }
            )
            err_res = await bridge.logs(since_seq=0, limit=200, level="error,exception", contains=mod_id or "")
            mod_errors = (err_res.get("data") or {}).get("entries", []) if err_res.get("ok") else []
            diag_data = diag_res.get("data") or {}
            passed = bool(diag_res.get("ok")) and bool(diag_data.get("healthy", False)) and len(mod_errors) == 0
            return to_json(
                make_ok_envelope(
                    {
                        "flow": flow,
                        "passed": passed,
                        "mod_id": mod_id or None,
                        "diagnose": diag_data if diag_res.get("ok") else None,
                        "diagnose_error": diag_res.get("error") if not diag_res.get("ok") else None,
                        "mod_error_count": len(mod_errors),
                        "mod_errors": mod_errors,
                        "steps": steps,
                    },
                    state_version=diag_res.get("state_version", 0),
                )
            )

        # Capture baseline log cursor so we only report newly raised errors
        baseline_logs = await bridge.logs(since_seq=0, limit=1)
        baseline_seq = int(((baseline_logs.get("data") or {}).get("latest_seq")) or 0)

        # Flow B: card_play_matrix (v1.1)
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
                    cur_state_res = await bridge.state(detail="standard")
                    cur_state = cur_state_res.get("data") if cur_state_res.get("ok") else {}

            matrix_results: list[dict[str, Any]] = []
            for card_id in cards_to_test:
                st_res = await bridge.state(detail="standard")
                st = st_res.get("data") if st_res.get("ok") else {}
                if not (st or {}).get("in_combat"):
                    if encounter_id:
                        await bridge.debug_helper("start_encounter", params={"encounter_id": encounter_id}, wait_for_idle=True, timeout_ms=15000)
                        st_res = await bridge.state(detail="standard")
                        st = st_res.get("data") if st_res.get("ok") else {}
                    if not (st or {}).get("in_combat"):
                        matrix_results.append(
                            {"card_id": card_id, "status": "skipped", "reason": "not_in_combat", "spawned": False, "played": False, "new_errors": []}
                        )
                        continue

                pre_log = await bridge.logs(since_seq=0, limit=1)
                card_seq = int(((pre_log.get("data") or {}).get("latest_seq")) or 0)

                await bridge.debug_helper("heal_full", wait_for_idle=False)
                await bridge.debug_helper("set_energy", params={"energy": 9}, wait_for_idle=False)
                spawn_res = await bridge.debug_helper("spawn_card", params={"card_id": card_id, "pile": "hand"}, wait_for_idle=True)
                if not spawn_res.get("ok"):
                    matrix_results.append(
                        {"card_id": card_id, "status": "fail", "reason": "spawn_failed", "error": spawn_res.get("error"), "spawned": False, "played": False, "new_errors": []}
                    )
                    continue

                st_after_spawn_res = await bridge.state(detail="standard")
                st_after_spawn = st_after_spawn_res.get("data") if st_after_spawn_res.get("ok") else {}
                combat = (st_after_spawn or {}).get("combat") or {}
                hand = combat.get("hand") or []
                enemies = combat.get("enemies") or []

                matched_card = None
                for card_obj in reversed(hand):
                    cid = str(card_obj.get("id", ""))
                    if cid.lower() == card_id.lower() or cid.lower().endswith(card_id.lower()):
                        matched_card = card_obj
                        break

                if matched_card is None:
                    matrix_results.append(
                        {"card_id": card_id, "status": "fail", "reason": "not_found_in_hand", "spawned": True, "played": False, "new_errors": []}
                    )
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
                        if ov_type in {"hand_select", "card_select"}:
                            min_sel = int(ov.get("min_select") or 1)
                            opts = [o for o in (ov.get("options") or []) if o.get("enabled", True)]
                            pick = [int(o["index"]) for o in opts[: max(1, min_sel)]]
                            cc_res = await bridge.act(action="choose_cards", params={"indices": pick, "confirm": True}, wait_for_idle=True, timeout_ms=10000)
                            overlay_resolved = bool(cc_res.get("ok"))
                    else:
                        play_error = play_res.get("error")

                card_errs_res = await bridge.logs(since_seq=card_seq, limit=50, level="error,exception")
                card_errs = (card_errs_res.get("data") or {}).get("entries", []) if card_errs_res.get("ok") else []

                if card_errs or play_error is not None:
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

            final_state_res = await bridge.state(detail="standard")
            all_err_res = await bridge.logs(since_seq=baseline_seq, limit=200, level="error,exception")
            all_new_errors = (all_err_res.get("data") or {}).get("entries", []) if all_err_res.get("ok") else []
            failed_count = sum(1 for r in matrix_results if r["status"] == "fail")
            passed = failed_count == 0 and len(all_new_errors) == 0 and len(matrix_results) > 0

            return to_json(
                make_ok_envelope(
                    {
                        "flow": flow,
                        "passed": passed,
                        "total_tested": len(matrix_results),
                        "played_count": sum(1 for r in matrix_results if r.get("played")),
                        "unplayable_count": sum(1 for r in matrix_results if r["status"] == "unplayable"),
                        "skipped_count": sum(1 for r in matrix_results if r["status"] == "skipped"),
                        "failed_count": failed_count,
                        "new_error_count": len(all_new_errors),
                        "new_errors": all_new_errors,
                        "results": matrix_results,
                        "steps": steps,
                        "state": final_state_res.get("data") if final_state_res.get("ok") else None,
                    },
                    state_version=final_state_res.get("state_version", 0),
                )
            )

        # Standard Flows: verify_mod_loaded / launch_and_start_run / quick_combat_check
        mod_verification: dict[str, Any] = {}
        mods_cat = await bridge.catalog("mods", query=catalog_query or "", limit=100)
        mod_verification["mods"] = mods_cat.get("data") if mods_cat.get("ok") else mods_cat.get("error")
        if character_id:
            chars_cat = await bridge.catalog("characters", query=character_id, limit=50)
            cards_cat = await bridge.catalog("cards", query=catalog_query or character_id, mod_only=True, limit=50)
            mod_verification["characters"] = chars_cat.get("data") if chars_cat.get("ok") else chars_cat.get("error")
            mod_verification["modded_cards_count"] = (
                (cards_cat.get("data") or {}).get("filtered", 0) if cards_cat.get("ok") else None
            )
        steps.append({"step": "verify_catalog", "ok": bool(mods_cat.get("ok")), "result": mod_verification})

        if timescale is not None:
            ts_res = await bridge.debug_helper("set_timescale", params={"scale": timescale})
            steps.append({"step": "set_timescale", "ok": bool(ts_res.get("ok")), "result": ts_res.get("data") or ts_res.get("error")})

        final_state: dict[str, Any] | None = None

        if flow in {"launch_and_start_run", "quick_combat_check"}:
            if not character_id:
                return to_json(
                    make_error_envelope(
                        "INVALID_ARGUMENT",
                        f"flow='{flow}' requires 'character_id' (e.g. 'IRONCLAD' or a custom CHARACTER.* ID).",
                        details={"flow": flow, "steps": steps},
                    )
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
            if not shot_target and cfg.screenshot_dir is not None:
                cfg.screenshot_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:-3]
                shot_target = str(cfg.screenshot_dir / f"flow_{flow}_{stamp}.png")
            shot_res = await bridge.screenshot(path=shot_target)
            shot_data = shot_res.get("data") if shot_res.get("ok") else shot_res.get("error")
            steps.append({"step": "screenshot", "ok": bool(shot_res.get("ok")), "result": shot_data})

        err_logs = await bridge.logs(since_seq=baseline_seq, limit=200, level="error,exception")
        new_errors = (err_logs.get("data") or {}).get("entries", []) if err_logs.get("ok") else []

        all_steps_ok = all(bool(s.get("ok")) for s in steps)
        passed = all_steps_ok and len(new_errors) == 0

        return to_json(
            make_ok_envelope(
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
        )

    # ------------------------------------------------------------------
    # Tool 10: sts2_snapshot (v1.1)
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_snapshot",
        description=(
            "Save, load, list, or delete isolated STS2 run checkpoints in STS2_MCP_SNAPSHOT_DIR "
            "(never overwrites the player's real current_run.save). Operations: 'save', 'load', 'list', 'delete'."
        ),
    )
    async def sts2_snapshot(
        operation: Literal["save", "load", "list", "delete"] = "list",
        name: str | None = None,
        overwrite: bool = True,
        wait_for_idle: bool = True,
        timeout_ms: int = 15000,
        return_state: Literal["none", "summary", "standard", "full"] = "standard",
    ) -> str:
        if operation == "list":
            return to_json(await bridge.snapshot_list())

        if not name or not name.strip():
            return to_json(
                make_error_envelope("INVALID_ARGUMENT", f"operation='{operation}' requires a non-empty snapshot 'name'.")
            )
        clean_name = name.strip()

        if operation == "save":
            return to_json(await bridge.snapshot_save(clean_name, overwrite=overwrite))
        if operation == "load":
            return to_json(
                await bridge.snapshot_load(
                    clean_name,
                    wait_for_idle=wait_for_idle,
                    timeout_ms=timeout_ms,
                    return_state=return_state,
                )
            )
        if operation == "delete":
            return to_json(await bridge.snapshot_delete(clean_name))

        return to_json(make_error_envelope("INVALID_ARGUMENT", f"Unknown snapshot operation: {operation}"))

    # ------------------------------------------------------------------
    # Tool 11: sts2_inspect_code (v1.1, offline)
    # ------------------------------------------------------------------
    @mcp.tool(
        name="sts2_inspect_code",
        description=(
            "Inspect and decompile Slay the Spire 2 (sts2.dll) or any mod DLL completely offline via Sts2Inspector.exe. "
            "Modes: 'find', 'subclasses', 'members', 'decompile' (`Type` or `Type::Method`), 'strings', 'refs'."
        ),
    )
    async def sts2_inspect_code(
        mode: Literal["find", "subclasses", "members", "decompile", "strings", "refs"] = "find",
        query: str = "",
        target: str = "sts2",
        include_all: bool = False,
        max_results: int = 200,
        max_chars: int = 40000,
    ) -> str:
        res = await inspector.inspect(
            mode=mode,
            query=query,
            target=target,
            include_all=include_all,
            max_results=max_results,
            max_chars=max_chars,
        )
        if res.get("ok"):
            return to_json(make_ok_envelope(res))
        return to_json(
            make_error_envelope(
                res.get("error_code", "INSPECT_FAILED"),
                res.get("message") or res.get("stderr") or f"Sts2Inspector exited with code {res.get('exit_code')}",
                details=res,
            )
        )

    # ------------------------------------------------------------------
    # MCP Resources (6)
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
        "sts2://catalog/{kind}",
        name="sts2_catalog_by_kind",
        description="Runtime ModelDb catalog for a given kind (characters, cards, relics, potions, powers, encounters, events, monsters, acts, mods).",
        mime_type="application/json",
    )
    async def resource_catalog(kind: str) -> str:
        return to_json(await bridge.catalog(kind, limit=200))

    @mcp.resource(
        "sts2://docs/protocol",
        name="sts2_protocol_doc",
        description="Canonical STS2 MCP Bridge HTTP Protocol Specification (docs/protocol.md).",
        mime_type="text/markdown",
    )
    def resource_protocol_doc() -> str:
        path = cfg.protocol_doc_path
        if path.is_file():
            return path.read_text(encoding="utf-8")
        return f"# Protocol doc not found\nExpected at `{path}`."

    @mcp.resource(
        "sts2://docs/api-notes",
        name="sts2_api_notes_doc",
        description="Verified Slay the Spire 2 v0.111.1 sts2.dll decompilation reference (docs/sts2-api-notes.md).",
        mime_type="text/markdown",
    )
    def resource_api_notes_doc() -> str:
        path = cfg.api_notes_doc_path
        if path.is_file():
            return path.read_text(encoding="utf-8")
        return f"# STS2 API notes not found\nExpected at `{path}`."

    # ------------------------------------------------------------------
    # MCP Prompts (3)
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
            f"1. Call `sts2_process(operation='status')`. If the game isn't running, call "
            f"`sts2_process(operation='ensure_mod_enabled', mod_id='{mod_id}')` and `sts2_process(operation='launch', windowed=True, skip_intro=True)`.\n"
            f"2. Run `sts2_test_flow(flow='audit_mod_localization', mod_id='{mod_id}')` to verify mod load status and catch missing localization keys or SmartFormat errors.\n"
            f"3. Query `sts2_catalog` for `characters`, `cards`, `relics`, and `powers` with `mod_only=True, query='{mod_id}'`.\n"
            f"4. Start an unsaved test run (`should_save: false`) via `sts2_act(action='start_run', params={{'character_id': '<id>', 'seed': '{seed}', 'should_save': False, 'force': True}})`.\n"
            f"5. Navigate into combat (or use `sts2_debug(helper='start_encounter', ...)`), then run `sts2_test_flow(flow='card_play_matrix', mod_id='{mod_id}', timescale=3.0)` to test playing custom cards without exceptions.\n"
            f"6. Inspect character Spine visuals via `sts2_scene(filter='Spine', max_depth=8)` (verify `animations` list), test switching animations with `sts2_scene(mode='set', property='current_animation', ...)`, and capture full + cropped `sts2_screenshot` images.\n"
            f"7. Check `sts2_logs(source='both', errors_only=True)` and report a clear pass/fail summary with any failing cards, missing keys, or stack traces."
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
            f"1. Pull offline and live logs immediately with `sts2_logs(source='both', errors_only=True, list_files=True)` "
            f"(if the game already crashed, `godot_file` still captures the full stack trace).\n"
            f"2. Extract the exact failing type, method, and exception message from the stack trace.\n"
            f"3. Use `sts2_inspect_code(mode='decompile', target='sts2', query='<Namespace.Type::Method>')` to inspect the exact "
            f"`v0.111.1` vanilla method being called or patched, and `sts2_inspect_code(target='{mod_id or '<ModId>'}', ...)` to inspect the mod assembly.\n"
            f"4. If the game is running, run `sts2_test_flow(flow='audit_mod_localization', mod_id='{mod_id}')` and inspect `sts2_state` / `sts2_scene` to confirm runtime state.\n"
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
            f"1. Call `sts2_state(detail='standard')` before every decision. Inspect `screen`, `is_idle`, `state_version`, `legal_actions`, `run`, `combat` (especially `incoming_damage`, `player.energy`, `player.orbs`, `allies`, `enemies[].intent`), `map`, and `overlay`.\n"
            f"2. Always pass `expected_state_version=<state_version>` and `wait_for_idle=True` on `sts2_act` calls to prevent acting on stale state.\n"
            f"3. Before elites/bosses or risky events, checkpoint safely with `sts2_snapshot(operation='save', name='floor_N')` (isolated from real saves).\n"
            f"4. In combat: prioritize mitigating `incoming_damage` when lethal/high, utilize Defect `orbs` / Necrobinder `allies` (Osty) / Regent `stars` / potions, resolve any `hand_select` overlays via `choose_cards`, and call `end_turn` when done.\n"
            f"5. Outside combat: handle `rewards`, `card_reward` (including `alternatives` like Skip/Singing Bowl), `rest_site` (Heal vs Smith + `choose_cards`), `shop` (buy/card removal + `proceed`), `treasure` (open chest + claim relic + `proceed`), `event`/`dialogue`, and `map_move` cleanly."
        )

    return mcp
