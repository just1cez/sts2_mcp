"""Integration tests for all 13 MCP tools, 8 resources, 4 prompts, annotations, structuredContent, and stdio smoke test."""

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

from sts2_mcp import __protocol_version__, __version__
from sts2_mcp.bridge_client import BridgeClient
from sts2_mcp.code_inspector import CodeInspector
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
    "sts2_events",
    "sts2_assets",
}

READ_ONLY_TOOLS = {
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

EXPECTED_TEMPLATES = {
    "sts2://catalog/{kind}",
}

EXPECTED_PROMPTS = {
    "test_character_mod",
    "diagnose_mod_crash",
    "play_sts2_run",
    "migrate_mod_after_game_update",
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
        self.events: list[dict[str, Any]] = [
            {
                "seq": 1,
                "timestamp_utc": "2026-12-22T23:40:01Z",
                "combat_id": 1,
                "round": 1,
                "side": "player",
                "kind": "combat_started",
                "actor_id": "CHARACTER.IRONCLAD",
                "actor_name": "Ironclad",
                "summary": "Combat started",
                "details": {},
            }
        ]
        self.scene_visible = True
        self.inject_error_on_start_run = False
        self.perf_baseline_set = False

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
                    "character_name": "Sample Hero",
                    "floor": 1,
                    "hp": self.hp,
                    "max_hp": 72,
                    "gold": self.gold,
                    "max_potion_slots": 3,
                    "is_multiplayer": False,
                    "local_player_index": 0,
                    "players": [
                        {
                            "index": 0,
                            "character_id": self.character_id,
                            "character_name": "Sample Hero",
                            "hp": self.hp,
                            "max_hp": 72,
                            "block": 0,
                            "gold": self.gold,
                            "is_local": True,
                            "is_alive": True,
                            "ended_turn": False,
                        }
                    ],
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
                        "max_energy": 3,
                        "hp": self.hp,
                        "max_hp": 72,
                        "block": 0,
                        "orbs": {"capacity": 3, "items": []},
                        "powers": [],
                    },
                    "allies": [],
                    "hand": list(self.hand),
                    "piles": {"draw_count": 5, "discard_count": 0, "exhaust_count": 0},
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
                            "bridge_version": __version__,
                            "protocol_version": __protocol_version__,
                            "game_version": "v0.111.1",
                            "pid": 12345,
                            "uptime_ms": 5000,
                            "screen": state.screen,
                            "ready": True,
                            "is_idle": True,
                            "is_paused": False,
                            "in_run": state.in_run,
                            "in_combat": state.in_combat,
                            "loaded_mods": ["Sts2McpBridge", "SampleLib", "SampleMod"],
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

            if parsed.path == "/events":
                since_seq = int(qs.get("since_seq", "0"))
                entries = [e for e in state.events if e["seq"] > since_seq]
                latest = state.events[-1]["seq"] if state.events else 0
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "entries": entries,
                            "latest_seq": latest,
                            "oldest_seq": state.events[0]["seq"] if state.events else 0,
                            "dropped_count": 0,
                            "total_buffered": len(state.events),
                            "has_more": False,
                            "run_history": [] if qs.get("include_run_history") == "true" else None,
                        },
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/perf":
                if qs.get("reset_baseline") == "true":
                    state.perf_baseline_set = True
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "timestamp_utc": "2026-12-23T04:30:00Z",
                            "fps": 60.0,
                            "process_ms": 2.1,
                            "physics_ms": 0.1,
                            "memory_static_bytes": 100_000_000,
                            "memory_static_max_bytes": 120_000_000,
                            "object_count": 1000,
                            "node_count": 200,
                            "orphan_node_count": 0,
                            "draw_calls": 40,
                            "video_mem_bytes": 50_000_000,
                            "gc_heap_bytes": 30_000_000,
                            "gc_gen0": 5,
                            "gc_gen1": 2,
                            "gc_gen2": 1,
                            "working_set_bytes": 300_000_000,
                            "is_paused": False,
                            "baseline_set": state.perf_baseline_set,
                            "delta": {"orphan_node_delta": 0, "node_delta": 0, "gc_heap_delta_bytes": 0} if state.perf_baseline_set and qs.get("diff_baseline") != "false" else None,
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
                        {"id": "CHARACTER.SAMPLE_HERO", "entry": "SAMPLE_HERO", "name": "示例英雄", "is_modded": True, "mod_id": "SampleMod"},
                    ],
                    "cards": [
                        {"id": "CARD.STRIKE_IRONCLAD", "entry": "STRIKE_IRONCLAD", "name": "Strike", "is_modded": False, "mod_id": None},
                        {"id": "CARD.SAMPLE_ICE_BOLT", "entry": "SAMPLE_ICE_BOLT", "name": "寒冰箭", "is_modded": True, "mod_id": "SampleMod"},
                        {"id": "CARD.SAMPLE_FROST_PICK", "entry": "SAMPLE_FROST_PICK", "name": "冰霜抉择", "is_modded": True, "mod_id": "SampleMod"},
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
                                "ref": "n0",
                                "name": "root",
                                "path": "/root",
                                "godot_class": "Window",
                                "visible": state.scene_visible,
                                "props": {"global_rect": {"x": 0.0, "y": 0.0, "width": 1920.0, "height": 1080.0}, "is_clickable": False, "enabled": True},
                                "children": [
                                    {
                                        "ref": "n1",
                                        "name": "SampleSpine",
                                        "path": "/root/SampleSpine",
                                        "godot_class": "SpineSprite",
                                        "visible": state.scene_visible,
                                        "props": {"is_clickable": True, "enabled": True},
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
                            "harmony_patches": [
                                {
                                    "target_type": "MegaCrit.Sts2.Core.Models.CardModel",
                                    "target_method": "CanPlay",
                                    "owners": ["SampleMod"],
                                    "prefix_count": 1,
                                    "postfix_count": 0,
                                    "transpiler_count": 0,
                                    "finalizer_count": 0,
                                    "has_multi_mod_conflict": False,
                                }
                            ],
                            "harmony_conflict_count": 0,
                            "issue_count": len(issues),
                            "summary": {
                                "total_mods_checked": 1,
                                "total_entities_checked": 3,
                                "load_error_count": 0,
                                "localization_issue_count": len(issues),
                                "harmony_patch_count": 1,
                                "harmony_conflict_count": 0,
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
                            "instance_id": f"c_{len(state.hand)}",
                            "id": cid,
                            "name": cid.split(".")[-1],
                            "type": "attack" if "ICE_BOLT" in cid else "skill",
                            "cost": 1,
                            "playable": True,
                            "target_type": "any_enemy" if "ICE_BOLT" in cid else "self",
                            "description": "Test card.",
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
                        "data": {"path": body.get("path"), "ref": body.get("ref"), "property": body["property"], "old_value": old, "new_value": body.get("value")},
                        "state_version": state.state_version,
                        "error": None,
                    },
                )
                return

            if parsed.path == "/scene/action":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "path": body.get("path") or "/root/SampleSpine",
                            "ref": body.get("ref"),
                            "action": body["action"],
                            "method": body.get("method"),
                            "result": "ok",
                            "message": f"Executed {body['action']}",
                        },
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
                annotations = (
                    [{"ref": "n1", "path": "/root/SampleSpine", "name": "SampleSpine", "godot_class": "SpineSprite", "rect": {"x": 0, "y": 0, "width": 1, "height": 1}, "color": "#ff4444"}]
                    if body.get("annotate_clickable") or body.get("highlight_paths")
                    else []
                )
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
                            "annotations": annotations,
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


async def test_all_thirteen_tools_eight_resources_four_prompts_and_annotations(
    mock_bridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    inspector = CodeInspector(cfg)
    mcp = create_server(cfg, bridge_client=bridge, process_manager=proc_mgr, code_inspector=inspector)

    try:
        # Verify full v0.3.0 MCP surface + ToolAnnotations
        tools = await mcp.list_tools()
        assert {t.name for t in tools} == EXPECTED_TOOLS
        for t in tools:
            assert t.annotations is not None, f"Tool {t.name} missing ToolAnnotations"
            assert t.annotations.open_world_hint is False
            if t.name in READ_ONLY_TOOLS:
                assert t.annotations.read_only_hint is True
                assert t.annotations.destructive_hint is False
            else:
                assert t.annotations.read_only_hint is False

        assert {str(r.uri) for r in await mcp.list_resources()} == EXPECTED_STATIC_RESOURCES
        assert {t.uri_template for t in await mcp.list_resource_templates()} == EXPECTED_TEMPLATES
        assert {p.name for p in await mcp.list_prompts()} == EXPECTED_PROMPTS

        # 1. sts2_process (verifies structured_content + TextContent parity)
        r_status = await mcp.call_tool("sts2_process", {"operation": "status"})
        assert r_status.structured_content is not None
        assert r_status.structured_content["data"]["bridge_healthy"] is True
        assert json.loads(r_status.content[0].text)["data"]["bridge_healthy"] is True

        r_enable = await mcp.call_tool("sts2_process", {"operation": "ensure_mod_enabled", "mod_id": "Sts2McpBridge", "full_console": True})
        assert r_enable.structured_content["data"]["changed"] is True

        # 2. sts2_logs
        r_logs = await mcp.call_tool("sts2_logs", {"source": "both"})
        assert len(r_logs.structured_content["data"]["bridge"]["entries"]) == 1
        assert r_logs.structured_content["data"]["godot_file"]["matched_entries"] == 2

        # 3. sts2_state (json, compact, diff)
        r_state = await mcp.call_tool("sts2_state", {"detail": "full"})
        assert r_state.structured_content["data"]["detail"] == "full"

        r_compact = await mcp.call_tool("sts2_state", {"format": "compact"})
        assert r_compact.structured_content["data"]["format"] == "compact"
        assert "# STS2 v1 | screen=main_menu" in r_compact.structured_content["data"]["compact"]

        # 4. sts2_act (standard + return_format="compact" + return_diff=True)
        r_act = await mcp.call_tool(
            "sts2_act",
            {"action": "start_run", "params": {"character_id": "SampleHero"}, "expected_state_version": 1, "return_format": "compact", "return_diff": True},
        )
        assert r_act.structured_content["ok"] is True
        assert "screen=combat" in r_act.structured_content["data"]["compact_state"]
        assert r_act.structured_content["data"]["state_diff"]["screen_changed"] is True

        # Second sts2_state with diff=True in same screen produces lightweight diff
        mock_state.gold = 120
        mock_state.state_version += 1
        r_diff = await mcp.call_tool("sts2_state", {"diff": True})
        assert r_diff.structured_content["data"]["format"] == "diff"
        assert r_diff.structured_content["data"]["state_diff"]["gold_delta"] == 21

        # Calling sts2_debug invalidates the session cache so subsequent diff=True triggers full_refresh
        await mcp.call_tool("sts2_debug", {"helper": "set_gold", "params": {"gold": 150}})
        r_after_debug = await mcp.call_tool("sts2_state", {"diff": True})
        assert r_after_debug.structured_content["data"]["state_diff"]["full_refresh"] is True
        assert r_after_debug.structured_content["data"]["state_diff"]["reason"] == "no_baseline"

        # 5. sts2_debug (console + helper incl. pause_tree)
        assert (await mcp.call_tool("sts2_debug", {"command": "card SAMPLE_ICE_BOLT"})).structured_content["data"]["success"] is True
        assert (await mcp.call_tool("sts2_debug", {"mode": "helper", "helper": "set_timescale", "params": {"scale": 2.5}})).structured_content["ok"] is True
        assert mock_state.timescale == 2.5
        assert (await mcp.call_tool("sts2_debug", {"mode": "helper", "helper": "pause_tree", "params": {"paused": True}})).structured_content["ok"] is True

        # 6. sts2_catalog
        r_cat = await mcp.call_tool("sts2_catalog", {"kind": "cards", "mod_only": True})
        assert r_cat.structured_content["data"]["items"][0]["name"] == "寒冰箭"

        # 7. sts2_scene (inspect with clickable_only/ref, set by ref, click by ref, invoke, perf)
        r_scene = await mcp.call_tool("sts2_scene", {"mode": "inspect", "clickable_only": True})
        assert r_scene.structured_content["data"]["tree"]["children"][0]["ref"] == "n1"

        r_set = await mcp.call_tool("sts2_scene", {"mode": "set", "ref": "n1", "property": "visible", "value": False})
        assert r_set.structured_content["data"]["ref"] == "n1"

        r_click = await mcp.call_tool("sts2_scene", {"mode": "click", "ref": "n1"})
        assert r_click.structured_content["data"]["action"] == "click"

        r_invoke = await mcp.call_tool("sts2_scene", {"mode": "invoke", "ref": "n1", "method": "GetChildCount"})
        assert r_invoke.structured_content["data"]["action"] == "invoke"

        r_perf = await mcp.call_tool("sts2_scene", {"mode": "perf", "reset_baseline": True})
        assert r_perf.structured_content["data"]["fps"] == 60.0

        # 8. sts2_screenshot (inline image + annotate_clickable)
        r_shot = await mcp.call_tool("sts2_screenshot", {"annotate_clickable": True, "return_image": True})
        assert len(r_shot.content) == 2
        assert isinstance(r_shot.content[0], TextContent)
        assert isinstance(r_shot.content[1], ImageContent)
        assert len(json.loads(r_shot.content[0].text)["data"]["annotations"]) == 1

        # 9. sts2_test_flow: audit_mod_localization (incl. Harmony patches), card_play_matrix, rebuild_and_retest (build fail fast-abort)
        r_audit = await mcp.call_tool("sts2_test_flow", {"flow": "audit_mod_localization", "mod_id": "SampleMod"})
        assert r_audit.structured_content["data"]["passed"] is True
        assert r_audit.structured_content["data"]["harmony_conflict_count"] == 0
        assert len(r_audit.structured_content["data"]["harmony_patches"]) == 1

        r_matrix = await mcp.call_tool("sts2_test_flow", {"flow": "card_play_matrix", "mod_id": "SampleMod", "max_cards": 5})
        assert r_matrix.structured_content["data"]["passed"] is True
        assert r_matrix.structured_content["data"]["played_count"] == 2
        assert any(r["overlay_resolved"] for r in r_matrix.structured_content["data"]["results"])

        # rebuild_and_retest aborts cleanly on build error without stopping game
        async def _fail_build(*args, **kwargs):
            return {"ok": False, "exit_code": 1, "error_code": "BUILD_FAILED", "structured_diagnostics": [{"file": "A.cs", "line": 10, "severity": "error", "code": "CS1002", "message": "; expected"}]}

        monkeypatch.setattr(proc_mgr, "build_and_deploy", _fail_build)
        r_rebuild = await mcp.call_tool("sts2_test_flow", {"flow": "rebuild_and_retest", "mod_id": "SampleMod", "project_path": "fake.csproj"})
        assert r_rebuild.structured_content["ok"] is False
        assert r_rebuild.structured_content["error"]["code"] == "BUILD_FAILED"

        # 10. sts2_snapshot
        assert (await mcp.call_tool("sts2_snapshot", {"operation": "save", "name": "cp_test"})).structured_content["ok"] is True
        assert (await mcp.call_tool("sts2_snapshot", {"operation": "list"})).structured_content["data"]["count"] == 1
        assert (await mcp.call_tool("sts2_snapshot", {"operation": "load", "name": "cp_test"})).structured_content["data"]["loaded"] is True
        assert (await mcp.call_tool("sts2_snapshot", {"operation": "delete", "name": "cp_test"})).structured_content["data"]["deleted"] is True

        # 11. sts2_inspect_code (real Sts2Inspector.exe on sts2.dll if present)
        if cfg.inspector_exe_path.is_file() and cfg.sts2_dll_path.is_file():
            r_code = await mcp.call_tool("sts2_inspect_code", {"mode": "find", "query": "SteamInitializer", "target": "sts2"})
            assert r_code.structured_content["ok"] is True
            assert "SteamInitializer" in r_code.structured_content["data"]["output"]

        # 12. sts2_events
        r_ev = await mcp.call_tool("sts2_events", {"since_seq": 0, "include_run_history": True})
        assert r_ev.structured_content["ok"] is True
        assert r_ev.structured_content["data"]["entries"][0]["kind"] == "combat_started"

        # 13. sts2_assets (mocked inspector)
        async def _fake_assets(**kwargs):
            return {"ok": True, "mode": kwargs["mode"], "target": kwargs["target"], "output": "res://localization/eng/cards.json"}

        monkeypatch.setattr(inspector, "inspect_assets", _fake_assets)
        r_assets = await mcp.call_tool("sts2_assets", {"mode": "list", "query": "localization", "target": "sts2"})
        assert r_assets.structured_content["ok"] is True
        assert "cards.json" in r_assets.structured_content["data"]["output"]

        # Verify all 8 MCP Resources (7 static + 1 template)
        for uri in EXPECTED_STATIC_RESOURCES:
            res_items = await mcp.read_resource(uri)
            assert len(res_items) >= 1 and len(res_items[0].content) > 10
        cat_res = await mcp.read_resource("sts2://catalog/cards")
        assert "寒冰箭" in cat_res[0].content

        # Verify all 4 MCP Prompts
        for pname, pargs in (
            ("test_character_mod", {"mod_id": "SampleMod"}),
            ("diagnose_mod_crash", {"mod_id": "SampleMod", "symptom": "NRE"}),
            ("play_sts2_run", {"character_id": "DEFECT"}),
            ("migrate_mod_after_game_update", {"mod_id": "SampleMod", "game_version": "v0.111.1"}),
        ):
            pr = await mcp.get_prompt(pname, pargs)
            assert len(pr.messages) >= 1 and len(pr.messages[0].content.text) > 20
    finally:
        await bridge.aclose()


async def test_real_stdio_mcp_smoke_test(mock_bridge) -> None:
    """Spawn the real sts2-mcp.exe over stdio and verify 13 tools, annotations, structuredContent, 8 resources, and 4 prompts."""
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
            assert init_result.server_info.version == __version__

            tools_result = await session.list_tools()
            assert {t.name for t in tools_result.tools} == EXPECTED_TOOLS
            by_name = {t.name: t for t in tools_result.tools}
            assert by_name["sts2_state"].annotations.read_only_hint is True
            assert by_name["sts2_events"].annotations.read_only_hint is True
            assert by_name["sts2_assets"].annotations.read_only_hint is True

            resources_result = await session.list_resources()
            assert {str(r.uri) for r in resources_result.resources} == EXPECTED_STATIC_RESOURCES

            templates_result = await session.list_resource_templates()
            assert {t.uri_template for t in templates_result.resource_templates} == EXPECTED_TEMPLATES

            prompts_result = await session.list_prompts()
            assert {p.name for p in prompts_result.prompts} == EXPECTED_PROMPTS

            proto_res = await session.read_resource("sts2://docs/protocol")
            assert "Protocol Version:" in proto_res.contents[0].text

            ev_res = await session.read_resource("sts2://events")
            assert "combat_started" in ev_res.contents[0].text

            perf_res = await session.read_resource("sts2://perf")
            assert "orphan_node_count" in perf_res.contents[0].text

            prompt_res = await session.get_prompt("migrate_mod_after_game_update", {"mod_id": "SampleMod"})
            assert "api_check" in prompt_res.messages[0].content.text

            state_res = await session.call_tool("sts2_state", {"format": "compact"})
            assert not state_res.is_error
            assert state_res.structured_content is not None
            assert "# STS2 v1 | screen=main_menu" in state_res.structured_content["data"]["compact"]

            ev_call = await session.call_tool("sts2_events", {"since_seq": 0})
            assert ev_call.structured_content["data"]["latest_seq"] == 1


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
        payload = res.structured_content
        assert payload["ok"] is True
        assert payload["data"]["bridge"] is None
        assert payload["data"]["bridge_error"]["code"] == "BRIDGE_UNREACHABLE"
        assert payload["data"]["godot_file"]["matched_entries"] == 1
        assert payload["data"]["godot_file"]["entries"][0]["level"] == "exception"
    finally:
        await bridge.aclose()


async def test_audit_regression_guards_matrix_verify_scene_process_and_cache(
    mock_bridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_url, mock_state = mock_bridge
    cfg = ServerConfig(
        bridge_url=base_url,
        appdata_dir=tmp_path,
        game_dir=tmp_path / "game",
        screenshot_dir=tmp_path / "shots",
    )
    bridge = BridgeClient(base_url)
    proc_mgr = ProcessManager(cfg)
    inspector = CodeInspector(cfg)
    mcp = create_server(cfg, bridge_client=bridge, process_manager=proc_mgr, code_inspector=inspector)

    try:
        # 1. sts2_test_flow has destructive_hint=True
        tools = {t.name: t for t in await mcp.list_tools()}
        assert tools["sts2_test_flow"].annotations.destructive_hint is True

        # 2. card_play_matrix MUST NOT pass when not in combat (all skipped -> played_count=0 -> passed=False)
        mock_state.in_combat = False
        mock_state.screen = "main_menu"
        r_not_combat = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "card_play_matrix", "spawn_cards": ["CARD.SAMPLE_ICE_BOLT"]},
        )
        assert r_not_combat.structured_content["ok"] is True
        assert r_not_combat.structured_content["data"]["played_count"] == 0
        assert r_not_combat.structured_content["data"]["skipped_count"] == 1
        assert r_not_combat.structured_content["data"]["passed"] is False

        # 3. verify_mod_loaded fails when mod_id or character_id has filtered == 0
        r_missing_mod = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "verify_mod_loaded", "mod_id": "NonExistentModXYZ"},
        )
        assert r_missing_mod.structured_content["ok"] is True
        assert r_missing_mod.structured_content["data"]["passed"] is False

        r_missing_char = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "verify_mod_loaded", "character_id": "CHARACTER.DOES_NOT_EXIST"},
        )
        assert r_missing_char.structured_content["ok"] is True
        assert r_missing_char.structured_content["data"]["passed"] is False

        r_present_mod = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "verify_mod_loaded", "mod_id": "SampleMod", "character_id": "CHARACTER.SAMPLE_HERO"},
        )
        assert r_present_mod.structured_content["data"]["passed"] is True

        # 4. sts2_scene requires path or ref for set and UI actions
        r_set_missing = await mcp.call_tool("sts2_scene", {"mode": "set", "property": "visible", "value": False})
        assert r_set_missing.structured_content["ok"] is False
        assert r_set_missing.structured_content["error"]["code"] == "INVALID_ARGUMENT"

        r_click_missing = await mcp.call_tool("sts2_scene", {"mode": "click"})
        assert r_click_missing.structured_content["ok"] is False
        assert r_click_missing.structured_content["error"]["code"] == "INVALID_ARGUMENT"

        # 5. sts2_process status honors explicit alternate bridge_port
        r_alt_status = await mcp.call_tool("sts2_process", {"operation": "status", "bridge_port": 19995})
        assert r_alt_status.structured_content["ok"] is True
        assert r_alt_status.structured_content["data"]["process"]["bridge_url"] == "http://127.0.0.1:19995"
        assert r_alt_status.structured_content["data"]["bridge_healthy"] is False

        # 6. state_cache invalidated on sts2_act(return_state="none") and updated on sts2_snapshot(operation="load")
        await mcp.call_tool("sts2_act", {"action": "start_run", "params": {"character_id": "CHARACTER.SAMPLE_HERO"}})
        await mcp.call_tool("sts2_state", {})  # populate cache
        await mcp.call_tool("sts2_act", {"action": "wait_idle", "return_state": "none"})
        r_after_none = await mcp.call_tool("sts2_state", {"diff": True})
        assert r_after_none.structured_content["data"]["state_diff"]["full_refresh"] is True
        assert r_after_none.structured_content["data"]["state_diff"]["reason"] == "no_baseline"

        await mcp.call_tool("sts2_snapshot", {"operation": "save", "name": "cp_cache"})
        await mcp.call_tool("sts2_debug", {"helper": "set_gold", "params": {"gold": 500}})
        await mcp.call_tool("sts2_snapshot", {"operation": "load", "name": "cp_cache"})
        # Snapshot load invalidates session cache; next diff triggers clean full_refresh (not stale delta 99-500)
        r_after_load = await mcp.call_tool("sts2_state", {"diff": True})
        assert r_after_load.structured_content["data"]["state_diff"]["full_refresh"] is True
        assert r_after_load.structured_content["data"]["state_diff"]["reason"] == "no_baseline"

        # 7. restart=True aborts cleanly when stop() fails
        async def _fail_stop(*args, **kwargs):
            return {"ok": False, "stopped_pids": [], "remaining_pids": [9999]}

        monkeypatch.setattr(proc_mgr, "stop", _fail_stop)
        r_stop_fail = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "verify_mod_loaded", "mod_id": "SampleMod", "restart": True},
        )
        assert r_stop_fail.structured_content["ok"] is False
        assert r_stop_fail.structured_content["error"]["code"] == "STOP_FAILED"

        # 8. rebuild_and_retest passes freshly deployed DLL path to api_check and aborts if stop fails
        deployed_dll = tmp_path / "custom_deploy" / "SampleMod.dll"
        deployed_dll.parent.mkdir(parents=True)
        deployed_dll.write_bytes(b"DLL")
        fake_inspector_exe = tmp_path / "Sts2Inspector.exe"
        fake_inspector_exe.write_bytes(b"MZ")
        cfg.inspector_exe_override = fake_inspector_exe

        async def _ok_build(*args, **kwargs):
            return {"ok": True, "exit_code": 0, "deployed_files": [str(deployed_dll)]}

        seen_api_targets: list[str] = []

        async def _fake_inspect(*, mode: str, target: str = "sts2", **kwargs):
            if mode == "api_check":
                seen_api_targets.append(target)
                return {"ok": True, "compatible": True, "report": {"compatible": True}}
            return {"ok": True}

        monkeypatch.setattr(proc_mgr, "build_and_deploy", _ok_build)
        monkeypatch.setattr(inspector, "inspect", _fake_inspect)
        r_rebuild_stop = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "rebuild_and_retest", "mod_id": "SampleMod", "project_path": "SampleMod.csproj"},
        )
        assert seen_api_targets == [str(deployed_dll)]
        assert r_rebuild_stop.structured_content["ok"] is False
        assert r_rebuild_stop.structured_content["error"]["code"] == "STOP_FAILED"
    finally:
        await bridge.aclose()


def test_card_id_boundary_matching() -> None:
    from sts2_mcp.server import _card_id_matches

    assert _card_id_matches("CARD.STRIKE_IRONCLAD", "CARD.STRIKE_IRONCLAD") is True
    assert _card_id_matches("CARD.STRIKE_IRONCLAD", "STRIKE_IRONCLAD") is True
    assert _card_id_matches("CARD.SAMPLEMOD-ICE_BOLT", "ICE_BOLT") is True
    assert _card_id_matches("CARD.SUPER_STRIKE", "STRIKE") is False
    assert _card_id_matches("CARD.IRONCLAD_STRIKE", "STRIKE") is False


async def test_v040_diff_audit_scenarios_coop_and_surface_count(
    mock_bridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_url, mock_state = mock_bridge
    assert __version__ == "0.4.1"
    assert __protocol_version__ == "1.3"

    cfg = ServerConfig(
        bridge_url=base_url,
        appdata_dir=tmp_path,
        game_dir=tmp_path / "game",
        screenshot_dir=tmp_path / "shots",
    )
    bridge = BridgeClient(base_url)
    proc_mgr = ProcessManager(cfg)
    inspector = CodeInspector(cfg)
    mcp = create_server(cfg, bridge_client=bridge, process_manager=proc_mgr, code_inspector=inspector)

    try:
        # Surface remains strictly 13 tools / 8 resources / 4 prompts
        assert {t.name for t in await mcp.list_tools()} == EXPECTED_TOOLS
        assert {str(r.uri) for r in await mcp.list_resources()} == EXPECTED_STATIC_RESOURCES
        assert {t.uri_template for t in await mcp.list_resource_templates()} == EXPECTED_TEMPLATES
        assert {p.name for p in await mcp.list_prompts()} == EXPECTED_PROMPTS

        # 1. sts2_inspect_code(mode="diff")
        seen_diff_args: dict[str, Any] = {}

        async def _fake_diff(old_dll, new_dll="sts2", **kwargs):
            seen_diff_args.update({"old_dll": old_dll, "new_dll": new_dll, **kwargs})
            return {"ok": True, "mode": "diff", "report": {"summary": {"breaking_for_mod": 0}}}

        monkeypatch.setattr(inspector, "diff", _fake_diff)
        r_diff = await mcp.call_tool(
            "sts2_inspect_code",
            {
                "mode": "diff",
                "target": "sts2",
                "compare_to": "old_sts2.dll",
                "namespace": "MegaCrit.Sts2.Core.Models",
                "query": "Card",
                "mod_target": "SampleMod",
                "include_private": True,
            },
        )
        assert r_diff.structured_content["ok"] is True
        assert seen_diff_args["old_dll"] == "old_sts2.dll"
        assert seen_diff_args["mod_target"] == "SampleMod"
        assert seen_diff_args["include_private"] is True

        # 2. sts2_assets(mode="audit")
        seen_audit_args: dict[str, Any] = {}

        async def _fake_pck_audit(target="sts2", **kwargs):
            seen_audit_args.update({"target": target, **kwargs})
            return {"ok": True, "mode": "audit", "healthy": True, "report": {"healthy": True, "total_entries": 10}}

        monkeypatch.setattr(inspector, "pck_audit", _fake_pck_audit)
        r_audit = await mcp.call_tool(
            "sts2_assets",
            {"mode": "audit", "target": "SampleMod", "dll_target": "SampleMod", "base_pck": "sts2", "lang": "eng"},
        )
        assert r_audit.structured_content["ok"] is True
        assert r_audit.structured_content["data"]["healthy"] is True
        assert seen_audit_args["dll_target"] == "SampleMod"
        assert seen_audit_args["base_pck"] == "sts2"

        # 3. sts2_test_flow(flow="run_scenarios") with inline scenario_spec
        inline_spec = {
            "suite_name": "inline_smoke",
            "character": "IRONCLAD",
            "seed": "SCEN01",
            "cases": [
                {
                    "name": "spawn_and_play_mock_card",
                    "setup": {
                        "spawn_cards": [{"id": "CARD.SAMPLE_ICE_BOLT", "pile": "hand"}],
                    },
                    "steps": [
                        {"action": "play_card", "card_id": "CARD.SAMPLE_ICE_BOLT", "target_index": 0},
                        {"action": "wait_for", "is_idle": True},
                    ],
                    "assert": {
                        "screen": "combat",
                        "combat": {"round": 1, "over": False},
                        "zero_errors": True,
                        "max_orphan_delta": 0,
                    },
                }
            ],
        }
        r_scen = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "run_scenarios", "scenario_spec": inline_spec},
        )
        assert r_scen.structured_content["ok"] is True
        assert r_scen.structured_content["data"]["passed"] is True
        assert r_scen.structured_content["data"]["passed_cases"] == 1
        assert "# Scenario Suite: inline_smoke" in r_scen.structured_content["data"]["markdown"]

        # Missing scenario_path & scenario_spec returns INVALID_ARGUMENT
        r_scen_bad = await mcp.call_tool("sts2_test_flow", {"flow": "run_scenarios"})
        assert r_scen_bad.structured_content["ok"] is False
        assert r_scen_bad.structured_content["error"]["code"] == "INVALID_ARGUMENT"

        # 4. Co-op sts2_act actions & wait_for predicates + Co-op sts2_debug helpers
        r_undo = await mcp.call_tool("sts2_act", {"action": "undo_end_turn"})
        assert r_undo.structured_content["ok"] is True

        r_vote = await mcp.call_tool("sts2_act", {"action": "vote_next_act"})
        assert r_vote.structured_content["ok"] is True

        r_wf = await mcp.call_tool(
            "sts2_act",
            {"action": "wait_for", "params": {"lobby_player_count_gte": 2, "all_players_ready_end_turn": True}},
        )
        assert r_wf.structured_content["ok"] is True

        r_coop = await mcp.call_tool("sts2_debug", {"mode": "helper", "helper": "coop_status"})
        assert r_coop.structured_content["ok"] is True

        # 5. rebuild_and_retest automatically runs pck_audit when a .pck exists alongside deployed mod DLL
        deployed_dir = tmp_path / "custom_mod_deploy"
        deployed_dir.mkdir(parents=True)
        deployed_dll = deployed_dir / "SampleMod.dll"
        deployed_pck = deployed_dir / "SampleMod.pck"
        deployed_dll.write_bytes(b"DLL")
        deployed_pck.write_bytes(b"GDPC")
        fake_inspector = tmp_path / "Sts2Inspector.exe"
        fake_inspector.write_bytes(b"MZ")
        cfg.inspector_exe_override = fake_inspector

        async def _ok_build(*args, **kwargs):
            return {"ok": True, "exit_code": 0, "deployed_files": [str(deployed_dll), str(deployed_pck)]}

        async def _ok_inspect(*, mode: str, **kwargs):
            return {"ok": True, "compatible": True, "report": {"compatible": True}}

        pck_audit_called: list[str] = []

        async def _track_pck_audit(target="sts2", **kwargs):
            pck_audit_called.append(str(target))
            return {"ok": True, "mode": "audit", "healthy": True, "report": {"healthy": True, "total_entries": 5}}

        async def _ok_stop(*args, **kwargs):
            return {"ok": True, "stopped_pids": []}

        def _ok_launch(*args, **kwargs):
            return {"ok": True, "pid": None}

        monkeypatch.setattr(proc_mgr, "build_and_deploy", _ok_build)
        monkeypatch.setattr(inspector, "inspect", _ok_inspect)
        monkeypatch.setattr(inspector, "pck_audit", _track_pck_audit)
        monkeypatch.setattr(proc_mgr, "stop", _ok_stop)
        monkeypatch.setattr(proc_mgr, "launch", _ok_launch)

        r_retest = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "rebuild_and_retest", "mod_id": "SampleMod", "project_path": "SampleMod.csproj"},
        )
        assert r_retest.structured_content["ok"] is True
        assert pck_audit_called == [str(deployed_pck)]
        assert r_retest.structured_content["data"]["pck_audit"]["healthy"] is True
    finally:
        await bridge.aclose()


async def test_phase2_rebuild_ordering_api_drift_abort_session_cache_matrix_crash_and_wheel_docs(
    mock_bridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_url, mock_state = mock_bridge
    cfg = ServerConfig(
        bridge_url=base_url,
        appdata_dir=tmp_path,
        game_dir=tmp_path / "game",
        workspace_root=tmp_path / "wheel_only_no_docs",
        screenshot_dir=tmp_path / "shots",
    )
    bridge = BridgeClient(base_url)
    proc_mgr = ProcessManager(cfg)
    inspector = CodeInspector(cfg)
    mcp = create_server(cfg, bridge_client=bridge, process_manager=proc_mgr, code_inspector=inspector)

    try:
        # 1. Wheel doc fallback works cleanly when workspace_root has no docs/ directory
        proto_items = await mcp.read_resource("sts2://docs/protocol")
        assert "Protocol Version:" in proto_items[0].content
        assert "https://github.com/just1cez/sts2_mcp/blob/main/docs/protocol.md" in proto_items[0].content
        api_items = await mcp.read_resource("sts2://docs/api-notes")
        assert "https://github.com/just1cez/sts2_mcp/blob/main/docs/sts2-api-notes.md" in api_items[0].content

        # 2. rebuild_and_retest exact ordering: build(deploy=False) -> api_check -> stop -> deploy -> launch
        bin_dir = tmp_path / "ModProj" / "bin" / "Release" / "net9.0"
        bin_dir.mkdir(parents=True)
        built_dll = bin_dir / "SampleMod.dll"
        built_dll.write_bytes(b"NEW_DLL")
        built_pck = bin_dir / "SampleMod.pck"
        built_pck.write_bytes(b"GDPC")
        fake_inspector = tmp_path / "Sts2Inspector.exe"
        fake_inspector.write_bytes(b"MZ")
        cfg.inspector_exe_override = fake_inspector

        order: list[str] = []

        async def _build_no_deploy(*args, **kwargs):
            order.append(f"build:deploy={kwargs.get('deploy')}")
            return {"ok": True, "exit_code": 0, "project": str(tmp_path / "ModProj" / "SampleMod.csproj"), "built_files": [str(built_dll), str(built_pck)], "deployed_files": []}

        async def _api_ok(*, mode: str, target: str = "sts2", **kwargs):
            order.append(f"api_check:{target}")
            return {"ok": True, "compatible": True, "report": {"compatible": True}}

        async def _pck_ok(target: str = "sts2", **kwargs):
            order.append(f"pck_audit:{target}")
            return {"ok": True, "healthy": True, "report": {"healthy": True}}

        async def _stop_ok(*args, **kwargs):
            order.append("stop")
            return {"ok": True, "stopped_pids": [12345]}

        def _deploy_ok(*args, **kwargs):
            order.append("deploy")
            return {"ok": True, "deployed_files": [str(tmp_path / "game" / "mods" / "SampleMod" / "SampleMod.dll")]}

        def _launch_ok(*args, **kwargs):
            order.append("launch")
            return {"ok": True, "pid": None}

        monkeypatch.setattr(proc_mgr, "build_and_deploy", _build_no_deploy)
        monkeypatch.setattr(inspector, "inspect", _api_ok)
        monkeypatch.setattr(inspector, "pck_audit", _pck_ok)
        monkeypatch.setattr(proc_mgr, "stop", _stop_ok)
        monkeypatch.setattr(proc_mgr, "deploy_built_files", _deploy_ok)
        monkeypatch.setattr(proc_mgr, "launch", _launch_ok)

        r_ok = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "rebuild_and_retest", "mod_id": "SampleMod", "project_path": str(tmp_path / "ModProj" / "SampleMod.csproj")},
        )
        assert r_ok.structured_content["ok"] is True
        assert order == [
            "build:deploy=False",
            f"api_check:{built_dll}",
            f"pck_audit:{built_pck}",
            "stop",
            "deploy",
            "launch",
        ]

        # 3. rebuild_and_retest api_drift_detected aborts BEFORE stop/deploy/launch
        order.clear()

        async def _api_drift(*, mode: str, target: str = "sts2", **kwargs):
            order.append("api_check:drift")
            return {"ok": True, "compatible": False, "report": {"compatible": False, "missing_types": ["OldType"]}}

        monkeypatch.setattr(inspector, "inspect", _api_drift)
        r_drift = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "rebuild_and_retest", "mod_id": "SampleMod", "project_path": str(tmp_path / "ModProj" / "SampleMod.csproj")},
        )
        assert r_drift.structured_content["ok"] is True
        assert r_drift.structured_content["data"]["passed"] is False
        assert r_drift.structured_content["data"]["reason"] == "api_drift_detected"
        assert order == ["build:deploy=False", "api_check:drift"]

        # 4. sts2_process forwards allow_multiple and bridge_port to launch/stop
        seen_launch_kwargs: dict[str, Any] = {}
        seen_stop_kwargs: dict[str, Any] = {}

        def _capture_launch(**kwargs):
            seen_launch_kwargs.update(kwargs)
            return {"ok": True, "pid": None, "bridge_port": kwargs.get("bridge_port")}

        async def _capture_stop(**kwargs):
            seen_stop_kwargs.update(kwargs)
            return {"ok": True, "stopped_pids": []}

        monkeypatch.setattr(proc_mgr, "launch", _capture_launch)
        monkeypatch.setattr(proc_mgr, "stop", _capture_stop)

        r_multi = await mcp.call_tool(
            "sts2_process",
            {"operation": "launch", "bridge_port": 15527, "allow_multiple": True, "wait_ready": False},
        )
        assert r_multi.structured_content["ok"] is True
        assert seen_launch_kwargs["allow_multiple"] is True
        assert seen_launch_kwargs["bridge_port"] == 15527

        r_stop_p = await mcp.call_tool("sts2_process", {"operation": "stop", "bridge_port": 15527})
        assert r_stop_p.structured_content["ok"] is True
        assert seen_stop_kwargs["bridge_port"] == 15527

        # 5. Per-session state_cache isolation: 2 distinct sessions do not corrupt each other's diff=True
        mock_state.in_run = True
        mock_state.in_combat = True
        mock_state.screen = "combat"
        mock_state.gold = 100
        mock_state.state_version = 10

        class _FakeCtx:
            def __init__(self, session_obj: Any) -> None:
                self.session = session_obj

        ctx_a = _FakeCtx(object())
        ctx_b = _FakeCtx(object())

        sts2_state_fn = mcp._tool_manager._tools["sts2_state"].fn
        sts2_act_fn = mcp._tool_manager._tools["sts2_act"].fn
        sts2_scene_fn = mcp._tool_manager._tools["sts2_scene"].fn

        # Session A observes gold=100; Session B observes gold=125; then gold becomes 140
        await sts2_state_fn(ctx=ctx_a)
        mock_state.gold = 125
        mock_state.state_version = 11
        await sts2_state_fn(ctx=ctx_b)
        mock_state.gold = 140
        mock_state.state_version = 12

        diff_a = await sts2_state_fn(diff=True, ctx=ctx_a)
        diff_b = await sts2_state_fn(diff=True, ctx=ctx_b)
        assert diff_a["data"]["state_diff"]["gold_delta"] == 40
        assert diff_b["data"]["state_diff"]["gold_delta"] == 15

        # Read-only sts2_scene(inspect/perf) does NOT invalidate Session A cache
        await sts2_scene_fn(mode="inspect", ctx=ctx_a)
        await sts2_scene_fn(mode="perf", ctx=ctx_a)
        mock_state.gold = 145
        diff_a2 = await sts2_state_fn(diff=True, ctx=ctx_a)
        assert diff_a2["data"]["state_diff"]["full_refresh"] is False
        assert diff_a2["data"]["state_diff"]["gold_delta"] == 5

        # Mutating sts2_scene(click) invalidates Session A ONLY (Session B stays intact!)
        await sts2_scene_fn(mode="click", ref="n1", ctx=ctx_a)
        diff_a3 = await sts2_state_fn(diff=True, ctx=ctx_a)
        assert diff_a3["data"]["state_diff"]["full_refresh"] is True
        assert diff_a3["data"]["state_diff"]["reason"] == "no_baseline"
        diff_b2 = await sts2_state_fn(diff=True, ctx=ctx_b)
        assert diff_b2["data"]["state_diff"]["full_refresh"] is False
        assert diff_b2["data"]["state_diff"]["gold_delta"] == 5

        # Failed sts2_act (STATE_VERSION_MISMATCH) invalidates Session B cache
        r_fail_act = await sts2_act_fn(action="end_turn", expected_state_version=99999, ctx=ctx_b)
        assert r_fail_act["ok"] is False
        diff_b3 = await sts2_state_fn(diff=True, ctx=ctx_b)
        assert diff_b3["data"]["state_diff"]["full_refresh"] is True
        assert diff_b3["data"]["state_diff"]["reason"] == "no_baseline"

        # 6. card_play_matrix fails card & overall matrix (passed=False) if bridge.state() or bridge.logs() fails mid-matrix
        orig_logs = bridge.logs
        logs_call_count = {"n": 0}

        async def _flaky_logs(*args, **kwargs):
            logs_call_count["n"] += 1
            # Fail after baseline_logs (1) and pre_log (2) -> simulate crash during card play!
            if logs_call_count["n"] >= 3:
                return {"ok": False, "data": None, "state_version": 0, "error": {"code": "BRIDGE_UNREACHABLE", "message": "game crashed"}}
            return await orig_logs(*args, **kwargs)

        monkeypatch.setattr(bridge, "logs", _flaky_logs)
        r_matrix_crash = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "card_play_matrix", "spawn_cards": ["CARD.SAMPLE_ICE_BOLT"]},
        )
        assert r_matrix_crash.structured_content["ok"] is True
        assert r_matrix_crash.structured_content["data"]["passed"] is False
        assert r_matrix_crash.structured_content["data"]["failed_count"] >= 1
        assert r_matrix_crash.structured_content["data"]["bridge_error"]["code"] == "BRIDGE_UNREACHABLE"

        # Also verify mid-matrix bridge.state() crash fails the card and overall matrix
        monkeypatch.setattr(bridge, "logs", orig_logs)
        orig_state = bridge.state
        state_calls = {"n": 0}

        async def _flaky_state(*args, **kwargs):
            state_calls["n"] += 1
            # Call 1 is pre-loop in_combat check; call 2 is inside matrix loop -> simulate crash!
            if state_calls["n"] >= 2:
                return {"ok": False, "data": None, "state_version": 0, "error": {"code": "BRIDGE_UNREACHABLE", "message": "state crashed"}}
            return await orig_state(*args, **kwargs)

        monkeypatch.setattr(bridge, "state", _flaky_state)
        r_state_crash = await mcp.call_tool(
            "sts2_test_flow",
            {"flow": "card_play_matrix", "spawn_cards": ["CARD.SAMPLE_ICE_BOLT"]},
        )
        assert r_state_crash.structured_content["ok"] is True
        assert r_state_crash.structured_content["data"]["passed"] is False
        assert r_state_crash.structured_content["data"]["results"][0]["status"] == "fail"
        assert r_state_crash.structured_content["data"]["results"][0]["reason"] == "bridge_state_failed"
    finally:
        await bridge.aclose()
