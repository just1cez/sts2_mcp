"""Integration tests for all 11 MCP tools, 6 resources, 3 prompts, CLI args, and stdio smoke test."""

from __future__ import annotations

import base64
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ImageContent, TextContent

from sts2_mcp.bridge_client import BridgeClient
from sts2_mcp.cli import parse_args
from sts2_mcp.config import ServerConfig
from sts2_mcp.process_manager import ProcessManager
from sts2_mcp.server import create_server

# Valid 1x1 transparent PNG
TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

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
}

EXPECTED_STATIC_RESOURCES = {
    "sts2://health",
    "sts2://state",
    "sts2://logs/errors",
    "sts2://docs/protocol",
    "sts2://docs/api-notes",
}

EXPECTED_TEMPLATES = {
    "sts2://catalog/{kind}",
}

EXPECTED_PROMPTS = {
    "test_character_mod",
    "diagnose_mod_crash",
    "play_sts2_run",
}


class MockBridgeState:
    def __init__(self) -> None:
        self.state_version = 1
        self.screen = "main_menu"
        self.in_run = False
        self.in_combat = False
        self.timescale = 1.0
        self.character_id: str | None = None
        self.gold = 99
        self.hp = 72
        self.hand: list[dict[str, Any]] = []
        self.overlay: dict[str, Any] | None = None
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.localization_issues: list[dict[str, Any]] = []
        self.logs: list[dict[str, Any]] = [
            {
                "seq": 1,
                "timestamp_utc": "2026-12-22T23:40:00Z",
                "level": "info",
                "category": "ModManager",
                "message": "Loaded Sts2McpBridge and SampleMod",
                "exception_type": None,
                "stack_trace": None,
            }
        ]
        self.scene_visible = True
        self.inject_error_on_start_run = False

    def add_log(self, level: str, message: str, *, exc_type: str | None = None) -> None:
        seq = self.logs[-1]["seq"] + 1 if self.logs else 1
        self.logs.append(
            {
                "seq": seq,
                "timestamp_utc": "2026-12-22T23:41:00Z",
                "level": level,
                "category": "TestBridge",
                "message": message,
                "exception_type": exc_type,
                "stack_trace": "   at SampleMod.Test()" if exc_type else None,
            }
        )

    def snapshot(self, detail: str = "standard") -> dict[str, Any]:
        return {
            "screen": self.screen,
            "scene_path": "/root/NGame/CurrentRun" if self.in_run else "/root/NGame/MainMenu",
            "is_idle": True,
            "in_run": self.in_run,
            "in_combat": self.in_combat,
            "timescale": self.timescale,
            "detail": detail,
            "run": (
                {
                    "character_id": self.character_id,
                    "floor": 1,
                    "hp": self.hp,
                    "max_hp": 72,
                    "gold": self.gold,
                    "max_potion_slots": 3,
                }
                if self.in_run
                else None
            ),
            "combat": (
                {
                    "round": 1,
                    "side": "player",
                    "incoming_damage": 11,
                    "player": {
                        "energy": 9,
                        "hp": self.hp,
                        "block": 0,
                        "orbs": {"capacity": 3, "items": []},
                    },
                    "allies": [],
                    "hand": list(self.hand),
                    "enemies": [
                        {
                            "index": 0,
                            "id": "MONSTER.JAW_WORM",
                            "name": "Jaw Worm",
                            "hp": 42,
                            "max_hp": 42,
                            "block": 0,
                            "is_alive": True,
                            "is_targetable": True,
                            "intent": {"type": "attack", "label": "Attack 11", "damage": 11, "hits": 1},
                            "powers": [],
                        }
                    ],
                }
                if self.in_combat
                else None
            ),
            "overlay": self.overlay,
            "legal_actions": [{"action": "end_turn", "label": "End Turn", "params": {}}] if self.in_combat else [],
        }


@pytest.fixture
def mock_bridge():
    state = MockBridgeState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}

            if parsed.path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "bridge_version": "0.2.0",
                            "protocol_version": "1.1",
                            "game_version": "v0.111.1",
                            "pid": 12345,
                            "uptime_ms": 5000,
                            "screen": state.screen,
                            "ready": True,
                            "is_idle": True,
                            "in_run": state.in_run,
                            "in_combat": state.in_combat,
                            "loaded_mods": ["Sts2McpBridge", "BaseLib", "SampleMod"],
                            "state_version": state.state_version,
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/logs":
                since_seq = int(qs.get("since_seq", "0"))
                level_filter = {x.strip().lower() for x in qs.get("level", "").split(",") if x.strip()}
                contains = qs.get("contains", "").lower()
                entries = [
                    e
                    for e in state.logs
                    if e["seq"] > since_seq
                    and (not level_filter or e["level"].lower() in level_filter)
                    and (not contains or contains in e["message"].lower())
                ]
                latest = state.logs[-1]["seq"] if state.logs else 0
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "entries": entries,
                            "latest_seq": latest,
                            "oldest_seq": state.logs[0]["seq"] if state.logs else 0,
                            "dropped_count": 0,
                            "total_buffered": len(state.logs),
                            "has_more": False,
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/state":
                detail = qs.get("detail", "standard")
                self._send_json(
                    200,
                    {"ok": True, "data": state.snapshot(detail), "state_version": state.state_version, "error": None},
                )
                return

            if parsed.path == "/catalog":
                kind = qs.get("kind", "cards")
                mod_only = qs.get("mod_only", "false").lower() == "true"
                query = qs.get("query", "").lower()
                catalog_db = {
                    "mods": [
                        {"id": "Sts2McpBridge", "entry": "Sts2McpBridge", "name": "STS2 MCP Bridge", "is_modded": True, "mod_id": "Sts2McpBridge"},
                        {"id": "SampleMod", "entry": "SampleMod", "name": "Sample Character Mod", "is_modded": True, "mod_id": "SampleMod"},
                    ],
                    "characters": [
                        {"id": "CHARACTER.IRONCLAD", "entry": "IRONCLAD", "name": "Ironclad", "is_modded": False, "mod_id": None},
                        {"id": "CHARACTER.SAMPLE_HERO", "entry": "SAMPLE_HERO", "name": "Sample Hero", "is_modded": True, "mod_id": "SampleMod"},
                    ],
                    "cards": [
                        {"id": "CARD.STRIKE_IRONCLAD", "entry": "STRIKE_IRONCLAD", "name": "Strike", "is_modded": False, "mod_id": None},
                        {"id": "CARD.SAMPLE_ICE_BOLT", "entry": "SAMPLE_ICE_BOLT", "name": "Ice Bolt", "is_modded": True, "mod_id": "SampleMod"},
                        {"id": "CARD.SAMPLE_FROST_PICK", "entry": "SAMPLE_FROST_PICK", "name": "Frost Choice", "is_modded": True, "mod_id": "SampleMod"},
                    ],
                }
                all_items = catalog_db.get(kind, [])
                items = [
                    it
                    for it in all_items
                    if (not mod_only or it["is_modded"])
                    and (not query or query in json.dumps(it, ensure_ascii=False).lower())
                ]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"kind": kind, "total": len(all_items), "filtered": len(items), "offset": 0, "limit": 100, "items": items},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/scene":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "root_path": qs.get("path", "/root"),
                            "node_count": 2,
                            "truncated": False,
                            "tree": {
                                "name": "root",
                                "path": "/root",
                                "godot_class": "Window",
                                "visible": state.scene_visible,
                                "props": {"global_rect": {"x": 0.0, "y": 0.0, "width": 1920.0, "height": 1080.0}},
                                "children": [
                                    {
                                        "name": "HeroSpine",
                                        "path": "/root/HeroSpine",
                                        "godot_class": "SpineSprite",
                                        "visible": state.scene_visible,
                                        "animation": {
                                            "kind": "SpineSprite",
                                            "current_animation": "idle_loop",
                                            "queued_animations": [],
                                            "animations": ["idle_loop", "attack", "hit"],
                                            "is_playing": True,
                                        },
                                        "children": [],
                                    }
                                ],
                            },
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/snapshot/list":
                items = [
                    {"name": k, "path": f"/tmp/{k}.json", "bytes": 1024, "gold": v["gold"], "hp": v["hp"]}
                    for k, v in state.snapshots.items()
                ]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"directory": "/tmp", "count": len(items), "snapshots": items},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/mod/diagnose":
                mod_id = qs.get("mod_id", "")
                issues = list(state.localization_issues)
                healthy = len(issues) == 0
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "mod_id": mod_id or None,
                            "healthy": healthy,
                            "mods": [
                                {
                                    "id": mod_id or "SampleMod",
                                    "loaded": True,
                                    "load_errors": [],
                                    "entity_counts": {"characters": 1, "cards": 2},
                                }
                            ],
                            "localization_issues": issues,
                            "issue_count": len(issues),
                            "summary": {
                                "total_mods_checked": 1,
                                "total_entities_checked": 3,
                                "load_error_count": 0,
                                "localization_issue_count": len(issues),
                            },
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            self._send_json(404, {"ok": False, "data": None, "state_version": state.state_version, "error": {"code": "NOT_FOUND", "message": parsed.path}})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if parsed.path == "/snapshot":
                name = qs.get("name", "")
                if name not in state.snapshots:
                    self._send_json(404, {"ok": False, "data": None, "state_version": state.state_version, "error": {"code": "NOT_FOUND", "message": name}})
                    return
                del state.snapshots[name]
                self._send_json(200, {"ok": True, "data": {"name": name, "deleted": True, "path": f"/tmp/{name}.json"}, "state_version": state.state_version, "error": None})
                return
            self._send_json(404, {"ok": False, "data": None, "state_version": state.state_version, "error": {"code": "NOT_FOUND", "message": parsed.path}})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            body = self._read_json()

            if parsed.path == "/act":
                expected = body.get("expected_state_version")
                if expected is not None and expected != state.state_version:
                    self._send_json(
                        409,
                        {
                            "ok": False,
                            "data": None,
                            "state_version": state.state_version,
                            "error": {"code": "STATE_VERSION_MISMATCH", "message": "version mismatch"},
                        },
                    )
                    return

                action = body.get("action")
                params = body.get("params") or {}
                if action == "start_run":
                    state.in_run = True
                    state.in_combat = True
                    state.screen = "combat"
                    state.character_id = params.get("character_id")
                    state.hand = []
                    state.overlay = None
                    state.state_version += 1
                    if state.inject_error_on_start_run:
                        state.add_log("exception", "NullReferenceException in SampleMod.StartRun", exc_type="System.NullReferenceException")
                elif action == "play_card":
                    idx = int(params.get("card_index", 0))
                    card = state.hand[idx] if 0 <= idx < len(state.hand) else None
                    if card and card["id"] == "CARD.SAMPLE_FROST_PICK":
                        state.overlay = {
                            "type": "hand_select",
                            "min_select": 1,
                            "max_select": 1,
                            "selected_indices": [],
                            "options": [{"index": 0, "id": "CARD.DUMMY", "label": "Dummy", "enabled": True}],
                        }
                    state.state_version += 1
                elif action == "choose_cards":
                    state.overlay = None
                    state.state_version += 1
                else:
                    state.state_version += 1

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "results": [{"index": 0, "action": action or "batch", "ok": True, "message": "executed", "elapsed_ms": 12, "error": None}],
                            "settled": True,
                            "is_idle": True,
                            "state": None if body.get("return_state") == "none" else state.snapshot(),
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/debug/console":
                state.state_version += 1
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"command": body["command"], "success": True, "output": f"Executed: {body['command']}", "log_lines": [], "elapsed_ms": 5},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/debug/helper":
                helper = body["helper"]
                params = body.get("params") or {}
                if helper == "set_timescale":
                    state.timescale = float(params["scale"])
                elif helper == "set_gold":
                    state.gold = int(params.get("gold", state.gold))
                elif helper == "spawn_card":
                    cid = params["card_id"]
                    state.hand.append(
                        {
                            "index": len(state.hand),
                            "id": cid,
                            "name": cid.split(".")[-1],
                            "playable": True,
                            "target_type": "any_enemy" if "ICE_BOLT" in cid else "self",
                        }
                    )
                state.state_version += 1
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"helper": helper, "message": f"Helper {helper} OK", "details": params},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/scene/set":
                old = state.scene_visible
                if body.get("property") == "visible":
                    state.scene_visible = bool(body.get("value"))
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"path": body["path"], "property": body["property"], "old_value": old, "new_value": body.get("value")},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/screenshot":
                out_path = Path(body["path"])
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(TINY_PNG_BYTES)
                cropped = bool(body.get("crop_node_path") or body.get("crop_rect"))
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "path": str(out_path),
                            "width": 1,
                            "height": 1,
                            "full_width": 1920,
                            "full_height": 1080,
                            "cropped": cropped,
                            "crop_rect": body.get("crop_rect") or ({"x": 10, "y": 20, "width": 100, "height": 100} if cropped else None),
                            "bytes": len(TINY_PNG_BYTES),
                            "timestamp_utc": "2026-12-22T23:42:00Z",
                            "screen": state.screen,
                            "png_base64": None,
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/snapshot/save":
                name = body["name"]
                state.snapshots[name] = {"gold": state.gold, "hp": state.hp, "screen": state.screen}
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"name": name, "path": f"/tmp/{name}.json", "bytes": 1024, "gold": state.gold, "hp": state.hp},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/snapshot/load":
                name = body["name"]
                if name not in state.snapshots:
                    self._send_json(404, {"ok": False, "data": None, "state_version": state.state_version, "error": {"code": "NOT_FOUND", "message": name}})
                    return
                saved = state.snapshots[name]
                state.gold = saved["gold"]
                state.hp = saved["hp"]
                state.screen = saved["screen"]
                state.state_version += 1
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {"name": name, "path": f"/tmp/{name}.json", "loaded": True, "settled": True, "is_idle": True, "state": state.snapshot()},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            self._send_json(404, {"ok": False, "data": None, "state_version": state.state_version, "error": {"code": "NOT_FOUND", "message": parsed.path}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()


async def test_all_eleven_tools_six_resources_and_three_prompts(mock_bridge, tmp_path: Path) -> None:
    base_url, mock_state = mock_bridge

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "godot.log").write_text("[INFO] boot\nWARNING: minor uid warning\n", encoding="utf-8")
    settings_path = tmp_path / "steam" / "12345" / "settings.save"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({"mod_settings": {"mods_enabled": True, "mod_list": []}, "fullscreen": True}, indent=2),
        encoding="utf-8",
    )

    real_cfg = ServerConfig()
    cfg = ServerConfig(
        bridge_url=base_url,
        appdata_dir=tmp_path,
        game_dir=real_cfg.game_dir,
        workspace_root=real_cfg.workspace_root,
        screenshot_dir=tmp_path / "shots",
    )
    bridge = BridgeClient(base_url)
    proc_mgr = ProcessManager(cfg)
    mcp = create_server(cfg, bridge_client=bridge, process_manager=proc_mgr)

    try:
        # Verify full MCP surface counts
        assert {t.name for t in await mcp.list_tools()} == EXPECTED_TOOLS
        assert {str(r.uri) for r in await mcp.list_resources()} == EXPECTED_STATIC_RESOURCES
        assert {t.uri_template for t in await mcp.list_resource_templates()} == EXPECTED_TEMPLATES
        assert {p.name for p in await mcp.list_prompts()} == EXPECTED_PROMPTS

        # 1. sts2_process
        r_status = await mcp.call_tool("sts2_process", {"operation": "status"})
        assert json.loads(r_status.content[0].text)["data"]["bridge_healthy"] is True

        r_enable = await mcp.call_tool("sts2_process", {"operation": "ensure_mod_enabled", "mod_id": "Sts2McpBridge", "full_console": True})
        assert json.loads(r_enable.content[0].text)["data"]["changed"] is True

        # 2. sts2_logs
        r_logs = await mcp.call_tool("sts2_logs", {"source": "both"})
        p_logs = json.loads(r_logs.content[0].text)
        assert len(p_logs["data"]["bridge"]["entries"]) == 1
        assert p_logs["data"]["godot_file"]["matched_entries"] == 2

        # 3. sts2_state
        r_state = await mcp.call_tool("sts2_state", {"detail": "full"})
        assert json.loads(r_state.content[0].text)["data"]["detail"] == "full"

        # 4. sts2_act
        r_act = await mcp.call_tool("sts2_act", {"action": "start_run", "params": {"character_id": "SampleMod"}, "expected_state_version": 1})
        assert json.loads(r_act.content[0].text)["data"]["state"]["screen"] == "combat"

        # 5. sts2_debug
        assert json.loads((await mcp.call_tool("sts2_debug", {"command": "card SAMPLE_ICE_BOLT"})).content[0].text)["data"]["success"] is True
        assert json.loads((await mcp.call_tool("sts2_debug", {"mode": "helper", "helper": "set_timescale", "params": {"scale": 2.5}})).content[0].text)["ok"] is True
        assert mock_state.timescale == 2.5

        # 6. sts2_catalog
        r_cat = await mcp.call_tool("sts2_catalog", {"kind": "cards", "mod_only": True})
        assert json.loads(r_cat.content[0].text)["data"]["items"][0]["name"] == "Ice Bolt"

        # 7. sts2_scene
        r_scene = await mcp.call_tool("sts2_scene", {"mode": "inspect", "path": "/root", "max_depth": 2})
        scene_data = json.loads(r_scene.content[0].text)["data"]
        assert "attack" in scene_data["tree"]["children"][0]["animation"]["animations"]
        assert scene_data["tree"]["props"]["global_rect"]["width"] == 1920.0

        r_set = await mcp.call_tool("sts2_scene", {"mode": "set", "path": "/root/HeroSpine", "property": "visible", "value": False})
        assert json.loads(r_set.content[0].text)["data"]["new_value"] is False

        # 8. sts2_screenshot (full + cropped + invalid both)
        r_shot = await mcp.call_tool("sts2_screenshot", {"return_image": True})
        assert len(r_shot.content) == 2
        assert isinstance(r_shot.content[0], TextContent)
        assert isinstance(r_shot.content[1], ImageContent)
        assert r_shot.content[1].mime_type == "image/png"

        r_crop = await mcp.call_tool("sts2_screenshot", {"crop_node_path": "/root/HeroSpine", "return_image": False})
        assert json.loads(r_crop.content[0].text)["data"]["cropped"] is True

        r_bad_crop = await mcp.call_tool("sts2_screenshot", {"crop_node_path": "/root/A", "crop_rect": {"x": 0, "y": 0, "width": 10, "height": 10}})
        assert json.loads(r_bad_crop.content[0].text)["error"]["code"] == "INVALID_ARGUMENT"

        # 9. sts2_test_flow: quick_combat_check, audit_mod_localization, card_play_matrix
        r_flow = await mcp.call_tool(
            "sts2_test_flow",
            {
                "flow": "quick_combat_check",
                "character_id": "CHARACTER.SAMPLE_HERO",
                "timescale": 2.0,
                "spawn_cards": ["CARD.SAMPLE_ICE_BOLT"],
                "capture_screenshot": True,
            },
        )
        p_flow = json.loads(r_flow.content[0].text)
        assert p_flow["data"]["passed"] is True
        saved_mod_ids = [m["id"] for m in json.loads(settings_path.read_text(encoding="utf-8"))["mod_settings"]["mod_list"]]
        assert "SAMPLE_HERO" not in saved_mod_ids

        r_audit = await mcp.call_tool("sts2_test_flow", {"flow": "audit_mod_localization", "mod_id": "SampleMod"})
        assert json.loads(r_audit.content[0].text)["data"]["passed"] is True

        mock_state.localization_issues.append({"kind": "cards", "id": "CARD.BAD", "issue_type": "missing_key"})
        r_audit_fail = await mcp.call_tool("sts2_test_flow", {"flow": "audit_mod_localization", "mod_id": "SampleMod"})
        assert json.loads(r_audit_fail.content[0].text)["data"]["passed"] is False
        mock_state.localization_issues.clear()

        r_matrix = await mcp.call_tool("sts2_test_flow", {"flow": "card_play_matrix", "mod_id": "SampleMod", "max_cards": 5})
        p_matrix = json.loads(r_matrix.content[0].text)
        assert p_matrix["ok"] is True
        assert p_matrix["data"]["passed"] is True
        assert p_matrix["data"]["played_count"] == 2
        assert any(r["overlay_resolved"] for r in p_matrix["data"]["results"])

        # 10. sts2_snapshot (save -> mutate -> load -> list -> delete)
        r_snap_save = await mcp.call_tool("sts2_snapshot", {"operation": "save", "name": "cp_test"})
        assert json.loads(r_snap_save.content[0].text)["data"]["gold"] == 99

        await mcp.call_tool("sts2_debug", {"helper": "set_gold", "params": {"gold": 777}})
        assert mock_state.gold == 777

        r_snap_load = await mcp.call_tool("sts2_snapshot", {"operation": "load", "name": "cp_test"})
        assert json.loads(r_snap_load.content[0].text)["data"]["loaded"] is True
        assert mock_state.gold == 99

        r_snap_list = await mcp.call_tool("sts2_snapshot", {"operation": "list"})
        assert json.loads(r_snap_list.content[0].text)["data"]["count"] == 1

        r_snap_del = await mcp.call_tool("sts2_snapshot", {"operation": "delete", "name": "cp_test"})
        assert json.loads(r_snap_del.content[0].text)["data"]["deleted"] is True

        # 11. sts2_inspect_code (real Sts2Inspector.exe on sts2.dll if present)
        if cfg.inspector_exe_path.is_file() and cfg.sts2_dll_path.is_file():
            r_code = await mcp.call_tool("sts2_inspect_code", {"mode": "find", "query": "SteamInitializer", "target": "sts2"})
            p_code = json.loads(r_code.content[0].text)
            assert p_code["ok"] is True
            assert "SteamInitializer" in p_code["data"]["output"]

        # Verify all 6 MCP Resources
        for uri in EXPECTED_STATIC_RESOURCES:
            res_items = await mcp.read_resource(uri)
            assert len(res_items) >= 1
            assert len(res_items[0].content) > 10
        cat_res = await mcp.read_resource("sts2://catalog/cards")
        assert "Ice Bolt" in cat_res[0].content

        # Verify all 3 MCP Prompts
        p1 = await mcp.get_prompt("test_character_mod", {"mod_id": "SampleMod"})
        assert "SampleMod" in p1.messages[0].content.text
        p2 = await mcp.get_prompt("diagnose_mod_crash", {"mod_id": "SampleMod", "symptom": "NRE"})
        assert "sts2_inspect_code" in p2.messages[0].content.text
        p3 = await mcp.get_prompt("play_sts2_run", {"character_id": "DEFECT"})
        assert "sts2_snapshot" in p3.messages[0].content.text

        # Exception detection in sts2_test_flow
        mock_state.inject_error_on_start_run = True
        r_flow_fail = await mcp.call_tool("sts2_test_flow", {"flow": "launch_and_start_run", "character_id": "SampleMod"})
        p_flow_fail = json.loads(r_flow_fail.content[0].text)
        assert p_flow_fail["data"]["passed"] is False
        assert p_flow_fail["data"]["new_error_count"] == 1
    finally:
        await bridge.aclose()


def test_cli_parse_args_supports_streamable_http() -> None:
    args = parse_args(["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "8123", "--log-level", "DEBUG"])
    assert args.transport == "streamable-http"
    assert args.host == "127.0.0.1"
    assert args.port == 8123
    assert args.log_level == "DEBUG"

    defaults = parse_args([])
    assert defaults.transport == "stdio"


async def test_real_stdio_mcp_smoke_test(mock_bridge) -> None:
    """Spawn the real sts2-mcp.exe over stdio and verify tools, resources, prompts, and calls."""
    base_url, _state = mock_bridge

    exe_candidate = Path(sys.executable).with_name("sts2-mcp.exe")
    command = str(exe_candidate) if exe_candidate.is_file() else sys.executable
    args = (
        ["--bridge-url", base_url, "--log-level", "ERROR"]
        if exe_candidate.is_file()
        else ["-m", "sts2_mcp", "--bridge-url", base_url, "--log-level", "ERROR"]
    )

    server_params = StdioServerParameters(command=command, args=args)

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_result = await session.initialize()
            assert init_result.server_info.name == "sts2-mcp"

            tools_result = await session.list_tools()
            assert {t.name for t in tools_result.tools} == EXPECTED_TOOLS

            resources_result = await session.list_resources()
            assert {str(r.uri) for r in resources_result.resources} == EXPECTED_STATIC_RESOURCES

            templates_result = await session.list_resource_templates()
            assert {t.uri_template for t in templates_result.resource_templates} == EXPECTED_TEMPLATES

            prompts_result = await session.list_prompts()
            assert {p.name for p in prompts_result.prompts} == EXPECTED_PROMPTS

            proto_res = await session.read_resource("sts2://docs/protocol")
            assert "Protocol Version:" in proto_res.contents[0].text

            prompt_res = await session.get_prompt("test_character_mod", {"mod_id": "SampleMod"})
            assert "SampleMod" in prompt_res.messages[0].content.text

            state_res = await session.call_tool("sts2_state", {"detail": "summary"})
            assert not state_res.is_error
            assert json.loads(state_res.content[0].text)["data"]["screen"] == "main_menu"

            snap_res = await session.call_tool("sts2_snapshot", {"operation": "list"})
            assert json.loads(snap_res.content[0].text)["ok"] is True


async def test_sts2_logs_offline_fallback_when_bridge_unreachable(tmp_path: Path) -> None:
    """sts2_logs(source='both') still returns parsed godot.log even when bridge is offline."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "godot.log").write_text(
        "[INFO] Starting STS2\nSystem.NullReferenceException: Early boot crash\n   at Mod.Init()\n",
        encoding="utf-8",
    )
    cfg = ServerConfig(bridge_url="http://127.0.0.1:19999", appdata_dir=tmp_path, game_dir=tmp_path / "game")
    bridge = BridgeClient("http://127.0.0.1:19999", timeout_s=1.0)
    mcp = create_server(cfg, bridge_client=bridge, process_manager=ProcessManager(cfg))
    try:
        res = await mcp.call_tool("sts2_logs", {"source": "both", "errors_only": True})
        payload = json.loads(res.content[0].text)
        assert payload["ok"] is True
        assert payload["data"]["bridge"] is None
        assert payload["data"]["bridge_error"]["code"] == "BRIDGE_UNREACHABLE"
        assert payload["data"]["godot_file"]["matched_entries"] == 1
        assert payload["data"]["godot_file"]["entries"][0]["level"] == "exception"
    finally:
        await bridge.aclose()
