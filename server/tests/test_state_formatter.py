"""Unit tests for token-efficient compact Markdown formatter and incremental state diff engine."""

from __future__ import annotations

import json
from typing import Any

from sts2_mcp.state_formatter import compute_state_diff, render_compact_state


def _combat_state(
    *,
    hp: int = 72,
    block: int = 0,
    energy: int = 3,
    gold: int = 99,
    enemy_hp: int = 42,
    enemy_block: int = 0,
    hand: list[dict[str, Any]] | None = None,
    powers: list[dict[str, Any]] | None = None,
    relics: list[dict[str, Any]] | None = None,
    overlay: dict[str, Any] | None = None,
    screen: str = "combat",
) -> dict[str, Any]:
    return {
        "screen": screen,
        "is_idle": True,
        "in_run": True,
        "in_combat": screen == "combat",
        "timescale": 2.0,
        "run": {
            "character_id": "CHARACTER.DEFECT",
            "character_name": "Defect",
            "seed": "SEED01",
            "act_index": 0,
            "act_name": "Overgrowth",
            "floor": 3,
            "hp": hp,
            "max_hp": 75,
            "gold": gold,
            "room_type": "monster",
            "deck_count": 10,
            "is_multiplayer": True,
            "local_player_index": 0,
            "players": [
                {"index": 0, "character_name": "Defect", "hp": hp, "max_hp": 75, "gold": gold, "is_local": True, "is_alive": True, "ended_turn": False},
                {"index": 1, "character_name": "Ironclad", "hp": 80, "max_hp": 80, "gold": 110, "is_local": False, "is_alive": True, "ended_turn": True},
            ],
            "relics": relics if relics is not None else [{"id": "RELIC.CRACKED_CORE", "name": "Cracked Core", "description": "At the start of each combat, Channel 1 Lightning."}],
            "potions": [{"slot": 0, "id": "POTION.FIRE_POTION", "name": "Fire Potion", "target_type": "any_enemy"}],
        },
        "combat": {
            "round": 1,
            "side": "player",
            "incoming_damage": 11,
            "player": {
                "hp": hp,
                "max_hp": 75,
                "block": block,
                "energy": energy,
                "max_energy": 3,
                "stars": 1,
                "orbs": {
                    "capacity": 3,
                    "items": [{"index": 0, "id": "ORB.LIGHTNING", "name": "Lightning", "passive_value": 3, "evoke_value": 8}],
                },
                "powers": powers if powers is not None else [{"id": "POWER.FOCUS", "name": "Focus", "amount": 2}],
            },
            "allies": [{"index": 0, "id": "MONSTER.OSTY", "name": "Osty", "hp": 10, "max_hp": 10, "block": 0, "is_pet": True}],
            "hand": hand if hand is not None else [
                {
                    "index": 0,
                    "instance_id": "c0",
                    "id": "CARD.STRIKE_DEFECT",
                    "name": "Strike",
                    "type": "attack",
                    "cost": 1,
                    "star_cost": 0,
                    "target_type": "any_enemy",
                    "playable": True,
                    "keywords": [],
                    "description": "Deal 6 damage.",
                },
                {
                    "index": 1,
                    "instance_id": "c1",
                    "id": "CARD.ZAP",
                    "name": "Zap",
                    "type": "skill",
                    "cost": 1,
                    "star_cost": 0,
                    "target_type": "self",
                    "playable": True,
                    "keywords": ["retain"],
                    "description": "Channel 1 Lightning.",
                },
            ],
            "piles": {"draw_count": 5, "discard_count": 0, "exhaust_count": 0},
            "enemies": [
                {
                    "index": 0,
                    "id": "MONSTER.JAW_WORM",
                    "name": "Jaw Worm",
                    "hp": enemy_hp,
                    "max_hp": 42,
                    "block": enemy_block,
                    "is_alive": enemy_hp > 0,
                    "intent": {"type": "attack", "label": "Attack 11", "damage": 11, "hits": 1},
                    "powers": [{"id": "POWER.VULNERABLE", "name": "Vulnerable", "amount": 2}],
                }
            ],
        },
        "overlay": overlay,
        "legal_actions": [
            {"action": "play_card", "params": {"card_index": 0, "target_index": 0}},
            {"action": "play_card", "params": {"card_index": 1}},
            {"action": "end_turn", "params": {}},
        ],
    }


def test_render_compact_state_is_dense_and_includes_key_mechanics() -> None:
    st = _combat_state()
    compact = render_compact_state(st, state_version=42)
    raw_json = json.dumps(st, ensure_ascii=False)

    assert len(compact) < len(raw_json) * 0.65
    assert "# STS2 v42 | screen=combat | idle=true | Floor 3 (Overgrowth) | Seed SEED01 | x2.0" in compact
    assert "Orbs (1/3): [0] Lightning (P:3/E:8)" in compact
    assert "Allies: [0] Osty HP 10/10 Block 0 (pet)" in compact
    assert "Co-op Players:" in compact
    assert "Incoming: 11" in compact
    assert "{retain}" in compact
    assert "play_card(0->0)" in compact


def test_compute_state_diff_handles_baseline_screen_change_and_deltas() -> None:
    s1 = _combat_state()

    # No baseline -> full_refresh
    d0 = compute_state_diff(None, s1, from_version=0, to_version=1)
    assert d0["full_refresh"] is True
    assert d0["reason"] == "no_baseline"

    # Same screen combat mutation -> crisp incremental delta
    s2 = _combat_state(
        hp=68,
        block=5,
        energy=2,
        gold=110,
        enemy_hp=36,
        hand=[s1["combat"]["hand"][1], {"index": 1, "instance_id": "c2", "id": "CARD.DEFEND_DEFECT", "name": "Defend", "cost": 1, "playable": True}],
        powers=[{"id": "POWER.FOCUS", "name": "Focus", "amount": 3}],
        relics=s1["run"]["relics"] + [{"id": "RELIC.LANTERN", "name": "Lantern"}],
    )
    d1 = compute_state_diff(s1, s2, from_version=1, to_version=2)
    assert d1["full_refresh"] is False
    assert d1["hp_delta"] == -4
    assert d1["block_delta"] == 5
    assert d1["energy_delta"] == -1
    assert d1["gold_delta"] == 11
    assert [c["id"] for c in d1["hand_removed"]] == ["CARD.STRIKE_DEFECT"]
    assert [c["id"] for c in d1["hand_added"]] == ["CARD.DEFEND_DEFECT"]
    assert d1["enemy_deltas"][0]["hp_delta"] == -6
    assert d1["powers_changed"][0] == {"owner": "player", "id": "POWER.FOCUS", "name": "Focus", "prev_amount": 2, "amount": 3}
    assert d1["relics_added"][0]["id"] == "RELIC.LANTERN"

    # Screen change -> full_refresh
    s3 = _combat_state(screen="rewards")
    d2 = compute_state_diff(s2, s3, from_version=2, to_version=3)
    assert d2["full_refresh"] is True
    assert d2["reason"] == "screen_changed"
    assert d2["screen_changed"] is True


def test_compute_state_diff_shifted_hand_enemy_powers_stackless_and_full_refresh_triggers() -> None:
    s1 = _combat_state(
        hand=[
            {"index": 0, "instance_id": "card_0_aaa111", "id": "CARD.STRIKE_DEFECT", "name": "Strike", "cost": 1, "playable": True},
            {"index": 1, "instance_id": "card_1_bbb222", "id": "CARD.ZAP", "name": "Zap", "cost": 1, "playable": True},
            {"index": 2, "instance_id": "card_2_ccc333", "id": "CARD.DEFEND_DEFECT", "name": "Defend", "cost": 1, "playable": True},
        ],
        powers=[{"id": "POWER.FOCUS", "name": "Focus", "amount": 2}],
    )
    # Play card 0: remaining cards shift indices (card_1_bbb222 -> card_0_bbb222, card_2_ccc333 -> card_1_ccc333)
    s2 = _combat_state(
        hand=[
            {"index": 0, "instance_id": "card_0_bbb222", "id": "CARD.ZAP", "name": "Zap", "cost": 1, "playable": True},
            {"index": 1, "instance_id": "card_1_ccc333", "id": "CARD.DEFEND_DEFECT", "name": "Defend", "cost": 1, "playable": True},
        ],
        powers=[
            {"id": "POWER.FOCUS", "name": "Focus", "amount": 2},
            {"id": "POWER.BARRICADE", "name": "Barricade", "amount": None},
        ],
    )
    # Also mutate enemy power + piles + test enemy index=None guard
    s2["combat"]["piles"]["discard_count"] = 1
    s2["combat"]["enemies"][0]["index"] = None
    s2["combat"]["enemies"][0]["powers"] = [
        {"id": "POWER.VULNERABLE", "name": "Vulnerable", "amount": 3},
        {"id": "POWER.CURIOUS", "name": "Curious", "amount": None},
    ]

    diff = compute_state_diff(s1, s2, from_version=1, to_version=2)
    assert diff["full_refresh"] is False
    # Zero churn on shifted surviving cards!
    assert diff["hand_added"] == []
    assert [c["id"] for c in diff["hand_removed"]] == ["CARD.STRIKE_DEFECT"]
    assert diff["piles"]["discard_count"] == 1

    # Stackless player power added + enemy powers diffed
    by_owner_id = {(p["owner"], p["id"]): p for p in diff["powers_changed"]}
    assert by_owner_id[("player", "POWER.BARRICADE")]["change"] == "added"
    assert by_owner_id[("enemy:0", "POWER.VULNERABLE")]["amount"] == 3
    assert by_owner_id[("enemy:0", "POWER.CURIOUS")]["change"] == "added"

    # Floor change triggers full_refresh even on same screen
    s_next_floor = _combat_state()
    s_next_floor["run"]["floor"] = 4
    d_floor = compute_state_diff(s1, s_next_floor, from_version=1, to_version=3)
    assert d_floor["full_refresh"] is True
    assert d_floor["reason"] == "floor_changed"

    # Overlay type change triggers full_refresh
    s_ov = _combat_state(overlay={"type": "hand_select", "min_select": 1, "max_select": 1, "options": []})
    d_ov = compute_state_diff(s1, s_ov, from_version=1, to_version=4)
    assert d_ov["full_refresh"] is True
    assert d_ov["reason"] == "overlay_type_changed"


def test_render_compact_state_renders_affliction_overlay_flags_coop_and_none_idle() -> None:
    st = _combat_state(
        overlay={
            "type": "hand_select",
            "title": "Select Cards",
            "min_select": 0,
            "max_select": 2,
            "require_confirmation": True,
            "can_cancel": True,
            "options": [],
        }
    )
    st["is_idle"] = None
    st["combat"]["hand"][0]["affliction"] = {"id": "AFFL.ENTANGLED", "name": "Entangled"}
    st["run"]["players"][0]["block"] = 12
    st["run"]["players"][1]["block"] = 0
    st["run"]["players"][1]["is_alive"] = False

    compact = render_compact_state(st, state_version=7)
    assert "idle=false" in compact
    assert "idle=none" not in compact
    assert "[Affl:Entangled]" in compact
    assert "require_confirmation" in compact
    assert "can_cancel" in compact
    assert "Block 12" in compact
    assert "[DEAD]" in compact


def test_render_compact_state_and_diff_for_coop_lobby_and_multiplayer_votes() -> None:
    # 1. Co-op lobby screen rendering & ready-status diff
    lobby_s1: dict[str, Any] = {
        "screen": "coop_lobby",
        "is_idle": True,
        "in_run": False,
        "in_combat": False,
        "coop_lobby": {
            "active": True,
            "role": "host",
            "port": 33771,
            "seed": "COOPSEED1",
            "ascension": 2,
            "players": [
                {"slot_id": 0, "net_id": 1, "character_id": "CHARACTER.IRONCLAD", "character_name": "Ironclad", "is_ready": True, "is_local": True},
                {"slot_id": 1, "net_id": 2, "character_id": "CHARACTER.DEFECT", "character_name": "Defect", "is_ready": False, "is_local": False},
            ],
        },
        "legal_actions": [],
    }
    lobby_md = render_compact_state(lobby_s1, state_version=5)
    assert "Co-op Lobby: role=host | port=33771 | seed=COOPSEED1 | A2 | players=2" in lobby_md
    assert "(Ironclad) [READY]" in lobby_md
    assert "(Defect) [NOT_READY]" in lobby_md

    lobby_s2 = json.loads(json.dumps(lobby_s1))
    lobby_s2["coop_lobby"]["players"][1]["is_ready"] = True
    lobby_diff = compute_state_diff(lobby_s1, lobby_s2, from_version=5, to_version=6)
    assert lobby_diff["full_refresh"] is False
    assert lobby_diff["coop_lobby_changed"] is True
    assert len(lobby_diff["coop_lobby_delta"]["ready_changes"]) == 1
    assert lobby_diff["coop_lobby_delta"]["ready_changes"][0]["is_ready"] is True

    # 2. In-run multiplayer section (map votes, shared event votes, treasure votes, end-turn ready & waiting flags)
    mp_s1 = _combat_state()
    mp_s1["run"]["multiplayer"] = {
        "net_type": "Host",
        "local_net_id": 1,
        "map_votes": [{"player_index": 0, "net_id": 1, "col": 2, "row": 1}],
        "event_is_shared": True,
        "event_votes": [{"player_index": 0, "net_id": 1, "option_index": 1}],
        "treasure_votes": [{"player_index": 0, "net_id": 1, "vote_received": True, "relic_index": 0}],
        "act_change_waiting": False,
        "combat_ready_to_end_turn": [
            {"player_index": 0, "net_id": 1, "ended_turn": False},
            {"player_index": 1, "net_id": 2, "ended_turn": True},
        ],
        "waiting_for_teammates_end_turn": False,
    }
    mp_md = render_compact_state(mp_s1, state_version=10)
    assert "Multiplayer: net=Host" in mp_md
    assert "map_votes=[P0->(2,1)]" in mp_md
    assert "shared_event_votes=[P0->1]" in mp_md
    assert "treasure_votes=[P0->relic#0]" in mp_md
    assert "ready_end_turn=[P0:PLAY, P1:END]" in mp_md

    mp_s2 = json.loads(json.dumps(mp_s1))
    mp_s2["run"]["players"][0]["ended_turn"] = True
    mp_s2["run"]["multiplayer"]["map_votes"].append({"player_index": 1, "net_id": 2, "col": 2, "row": 1})
    mp_s2["run"]["multiplayer"]["combat_ready_to_end_turn"][0]["ended_turn"] = True
    mp_s2["run"]["multiplayer"]["waiting_for_teammates_end_turn"] = True

    mp_md2 = render_compact_state(mp_s2, state_version=11)
    assert "waiting=waiting_for_teammates_end_turn" in mp_md2

    mp_diff = compute_state_diff(mp_s1, mp_s2, from_version=10, to_version=11)
    assert mp_diff["full_refresh"] is False
    assert mp_diff["multiplayer_changed"] is True
    assert len(mp_diff["multiplayer_delta"]["map_votes"]) == 2
    assert mp_diff["multiplayer_delta"]["waiting_for_teammates_end_turn"] is True
    assert mp_diff["multiplayer_delta"]["players_ended_turn_changed"][0]["index"] == 0
    assert mp_diff["multiplayer_delta"]["players_ended_turn_changed"][0]["ended_turn"] is True


def test_state_formatter_cancel_vote_last_error_connected_ids_non_lossy_diff_and_teammate_deltas() -> None:
    # 1. map_move(cancel_vote=True) renders explicitly instead of map_move(None)
    lobby_state: dict[str, Any] = {
        "screen": "coop_lobby",
        "is_idle": True,
        "in_run": False,
        "in_combat": False,
        "coop_lobby": {
            "active": True,
            "role": "client",
            "port": 33771,
            "last_error": "Connection timed out",
            "players": [{"slot_id": 0, "net_id": 1, "character_name": "Ironclad", "is_ready": False, "is_local": False}],
        },
        "legal_actions": [{"action": "map_move", "params": {"cancel_vote": True}}],
    }
    compact_lobby = render_compact_state(lobby_state, state_version=3)
    assert "last_error=Connection timed out" in compact_lobby
    assert "map_move(cancel_vote=True)" in compact_lobby
    assert "map_move(None)" not in compact_lobby

    lobby_s2 = json.loads(json.dumps(lobby_state))
    lobby_s2["coop_lobby"]["last_error"] = "Peer disconnected"
    lobby_diff = compute_state_diff(lobby_state, lobby_s2, from_version=3, to_version=4)
    assert lobby_diff["coop_lobby_changed"] is True
    assert lobby_diff["coop_lobby_delta"]["prev_last_error"] == "Connection timed out"
    assert lobby_diff["coop_lobby_delta"]["last_error"] == "Peer disconnected"

    # 2. connected_player_ids + non-lossy potions/orbs/allies + Co-op teammate HP/block/gold deltas
    s1 = _combat_state()
    s1["run"]["multiplayer"] = {
        "net_type": "Host",
        "connected_player_ids": [1, 1001],
    }
    s1["run"]["players"][1]["block"] = 0
    compact_mp = render_compact_state(s1, state_version=10)
    assert "connected=[1,1001]" in compact_mp

    s2 = json.loads(json.dumps(s1))
    s2["run"]["multiplayer"]["connected_player_ids"] = [1]
    s2["run"]["potions"] = [
        {"slot": 0, "id": "POTION.BLOCK_POTION", "name": "Block Potion", "target_type": "self"}
    ]
    s2["combat"]["player"]["orbs"]["items"].append(
        {"index": 1, "id": "ORB.FROST", "name": "Frost", "passive_value": 2, "evoke_value": 5}
    )
    s2["combat"]["allies"][0]["hp"] = 6
    s2["run"]["players"][1]["hp"] = 68
    s2["run"]["players"][1]["block"] = 9
    s2["run"]["players"][1]["gold"] = 95

    d = compute_state_diff(s1, s2, from_version=10, to_version=11)
    assert d["full_refresh"] is False
    assert d["potions_changed"] is True
    assert d["potions"][0]["id"] == "POTION.BLOCK_POTION"
    assert d["orbs_changed"] is True
    assert len(d["orbs"]["items"]) == 2
    assert d["allies_changed"] is True
    assert d["allies"][0]["hp"] == 6
    assert d["multiplayer_changed"] is True
    assert d["multiplayer_delta"]["connected_player_ids"] == [1]
    assert len(d["teammate_deltas"]) == 1
    tm = d["teammate_deltas"][0]
    assert tm["index"] == 1
    assert tm["hp_delta"] == -12
    assert tm["block_delta"] == 9
    assert tm["gold_delta"] == -15
    assert d["multiplayer_delta"]["teammate_deltas"] == d["teammate_deltas"]
