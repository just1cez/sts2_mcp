"""End-to-end integration tests for v0.4.0 scripts, Co-op dual-bridge flow, benchmark harness,
declarative scenario runner, real Sts2Inspector diff/pck-audit, and sanitization gate.

Uses real localhost HTTP mock Bridge servers speaking Protocol v1.3 so all scripts are
exercised end-to-end over real `httpx` sockets both locally and on game-less CI runners.
"""

from __future__ import annotations

import asyncio
import http.server
import importlib.util
import json
import socket
import socketserver
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from sts2_mcp import __protocol_version__, __version__
from sts2_mcp.code_inspector import CodeInspector
from sts2_mcp.config import ServerConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
EXAMPLES_SCENARIOS_DIR = REPO_ROOT / "examples" / "scenarios"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_script_module(script_name: str, module_name: str) -> Any:
    path = SCRIPTS_DIR / script_name
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _SingleplayerMockBridge:
    """Stateful Protocol v1.3 HTTP mock bridge supporting scenarios & multi-floor benchmark runs."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state_version = 1
        self.in_run = False
        self.in_combat = False
        self.screen = "main_menu"
        self.character_id = "CHARACTER.IRONCLAD"
        self.character_name = "Ironclad"
        self.seed = "BENCH01"
        self.floor = 1
        self.round = 1
        self.hp = 80
        self.max_hp = 80
        self.block = 0
        self.energy = 3
        self.gold = 99
        self.timescale = 1.0
        self.powers: list[dict[str, Any]] = []
        self.orbs: list[dict[str, Any]] = []
        self.hand: list[dict[str, Any]] = []
        self.enemies: list[dict[str, Any]] = []
        self.overlay: dict[str, Any] | None = None
        self.events: list[dict[str, Any]] = []
        self.event_seq = 0
        self.orphan_nodes = 12

    def _emit_event(self, kind: str, actor_id: str, actor_name: str, summary: str, details: dict[str, Any]) -> None:
        self.event_seq += 1
        self.events.append(
            {
                "seq": self.event_seq,
                "timestamp_utc": "2026-12-26T00:00:00Z",
                "combat_id": 1,
                "round": self.round,
                "side": "player",
                "kind": kind,
                "actor_id": actor_id,
                "actor_name": actor_name,
                "summary": summary,
                "details": details,
            }
        )

    def _start_combat(self, encounter_id: str = "ENCOUNTER.BOWLBUGS_WEAK") -> None:
        self.in_combat = True
        self.screen = "combat"
        self.overlay = None
        self.round = 1
        self.block = 0
        self.energy = 3
        self.powers = []
        self.orbs = []
        self.enemies = [
            {
                "index": 0,
                "id": "MONSTER.BOWLBUG_SILK",
                "name": "Bowlbug",
                "hp": 40,
                "max_hp": 40,
                "block": 0,
                "is_alive": True,
                "is_targetable": True,
                "intent": {"type": "attack", "label": "Attack 7", "damage": 7, "hits": 1},
                "powers": [],
            }
        ]
        if "DEFECT" in self.character_id:
            self.hand = [
                {
                    "index": 0,
                    "instance_id": "c_0",
                    "id": "CARD.STRIKE_DEFECT",
                    "name": "Strike",
                    "type": "attack",
                    "rarity": "basic",
                    "cost": 1,
                    "target_type": "any_enemy",
                    "playable": True,
                    "description": "Deal 6 damage.",
                }
            ]
        else:
            self.hand = [
                {
                    "index": 0,
                    "instance_id": "c_0",
                    "id": "CARD.STRIKE_IRONCLAD",
                    "name": "Strike",
                    "type": "attack",
                    "rarity": "basic",
                    "cost": 1,
                    "target_type": "any_enemy",
                    "playable": True,
                    "description": "Deal 6 damage.",
                }
            ]
        self._emit_event("combat_started", self.character_id, self.character_name, f"Started {encounter_id}", {"encounter_id": encounter_id})

    def _reindex_hand(self) -> None:
        for i, c in enumerate(self.hand):
            c["index"] = i
            cost = int(c.get("cost") or 0)
            c["playable"] = self.energy >= cost

    def _legal_actions(self) -> list[dict[str, Any]]:
        if self.screen == "combat" and self.in_combat:
            acts: list[dict[str, Any]] = []
            for c in self.hand:
                if not c.get("playable", True):
                    continue
                if c.get("target_type") == "any_enemy":
                    for e in self.enemies:
                        if e.get("is_alive", True):
                            acts.append(
                                {
                                    "action": "play_card",
                                    "label": f"Play {c['name']} -> {e['name']}",
                                    "params": {"card_index": c["index"], "target_index": e["index"]},
                                }
                            )
                else:
                    acts.append(
                        {
                            "action": "play_card",
                            "label": f"Play {c['name']}",
                            "params": {"card_index": c["index"]},
                        }
                    )
            acts.append({"action": "end_turn", "label": "End Turn", "params": {}})
            return acts
        if self.screen == "map":
            return [
                {
                    "action": "map_move",
                    "label": f"Monster (2, {self.floor})",
                    "params": {"col": 2, "row": self.floor, "index": 0},
                }
            ]
        if self.overlay and self.overlay.get("options"):
            return [
                {
                    "action": "choose_option",
                    "label": o["label"],
                    "params": {"index": o["index"]},
                }
                for o in self.overlay["options"]
            ]
        if self.overlay and self.overlay.get("can_proceed"):
            return [{"action": "proceed", "label": "Proceed", "params": {}}]
        return []

    def state_data(self) -> dict[str, Any]:
        self._reindex_hand()
        run_obj = None
        if self.in_run:
            run_obj = {
                "character_id": self.character_id,
                "character_name": self.character_name,
                "seed": self.seed,
                "ascension": 0,
                "act_index": 0,
                "act_name": "Overgrowth",
                "floor": self.floor,
                "act_floor": self.floor,
                "hp": self.hp,
                "max_hp": self.max_hp,
                "gold": self.gold,
                "room_type": "monster" if self.in_combat else "event",
                "deck_count": 10,
                "max_potion_slots": 3,
                "is_multiplayer": False,
                "local_player_index": 0,
                "players": [
                    {
                        "index": 0,
                        "net_id": 1,
                        "character_id": self.character_id,
                        "character_name": self.character_name,
                        "hp": self.hp,
                        "max_hp": self.max_hp,
                        "block": self.block,
                        "gold": self.gold,
                        "is_local": True,
                        "is_alive": self.hp > 0,
                        "ended_turn": False,
                    }
                ],
                "relics": [],
                "potions": [],
            }
        combat_obj = None
        if self.in_combat:
            orbs_obj = {"capacity": 3, "items": list(self.orbs)} if "DEFECT" in self.character_id else None
            combat_obj = {
                "round": self.round,
                "side": "player",
                "is_play_phase": True,
                "incoming_damage": sum(
                    int((e.get("intent") or {}).get("damage") or 0) for e in self.enemies if e.get("is_alive", True)
                ),
                "player": {
                    "hp": self.hp,
                    "max_hp": self.max_hp,
                    "block": self.block,
                    "energy": self.energy,
                    "max_energy": 3,
                    "stars": 0,
                    "orbs": orbs_obj,
                    "powers": list(self.powers),
                },
                "allies": [],
                "hand": list(self.hand),
                "piles": {"draw_count": 5, "discard_count": 0, "exhaust_count": 0},
                "enemies": list(self.enemies),
            }
        map_obj = None
        if self.screen == "map":
            map_obj = {
                "current_coord": {"col": 2, "row": max(0, self.floor - 1)},
                "is_open": True,
                "available_nodes": [{"index": 0, "col": 2, "row": self.floor, "type": "monster", "label": f"Monster (2, {self.floor})"}],
            }
        return {
            "screen": self.screen,
            "scene_path": f"/root/NGame/{self.screen}",
            "is_idle": True,
            "in_run": self.in_run,
            "in_combat": self.in_combat,
            "timescale": self.timescale,
            "run": run_obj,
            "combat": combat_obj,
            "map": map_obj,
            "overlay": self.overlay,
            "legal_actions": self._legal_actions(),
        }

    def handle_request(self, method: str, path: str, query: dict[str, list[str]], body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if method == "GET" and path == "/health":
                return {
                    "ok": True,
                    "state_version": self.state_version,
                    "error": None,
                    "data": {
                        "bridge_version": __version__,
                        "protocol_version": __protocol_version__,
                        "game_version": "v0.111.1",
                        "pid": 99999,
                        "uptime_ms": 1234,
                        "screen": self.screen,
                        "ready": True,
                        "is_idle": True,
                        "is_paused": False,
                        "in_run": self.in_run,
                        "in_combat": self.in_combat,
                        "loaded_mods": ["Sts2McpBridge"],
                        "state_version": self.state_version,
                    },
                }
            if method == "GET" and path == "/state":
                return {"ok": True, "state_version": self.state_version, "error": None, "data": self.state_data()}
            if method == "GET" and path == "/logs":
                return {
                    "ok": True,
                    "state_version": self.state_version,
                    "error": None,
                    "data": {"entries": [], "latest_seq": 0, "oldest_seq": 0, "dropped_count": 0, "total_buffered": 0, "has_more": False},
                }
            if method == "GET" and path == "/events":
                since = int((query.get("since_seq") or ["0"])[0])
                items = [e for e in self.events if e["seq"] > since]
                return {
                    "ok": True,
                    "state_version": self.state_version,
                    "error": None,
                    "data": {
                        "entries": items,
                        "latest_seq": self.event_seq,
                        "oldest_seq": 1 if self.events else 0,
                        "dropped_count": 0,
                        "total_buffered": len(self.events),
                        "has_more": False,
                    },
                }
            if method == "GET" and path == "/perf":
                return {
                    "ok": True,
                    "state_version": self.state_version,
                    "error": None,
                    "data": {
                        "fps": 60.0,
                        "node_count": 500,
                        "orphan_node_count": self.orphan_nodes,
                        "gc_heap_bytes": 1024 * 1024,
                        "is_paused": False,
                        "delta": {"orphan_node_delta": 0, "node_delta": 0, "gc_heap_delta_bytes": 0},
                    },
                }
            if method == "POST" and path == "/debug/helper":
                helper = str(body.get("helper") or "")
                p = body.get("params") or {}
                self.state_version += 1
                if helper == "set_timescale":
                    self.timescale = float(p.get("scale", 1.0))
                elif helper == "start_encounter":
                    self._start_combat(str(p.get("encounter_id") or "ENCOUNTER.BOWLBUGS_WEAK"))
                elif helper == "set_energy":
                    self.energy = int(p.get("energy", 3))
                elif helper == "set_block":
                    self.block = int(p.get("block", 0))
                elif helper == "set_hp":
                    self.hp = int(p.get("hp", self.hp))
                elif helper == "spawn_card":
                    cid = str(p.get("card_id") or "CARD.STRIKE_IRONCLAD")
                    cost_map = {"CARD.BASH": 2, "CARD.DEFEND_IRONCLAD": 1, "CARD.STRIKE_IRONCLAD": 1, "CARD.ZAP": 1, "CARD.DUALCAST": 1}
                    tgt_map = {"CARD.BASH": "any_enemy", "CARD.STRIKE_IRONCLAD": "any_enemy"}
                    self.hand.append(
                        {
                            "index": len(self.hand),
                            "instance_id": f"c_{len(self.hand)}_{self.state_version}",
                            "id": cid,
                            "name": cid.split(".")[-1].replace("_", " ").title(),
                            "type": "attack" if cid in tgt_map else "skill",
                            "rarity": "basic",
                            "cost": cost_map.get(cid, 1),
                            "target_type": tgt_map.get(cid, "self"),
                            "playable": True,
                            "description": f"Mock {cid}",
                        }
                    )
                elif helper == "apply_power":
                    pid = str(p.get("power_id") or "")
                    amt = int(p.get("amount", 1))
                    self.powers.append({"id": pid, "name": pid.split(".")[-1], "amount": amt})
                return {
                    "ok": True,
                    "state_version": self.state_version,
                    "error": None,
                    "data": {"helper": helper, "message": f"Executed {helper}", "details": {}},
                }
            if method == "POST" and path == "/act":
                action = str(body.get("action") or "")
                p = body.get("params") or {}
                self.state_version += 1
                if action == "start_run":
                    ch = str(p.get("character_id") or "IRONCLAD").upper()
                    self.character_id = ch if ch.startswith("CHARACTER.") else f"CHARACTER.{ch}"
                    self.character_name = self.character_id.split(".")[-1].title()
                    self.seed = str(p.get("seed") or "MOCK01")
                    self.in_run = True
                    self.in_combat = False
                    self.floor = 1
                    self.hp = 80
                    self.max_hp = 80
                    self.gold = 99
                    self.screen = "map"
                    self.overlay = None
                elif action == "abandon_run":
                    self.in_run = False
                    self.in_combat = False
                    self.screen = "main_menu"
                    self.overlay = None
                elif action == "map_move":
                    self.floor += 1
                    self._start_combat("ENCOUNTER.BOWLBUGS_WEAK")
                elif action == "play_card":
                    self._reindex_hand()
                    cidx = int(p.get("card_index", 0))
                    card = self.hand.pop(cidx)
                    cid = card["id"]
                    cost = int(card.get("cost") or 0)
                    self.energy = max(0, self.energy - cost)
                    self._emit_event("card_play_started", self.character_id, self.character_name, f"Played {cid}", {"card_id": cid})
                    self._emit_event("energy_spent", self.character_id, self.character_name, f"Spent {cost}", {"amount": cost})
                    strength = sum(int(pw["amount"]) for pw in self.powers if "STRENGTH" in str(pw.get("id", "")).upper())
                    if cid == "CARD.BASH":
                        t_idx = int(p.get("target_index", 0))
                        e = self.enemies[t_idx]
                        dmg = 8 + strength
                        e["hp"] = max(0, e["hp"] - dmg)
                        e["powers"].append({"id": "POWER.VULNERABLE_POWER", "name": "Vulnerable", "amount": 2})
                        self._emit_event("damage_received", e["id"], e["name"], f"Took {dmg}", {"damage": dmg, "unblocked": dmg, "blocked": 0, "was_killed": e["hp"] == 0})
                        self._emit_event("power_received", e["id"], e["name"], "Received 2 Vulnerable", {"power_id": "POWER.VULNERABLE_POWER", "amount": 2})
                    elif cid == "CARD.DEFEND_IRONCLAD":
                        self.block += 5
                        self._emit_event("block_gained", self.character_id, self.character_name, "Gained 5 Block", {"amount": 5})
                    elif cid in ("CARD.STRIKE_IRONCLAD", "CARD.STRIKE_DEFECT"):
                        t_idx = int(p.get("target_index", 0))
                        e = self.enemies[t_idx]
                        dmg = 40 if self.floor >= 2 and strength == 0 else (6 + strength)
                        e["hp"] = max(0, e["hp"] - dmg)
                        killed = e["hp"] == 0
                        if killed:
                            e["is_alive"] = False
                        self._emit_event("damage_received", e["id"], e["name"], f"Took {dmg}", {"damage": dmg, "unblocked": dmg, "blocked": 0, "was_killed": killed})
                        if all(not en.get("is_alive", True) for en in self.enemies):
                            self.in_combat = False
                            self.screen = "map"
                            self.gold += 15
                            self._emit_event("combat_won", self.character_id, self.character_name, "Combat won", {})
                    elif cid == "CARD.ZAP":
                        self.orbs.append({"index": len(self.orbs), "id": "ORB.LIGHTNING_ORB", "name": "Lightning", "passive_value": 3, "evoke_value": 8})
                        self._emit_event("orb_channeled", self.character_id, self.character_name, "Channeled Lightning", {"orb_id": "ORB.LIGHTNING_ORB", "orb_name": "Lightning"})
                    elif cid == "CARD.DUALCAST":
                        if self.orbs:
                            self.orbs.pop(0)
                            e = self.enemies[0]
                            dmg = 16
                            e["hp"] = max(0, e["hp"] - dmg)
                            self._emit_event("damage_received", e["id"], e["name"], f"Took {dmg}", {"damage": dmg, "unblocked": dmg, "blocked": 0, "was_killed": False})
                    self._emit_event("card_play_finished", self.character_id, self.character_name, f"Finished {cid}", {"card_id": cid})
                elif action == "end_turn":
                    self.round += 1
                    self.energy = 3
                    self.block = 0
                    self._start_combat("ENCOUNTER.BOWLBUGS_WEAK")
                    self.round = 2
                return {
                    "ok": True,
                    "state_version": self.state_version,
                    "error": None,
                    "data": {
                        "results": [{"index": 0, "action": action, "ok": True, "message": f"{action} ok", "elapsed_ms": 5, "error": None}],
                        "settled": True,
                        "is_idle": True,
                        "state": self.state_data() if body.get("return_state", "standard") != "none" else None,
                    },
                }
            return {"ok": False, "state_version": self.state_version, "error": {"code": "NOT_FOUND", "message": f"Unknown route {method} {path}"}, "data": None}


class _CoopClusterState:
    """Shared in-memory ENet state backing TWO simultaneous HTTP mock bridges (Host + Client)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.version = 1
        self.lobby_active = False
        self.in_run = False
        self.in_combat = False
        self.screen = "main_menu"
        self.round = 1
        self.seed = "COOPTEST01"
        self.enet_port = 33771
        self.players: dict[str, dict[str, Any]] = {}
        self.map_votes: dict[str, dict[str, int]] = {}
        self.ended_turn: dict[str, bool] = {"host": False, "client": False}

    def state_for(self, role: str) -> dict[str, Any]:
        with self.lock:
            is_host = role == "host"
            local_net_id = 1 if is_host else 1001
            lobby_obj = None
            if self.lobby_active and not self.in_run:
                lobby_obj = {
                    "active": True,
                    "role": role,
                    "port": self.enet_port,
                    "host": "0.0.0.0" if is_host else "127.0.0.1",
                    "net_id": local_net_id,
                    "seed": self.seed,
                    "ascension": 0,
                    "should_save": False,
                    "is_beginning_run": False,
                    "last_error": None,
                    "players": [
                        {
                            "net_id": p["net_id"],
                            "slot_id": p["slot_id"],
                            "character_id": p["character_id"],
                            "character_name": p["character_name"],
                            "is_ready": p["is_ready"],
                            "is_local": p["role"] == role,
                        }
                        for p in self.players.values()
                    ],
                }
            run_obj = None
            combat_obj = None
            map_obj = None
            legal: list[dict[str, Any]] = []
            if self.in_run:
                ordered = list(self.players.values())
                run_players = [
                    {
                        "index": i,
                        "net_id": p["net_id"],
                        "character_id": p["character_id"],
                        "character_name": p["character_name"],
                        "hp": 75,
                        "max_hp": 75,
                        "block": 0,
                        "gold": 99,
                        "is_local": p["role"] == role,
                        "is_alive": True,
                        "ended_turn": self.ended_turn[p["role"]],
                    }
                    for i, p in enumerate(ordered)
                ]
                mp_votes = [
                    {"player_index": i, "net_id": p["net_id"], "col": self.map_votes[p["role"]]["col"], "row": self.map_votes[p["role"]]["row"]}
                    for i, p in enumerate(ordered)
                    if p["role"] in self.map_votes
                ]
                waiting_teammates = self.in_combat and self.ended_turn[role] and not all(self.ended_turn.values())
                run_obj = {
                    "character_id": self.players[role]["character_id"],
                    "character_name": self.players[role]["character_name"],
                    "seed": self.seed,
                    "ascension": 0,
                    "act_index": 0,
                    "act_name": "Overgrowth",
                    "floor": 1,
                    "hp": 75,
                    "max_hp": 75,
                    "gold": 99,
                    "is_multiplayer": True,
                    "local_player_index": 0 if is_host else 1,
                    "players": run_players,
                    "multiplayer": {
                        "net_type": "Host" if is_host else "Client",
                        "local_net_id": local_net_id,
                        "connected_player_ids": [p["net_id"] for p in ordered],
                        "map_votes": mp_votes,
                        "event_is_shared": False,
                        "event_votes": [],
                        "treasure_votes": [],
                        "act_change_waiting": False,
                        "combat_ready_to_end_turn": [
                            {"player_index": i, "net_id": p["net_id"], "ended_turn": self.ended_turn[p["role"]]}
                            for i, p in enumerate(ordered)
                        ],
                        "waiting_for_teammates_end_turn": waiting_teammates,
                    },
                    "relics": [],
                    "potions": [],
                }
                if self.screen == "map":
                    map_obj = {
                        "current_coord": {"col": 0, "row": 0},
                        "is_open": True,
                        "available_nodes": [{"index": 0, "col": 2, "row": 1, "type": "monster", "label": "Monster (2, 1)"}],
                    }
                    legal = [{"action": "map_move", "label": "Vote (2,1)", "params": {"col": 2, "row": 1, "index": 0}}]
                elif self.screen == "combat":
                    combat_obj = {
                        "round": self.round,
                        "side": "player",
                        "is_play_phase": True,
                        "incoming_damage": 6,
                        "player": {"hp": 75, "max_hp": 75, "block": 0, "energy": 3, "max_energy": 3, "stars": 0, "powers": []},
                        "allies": [],
                        "hand": [
                            {
                                "index": 0,
                                "instance_id": f"{role}_c0",
                                "id": "CARD.STRIKE_IRONCLAD" if is_host else "CARD.STRIKE_DEFECT",
                                "name": "Strike",
                                "type": "attack",
                                "cost": 1,
                                "target_type": "any_enemy",
                                "playable": not self.ended_turn[role],
                                "description": "Deal 6 damage.",
                            }
                        ],
                        "piles": {"draw_count": 5, "discard_count": 0, "exhaust_count": 0},
                        "enemies": [
                            {"index": 0, "id": "MONSTER.BOWLBUG_SILK", "name": "Bowlbug", "hp": 60, "max_hp": 60, "block": 0, "is_alive": True, "is_targetable": True, "intent": {"type": "attack", "label": "Attack 6", "damage": 6, "hits": 1}, "powers": []}
                        ],
                    }
                    if self.ended_turn[role]:
                        legal = [{"action": "undo_end_turn", "label": "Undo End Turn", "params": {}}]
                    else:
                        legal = [
                            {"action": "play_card", "label": "Play Strike -> Bowlbug", "params": {"card_index": 0, "target_index": 0}},
                            {"action": "end_turn", "label": "End Turn", "params": {}},
                        ]
            return {
                "screen": "coop_lobby" if (self.lobby_active and not self.in_run) else self.screen,
                "is_idle": True,
                "in_run": self.in_run,
                "in_combat": self.in_combat,
                "timescale": 4.0,
                "coop_lobby": lobby_obj,
                "run": run_obj,
                "combat": combat_obj,
                "map": map_obj,
                "overlay": None,
                "legal_actions": legal,
            }

    def handle(self, role: str, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if method == "GET" and path == "/health":
            return {
                "ok": True,
                "state_version": self.version,
                "error": None,
                "data": {
                    "bridge_version": __version__,
                    "protocol_version": __protocol_version__,
                    "game_version": "v0.111.1",
                    "pid": 10001 if role == "host" else 10002,
                    "ready": True,
                    "is_idle": True,
                    "in_run": self.in_run,
                    "in_combat": self.in_combat,
                    "screen": self.state_for(role)["screen"],
                    "loaded_mods": ["Sts2McpBridge"],
                    "state_version": self.version,
                },
            }
        if method == "GET" and path == "/state":
            return {"ok": True, "state_version": self.version, "error": None, "data": self.state_for(role)}
        if method == "GET" and path == "/logs":
            return {
                "ok": True,
                "state_version": self.version,
                "error": None,
                "data": {"entries": [], "latest_seq": 0, "oldest_seq": 0, "dropped_count": 0, "total_buffered": 0, "has_more": False},
            }
        if method == "POST" and path == "/debug/helper":
            helper = str(body.get("helper") or "")
            p = body.get("params") or {}
            with self.lock:
                self.version += 1
                if helper == "coop_host":
                    self.lobby_active = True
                    self.in_run = False
                    self.in_combat = False
                    self.seed = str(p.get("seed") or "COOPTEST01")
                    self.enet_port = int(p.get("port") or 33771)
                    ch = str(p.get("character_id") or "IRONCLAD").upper()
                    cid = ch if ch.startswith("CHARACTER.") else f"CHARACTER.{ch}"
                    self.players = {
                        "host": {"role": "host", "net_id": 1, "slot_id": 0, "character_id": cid, "character_name": cid.split(".")[-1].title(), "is_ready": False}
                    }
                elif helper == "coop_join":
                    ch = str(p.get("character_id") or "DEFECT").upper()
                    cid = ch if ch.startswith("CHARACTER.") else f"CHARACTER.{ch}"
                    self.players["client"] = {
                        "role": "client",
                        "net_id": int(p.get("net_id") or 1001),
                        "slot_id": 1,
                        "character_id": cid,
                        "character_name": cid.split(".")[-1].title(),
                        "is_ready": False,
                    }
                elif helper == "coop_ready":
                    if role in self.players:
                        self.players[role]["is_ready"] = bool(p.get("ready", True))
                    if len(self.players) == 2 and all(pl["is_ready"] for pl in self.players.values()):
                        self.lobby_active = False
                        self.in_run = True
                        self.in_combat = False
                        self.screen = "map"
                elif helper == "coop_disconnect":
                    self.lobby_active = False
                return {"ok": True, "state_version": self.version, "error": None, "data": {"helper": helper, "message": "ok", "details": {}}}
        if method == "POST" and path == "/act":
            action = str(body.get("action") or "")
            p = body.get("params") or {}
            details: dict[str, Any] = {}
            with self.lock:
                self.version += 1
                if action == "map_move":
                    self.map_votes[role] = {"col": int(p.get("col", 2)), "row": int(p.get("row", 1))}
                    transitioned = len(self.map_votes) >= 2
                    if transitioned:
                        self.screen = "combat"
                        self.in_combat = True
                        self.round = 1
                        self.ended_turn = {"host": False, "client": False}
                    details = {"col": int(p.get("col", 2)), "row": int(p.get("row", 1)), "voted": True, "transitioned": transitioned}
                elif action == "end_turn":
                    self.ended_turn[role] = True
                    if all(self.ended_turn.values()):
                        self.round += 1
                        self.ended_turn = {"host": False, "client": False}
                        details = {"turn_number": self.round - 1, "waiting_for_teammates": False}
                    else:
                        details = {"turn_number": self.round, "waiting_for_teammates": True}
                elif action == "undo_end_turn":
                    self.ended_turn[role] = False
                    details = {"undone": True, "turn_number": self.round}
                elif action == "abandon_run":
                    self.in_run = False
                    self.in_combat = False
                    self.screen = "main_menu"
            return {
                "ok": True,
                "state_version": self.version,
                "error": None,
                "data": {
                    "results": [{"index": 0, "action": action, "ok": True, "message": f"{action} ok", "elapsed_ms": 5, "error": None, "details": details}],
                    "settled": True,
                    "is_idle": True,
                    "state": self.state_for(role) if body.get("return_state", "standard") != "none" else None,
                },
            }
        return {"ok": False, "state_version": self.version, "error": {"code": "NOT_FOUND", "message": path}, "data": None}


def _serve_mock(dispatch_fn: Any) -> tuple[_ThreadedHTTPServer, int]:
    port = _free_port()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _respond(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            payload = dispatch_fn(method, parsed.path, query, body)
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200 if payload.get("ok") else 404)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._respond("GET")

        def do_POST(self) -> None:
            self._respond("POST")

    srv = _ThreadedHTTPServer(("127.0.0.1", port), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_mod_scenario_runner_script_e2e_against_mock_bridge(tmp_path: Path) -> None:
    mock = _SingleplayerMockBridge()
    srv, port = _serve_mock(mock.handle_request)
    try:
        out_dir = tmp_path / "scenario_reports"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "mod_scenario_runner.py"),
                str(EXAMPLES_SCENARIOS_DIR),
                "--bridge-url",
                f"http://127.0.0.1:{port}",
                "--output-dir",
                str(out_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        payload = json.loads(proc.stdout)
        assert payload["passed"] is True
        assert payload["suites_executed"] == 2
        assert payload["passed_cases"] == payload["total_cases"] == 5
        assert len(list(out_dir.glob("*.json"))) == 1
        assert len(list(out_dir.glob("*.md"))) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_run_benchmark_script_e2e_against_mock_bridge(tmp_path: Path) -> None:
    mock = _SingleplayerMockBridge()
    srv, port = _serve_mock(mock.handle_request)
    try:
        out_dir = tmp_path / "bench_reports"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "run_benchmark.py"),
                "--policy",
                "heuristic",
                "--characters",
                "IRONCLAD",
                "--seeds",
                "BENCH_A,BENCH_B",
                "--max-floors",
                "3",
                "--max-steps",
                "40",
                "--use-compact",
                "--use-diff",
                "--bridge-url",
                f"http://127.0.0.1:{port}",
                "--output-dir",
                str(out_dir),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        json_files = list(out_dir.glob("*.json"))
        md_files = list(out_dir.glob("*.md"))
        assert len(json_files) == 1
        assert len(md_files) == 1
        rep = json.loads(json_files[0].read_text(encoding="utf-8"))
        assert rep["aggregate"]["total_runs"] == 2
        assert rep["aggregate"]["total_runtime_errors"] == 0
        assert rep["aggregate"]["token_efficiency"]["compact_savings_pct"] > 0
        assert rep["aggregate"]["total_combats_won"] >= 2
        md = md_files[0].read_text(encoding="utf-8")
        assert "BENCH_A" in md and "BENCH_B" in md
    finally:
        srv.shutdown()
        srv.server_close()


def test_coop_dual_test_script_e2e_against_dual_mock_bridges(tmp_path: Path) -> None:
    cluster = _CoopClusterState()
    host_srv, host_port = _serve_mock(lambda m, p, q, b: cluster.handle("host", m, p, b))
    client_srv, client_port = _serve_mock(lambda m, p, q, b: cluster.handle("client", m, p, b))
    try:
        out_file = tmp_path / "coop_report.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "coop_dual_test.py"),
                "--no-launch",
                "--host-port",
                str(host_port),
                "--client-port",
                str(client_port),
                "--output",
                str(out_file),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        rep = json.loads(out_file.read_text(encoding="utf-8"))
        assert rep["passed"] is True
        check_names = {c["name"]: c["passed"] for c in rep["checks"]}
        assert check_names["coop_host"] is True
        assert check_names["coop_join"] is True
        assert check_names["coop_lobby_two_players"] is True
        assert check_names["coop_ready_and_start"] is True
        assert check_names["verify_multiplayer_run_state"] is True
        assert check_names["coop_map_voting_and_enter_combat"] is True
        assert check_names["coop_combat_turn_sync"] is True
        assert check_names["zero_errors_both_peers"] is True
    finally:
        host_srv.shutdown()
        host_srv.server_close()
        client_srv.shutdown()
        client_srv.server_close()


@pytest.mark.asyncio
async def test_real_sts2_inspector_diff_and_pck_audit_when_installed() -> None:
    cfg = ServerConfig()
    if not cfg.inspector_exe_path.is_file() or not cfg.sts2_dll_path.is_file() or not cfg.base_pck_path.is_file():
        pytest.skip("Real Sts2Inspector.exe, sts2.dll, or SlayTheSpire2.pck not installed in this environment.")

    inspector = CodeInspector(cfg)
    diff_res = await inspector.diff("sts2", "sts2", max_items=20)
    assert diff_res["ok"] is True
    assert diff_res["report"]["summary"]["breaking_count"] == 0
    assert diff_res["report"]["summary"]["types_new"] > 1000

    audit_res = await inspector.pck_audit(target="sts2", lang="eng", max_items=20)
    assert audit_res["ok"] is True
    assert audit_res["report"]["healthy"] is True
    assert audit_res["report"]["error_count"] == 0
    assert audit_res["report"]["total_entries"] > 1000


def test_sanitization_gate_script_passes() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "check_sanitization.py")],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"Sanitization gate failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
