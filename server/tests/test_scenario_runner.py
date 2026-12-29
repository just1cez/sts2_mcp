"""Unit & mock end-to-end tests for the declarative scenario assertion engine."""

from __future__ import annotations

import builtins
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from sts2_mcp.bridge_client import BridgeClient
from sts2_mcp.scenario_runner import (
    evaluate_assertions,
    find_hand_card_index,
    find_potion_slot,
    id_matches,
    load_scenario_suite,
    normalize_event_kind,
    render_scenario_markdown,
    run_scenario_suite,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_state(
    *,
    screen: str = "combat",
    in_combat: bool = True,
    hp: int = 75,
    block: int = 0,
    energy: int = 3,
    gold: int = 99,
    stars: int = 0,
    hand: list[dict[str, Any]] | None = None,
    piles: dict[str, int] | None = None,
    orbs: list[dict[str, Any]] | None = None,
    player_powers: list[dict[str, Any]] | None = None,
    enemies: list[dict[str, Any]] | None = None,
    potions: list[dict[str, Any]] | None = None,
    round_num: int = 1,
) -> dict[str, Any]:
    return {
        "screen": screen,
        "is_idle": True,
        "in_run": True,
        "in_combat": in_combat,
        "run": {
            "character_id": "CHARACTER.IRONCLAD",
            "hp": hp,
            "max_hp": 80,
            "gold": gold,
            "potions": potions if potions is not None else [],
        },
        "combat": {
            "round": round_num,
            "side": "player",
            "incoming_damage": 10,
            "player": {
                "hp": hp,
                "max_hp": 80,
                "block": block,
                "energy": energy,
                "max_energy": 3,
                "stars": stars,
                "orbs": {"capacity": 3, "items": orbs if orbs is not None else []},
                "powers": player_powers if player_powers is not None else [],
            },
            "hand": hand if hand is not None else [],
            "piles": piles if piles is not None else {"draw_count": 5, "discard_count": 0, "exhaust_count": 0},
            "enemies": enemies if enemies is not None else [
                {
                    "index": 0,
                    "id": "MONSTER.BOWLBUG_ROCK",
                    "name": "Bowlbug",
                    "hp": 46,
                    "max_hp": 46,
                    "block": 0,
                    "is_alive": True,
                    "powers": [],
                }
            ],
        }
        if in_combat
        else None,
    }


def test_normalize_event_kind_and_id_matches() -> None:
    assert normalize_event_kind("DamageReceivedEntry") == "damage_received"
    assert normalize_event_kind("CardPlayStartedEntry") == "card_play_started"
    assert normalize_event_kind("PowerReceivedEntry") == "power_received"
    assert normalize_event_kind("BlockGainedEntry") == "block_gained"
    assert normalize_event_kind("OrbChanneledEntry") == "orb_channeled"
    assert normalize_event_kind("damage_received") == "damage_received"
    assert normalize_event_kind("combat_started") == "combat_started"

    assert id_matches("CARD.BASH", "CARD.BASH") is True
    assert id_matches("CARD.BASH", "bash") is True
    assert id_matches("BASH", "CARD.BASH") is True
    assert id_matches("CARD.SAMPLEMOD-ICE_BOLT", "ICE_BOLT") is True
    assert id_matches("CARD.SUPER_STRIKE", "STRIKE") is False


def test_find_hand_card_index_and_potion_slot() -> None:
    st = _make_state(
        hand=[
            {"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike", "playable": True},
            {"index": 1, "id": "CARD.BASH", "name": "Bash", "playable": False},
            {"index": 2, "id": "CARD.BASH", "name": "Bash", "playable": True},
            {"index": 3, "id": "CARD.DEFEND_IRONCLAD", "title": "Defend", "playable": True},
        ],
        potions=[
            {"slot": 0, "id": "POTION.FIRE_POTION", "name": "Fire Potion"},
            {"slot": 2, "id": "POTION.BLOCK_POTION", "name": "Block Potion"},
        ],
    )
    # Prefers playable matching card (and reverse order prefers spawned copy)
    assert find_hand_card_index(st, "CARD.BASH") == 2
    assert find_hand_card_index(st, "bash") == 2
    assert find_hand_card_index(st, "Defend") == 3
    assert find_hand_card_index(st, "STRIKE_IRONCLAD") == 0
    assert find_hand_card_index(st, "CARD.NONEXISTENT") is None

    assert find_potion_slot(st, "POTION.FIRE_POTION") == 0
    assert find_potion_slot(st, "block_potion") == 2
    assert find_potion_slot(st, "Block Potion") == 2
    assert find_potion_slot(st, "POTION.MISSING") is None


def test_evaluate_assertions_covers_all_assertion_categories_pass_and_fail() -> None:
    before = _make_state(
        hp=75,
        block=0,
        energy=3,
        gold=100,
        stars=1,
        hand=[
            {"index": 0, "id": "CARD.BASH", "name": "Bash"},
            {"index": 1, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike"},
        ],
        piles={"draw_count": 5, "discard_count": 0, "exhaust_count": 0},
        orbs=[],
        player_powers=[{"id": "POWER.STRENGTH", "name": "Strength", "amount": 2}],
        enemies=[{"index": 0, "id": "MONSTER.BOWLBUG_ROCK", "hp": 46, "block": 0, "is_alive": True, "powers": []}],
    )
    after = _make_state(
        hp=75,
        block=5,
        energy=1,
        gold=100,
        stars=1,
        hand=[{"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike"}],
        piles={"draw_count": 5, "discard_count": 1, "exhaust_count": 0},
        orbs=[{"index": 0, "id": "ORB.LIGHTNING", "name": "Lightning"}],
        player_powers=[{"id": "POWER.STRENGTH", "name": "Strength", "amount": 2}],
        enemies=[
            {
                "index": 0,
                "id": "MONSTER.BOWLBUG_ROCK",
                "hp": 36,
                "block": 0,
                "is_alive": True,
                "powers": [{"id": "POWER.VULNERABLE", "name": "Vulnerable", "amount": 2}],
            }
        ],
    )
    events = [
        {"seq": 1, "kind": "card_play_started", "details": {"card_id": "CARD.BASH"}},
        {"seq": 2, "kind": "energy_spent", "details": {"amount": 2}},
        {"seq": 3, "kind": "damage_received", "details": {"damage": 10}},
        {"seq": 4, "kind": "power_received", "details": {"power_id": "POWER.VULNERABLE", "amount": 2}},
        {"seq": 5, "kind": "card_play_finished", "details": {"card_id": "CARD.BASH"}},
    ]

    spec = {
        "screen": "combat",
        "player": {
            "hp": 75,
            "hp_delta": 0,
            "hp_gte": 70,
            "hp_lte": 80,
            "block": 5,
            "block_delta": 5,
            "block_gte": 5,
            "energy": 1,
            "energy_delta": -2,
            "gold": 100,
            "gold_delta": 0,
            "stars": 1,
            "hand_count": 1,
            "hand_contains": ["CARD.STRIKE_IRONCLAD"],
            "draw_pile_count": 5,
            "discard_pile_count": 1,
            "exhaust_pile_count": 0,
            "orbs_count": 1,
            "orbs_count_gte": 1,
            "orbs_contains": ["ORB.LIGHTNING"],
            "has_power": [{"id": "POWER.STRENGTH", "min_amount": 2}],
        },
        "enemies": [
            {
                "index": 0,
                "hp_delta_lte": -8,
                "alive": True,
                "has_power": [{"id": "POWER.VULNERABLE", "min_amount": 2}],
            }
        ],
        "combat": {"round": 1, "over": False},
        "events_contain": [
            {"kind": "DamageReceivedEntry", "min_count": 1},
            {"kind": "PowerReceivedEntry", "details_contains": "VULNERABLE"},
        ],
        "events_order": ["CardPlayStartedEntry", "DamageReceivedEntry", "PowerReceivedEntry"],
        "zero_errors": True,
        "max_orphan_delta": 0,
    }

    res = evaluate_assertions(
        spec,
        before_state=before,
        after_state=after,
        events=events,
        errors=[],
        before_perf={"orphan_node_count": 4},
        after_perf={"orphan_node_count": 4},
    )
    assert len(res) > 20
    assert all(r["passed"] for r in res), [r for r in res if not r["passed"]]

    # Verify failing branches: wrong events_order, orphan leak > max_orphan_delta, runtime error
    fail_spec = {
        "events_order": ["PowerReceivedEntry", "DamageReceivedEntry"],
        "zero_errors": True,
        "max_orphan_delta": 0,
        "enemies": [{"index": 0, "hp_delta_lte": -20}],
    }
    fail_res = evaluate_assertions(
        fail_spec,
        before_state=before,
        after_state=after,
        events=events,
        errors=[{"seq": 9, "level": "exception", "message": "Boom"}],
        before_perf={"orphan_node_count": 4},
        after_perf={"orphan_node_count": 7},
    )
    by_path = {r["path"]: r for r in fail_res}
    assert by_path["events_order"]["passed"] is False
    assert by_path["zero_errors"]["passed"] is False
    assert by_path["max_orphan_delta"]["passed"] is False
    assert by_path["max_orphan_delta"]["actual"] == 3
    assert by_path["enemies[0].hp_delta_lte"]["passed"] is False


def test_load_scenario_suite_validation_yaml_hint_and_vanilla_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify both real example scenario fixtures load cleanly
    ic_suite = load_scenario_suite(REPO_ROOT / "examples" / "scenarios" / "vanilla_ironclad_basics.json")
    assert ic_suite["character"] == "IRONCLAD"
    assert len(ic_suite["cases"]) == 3

    df_suite = load_scenario_suite(REPO_ROOT / "examples" / "scenarios" / "vanilla_defect_orbs.json")
    assert df_suite["character"] == "DEFECT"
    assert len(df_suite["cases"]) == 2

    # Missing file
    with pytest.raises(FileNotFoundError):
        load_scenario_suite(tmp_path / "does_not_exist.json")

    # Invalid JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        load_scenario_suite(bad_json)

    # Empty cases
    empty_cases = tmp_path / "empty.json"
    empty_cases.write_text('{"suite_name": "x", "cases": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty 'cases'"):
        load_scenario_suite(empty_cases)

    # YAML file when pyyaml is unavailable raises clear install hint
    yml_file = tmp_path / "suite.yaml"
    yml_file.write_text("suite_name: y\ncases:\n  - name: c1\n", encoding="utf-8")
    real_import = builtins.__import__

    def _block_yaml(name: str, *args: Any, **kwargs: Any):
        if name == "yaml":
            raise ImportError("No module named 'yaml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_yaml)
    with pytest.raises(RuntimeError, match="pip install"):
        load_scenario_suite(yml_file)


async def test_run_scenario_suite_mock_end_to_end_and_markdown_rendering() -> None:
    sim: dict[str, Any] = {
        "in_run": False,
        "in_combat": False,
        "energy": 3,
        "block": 0,
        "enemy_hp": 46,
        "hand": [],
        "player_powers": [],
        "enemy_powers": [],
        "orbs": [],
        "events": [],
        "logs": [],
        "orphans": 2,
        "start_run_calls": [],
    }

    def _add_ev(kind: str, details: dict[str, Any]) -> None:
        sim["events"].append({"seq": len(sim["events"]) + 1, "kind": kind, "details": details, "summary": kind})

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path
        qs = dict(request.url.params)

        if path == "/state":
            st = _make_state(
                screen="combat" if sim["in_combat"] else "main_menu",
                in_combat=sim["in_combat"],
                energy=sim["energy"],
                block=sim["block"],
                hand=list(sim["hand"]),
                player_powers=list(sim["player_powers"]),
                orbs=list(sim["orbs"]),
                enemies=[
                    {
                        "index": 0,
                        "id": "MONSTER.BOWLBUG_ROCK",
                        "hp": sim["enemy_hp"],
                        "block": 0,
                        "is_alive": sim["enemy_hp"] > 0,
                        "powers": list(sim["enemy_powers"]),
                    }
                ],
            )
            st["in_run"] = sim["in_run"]
            return httpx.Response(200, json={"ok": True, "data": st, "state_version": 1, "error": None})

        if path == "/events":
            since = int(qs.get("since_seq", "0"))
            entries = [e for e in sim["events"] if e["seq"] > since]
            latest = sim["events"][-1]["seq"] if sim["events"] else 0
            return httpx.Response(200, json={"ok": True, "data": {"entries": entries, "latest_seq": latest}, "state_version": 1, "error": None})

        if path == "/logs":
            since = int(qs.get("since_seq", "0"))
            entries = [e for e in sim["logs"] if e["seq"] > since]
            latest = sim["logs"][-1]["seq"] if sim["logs"] else 0
            return httpx.Response(200, json={"ok": True, "data": {"entries": entries, "latest_seq": latest}, "state_version": 1, "error": None})

        if path == "/perf":
            return httpx.Response(200, json={"ok": True, "data": {"orphan_node_count": sim["orphans"], "fps": 60.0}, "state_version": 1, "error": None})

        if path == "/debug/helper":
            h = body["helper"]
            p = body.get("params") or {}
            if h == "start_encounter":
                sim["in_combat"] = True
                sim["energy"] = 3
                sim["block"] = 0
                sim["enemy_hp"] = 46
                sim["hand"] = []
                sim["player_powers"] = []
                sim["enemy_powers"] = []
            elif h == "set_energy":
                sim["energy"] = int(p["energy"])
            elif h == "set_block":
                sim["block"] = int(p["block"])
            elif h == "spawn_card":
                sim["hand"].append({"index": len(sim["hand"]), "id": p["card_id"], "name": p["card_id"].split(".")[-1], "playable": True})
            elif h == "apply_power":
                sim["player_powers"].append({"id": p["power_id"], "name": p["power_id"], "amount": int(p["amount"])})
            return httpx.Response(200, json={"ok": True, "data": {"helper": h}, "state_version": 2, "error": None})

        if path == "/act":
            act = body.get("action")
            p = body.get("params") or {}
            if act == "start_run":
                sim["start_run_calls"].append(p)
                sim["in_run"] = True
                sim["in_combat"] = True
            elif act == "play_card":
                idx = int(p["card_index"])
                card = sim["hand"].pop(idx)
                for i, c in enumerate(sim["hand"]):
                    c["index"] = i
                cid = card["id"]
                _add_ev("card_play_started", {"card_id": cid})
                if cid == "CARD.BASH":
                    sim["energy"] -= 2
                    sim["enemy_hp"] -= 8
                    sim["enemy_powers"].append({"id": "POWER.VULNERABLE_POWER", "name": "Vulnerable", "amount": 2})
                    _add_ev("damage_received", {"damage": 8})
                    _add_ev("power_received", {"power_id": "POWER.VULNERABLE_POWER", "amount": 2})
                elif cid == "CARD.DEFEND_IRONCLAD":
                    sim["energy"] -= 1
                    sim["block"] += 5
                    _add_ev("block_gained", {"amount": 5})
                elif cid == "CARD.STRIKE_IRONCLAD":
                    sim["energy"] -= 1
                    str_amt = sum(int(pw["amount"]) for pw in sim["player_powers"] if id_matches(pw["id"], "POWER.STRENGTH"))
                    dmg = 6 + str_amt
                    sim["enemy_hp"] -= dmg
                    _add_ev("damage_received", {"damage": dmg})
            return httpx.Response(200, json={"ok": True, "data": {"results": [{"ok": True}], "settled": True}, "state_version": 3, "error": None})

        return httpx.Response(404, json={"ok": False, "error": {"code": "NOT_FOUND", "message": path}})

    progress_updates: list[tuple[int, int, str]] = []

    async def _on_progress(idx: int, total: int, msg: str) -> None:
        progress_updates.append((idx, total, msg))

    client = BridgeClient("http://127.0.0.1:15526", transport=httpx.MockTransport(handler))
    try:
        res = await run_scenario_suite(
            client,
            REPO_ROOT / "examples" / "scenarios" / "vanilla_ironclad_basics.json",
            progress_callback=_on_progress,
        )
    finally:
        await client.aclose()

    assert res["ok"] is True
    assert res["passed"] is True
    assert res["passed_cases"] == 3
    assert res["failed_cases"] == 0
    # Reused a single unsaved run across all 3 cases!
    assert len(sim["start_run_calls"]) == 1
    assert sim["start_run_calls"][0]["should_save"] is False
    assert len(progress_updates) >= 3

    md = render_scenario_markdown(res)
    assert "# Scenario Suite: vanilla_ironclad_basics" in md
    assert "`PASS` (3/3 passed)" in md
    assert "`bash_applies_vulnerable_and_deals_damage`" in md

    # Verify failure markdown rendering too
    failed_res = dict(res)
    failed_res["passed"] = False
    failed_res["passed_cases"] = 2
    failed_res["failed_cases"] = 1
    failed_case = dict(res["cases"][0])
    failed_case["passed"] = False
    failed_case["failed_assertions"] = [
        {"path": "player.energy", "passed": False, "expected": 1, "actual": 0, "message": "player.energy: expected 1, got 0"}
    ]
    failed_res["cases"] = [failed_case, *res["cases"][1:]]
    fail_md = render_scenario_markdown(failed_res)
    assert "## Failures" in fail_md
    assert "player.energy" in fail_md


def test_unknown_assertion_keys_rejected_with_clear_validation_error() -> None:
    st = _make_state()

    with pytest.raises(ValueError, match="Unknown assertion key.*zero_error"):
        evaluate_assertions({"zero_error": True}, before_state=st, after_state=st)

    with pytest.raises(ValueError, match="Unknown assertion key.*hp_min"):
        evaluate_assertions({"player": {"hp_min": 10}}, before_state=st, after_state=st)

    with pytest.raises(ValueError, match="Unknown assertion key.*hp_lt"):
        evaluate_assertions({"enemies": [{"index": 0, "hp_lt": 10}]}, before_state=st, after_state=st)

    with pytest.raises(ValueError, match="Unknown assertion key.*bogus_field"):
        load_scenario_suite(
            {
                "suite_name": "bad_assert",
                "character": "IRONCLAD",
                "cases": [
                    {
                        "name": "c1",
                        "assert": {"combat": {"bogus_field": 1}},
                    }
                ],
            }
        )


async def test_scenario_runner_isolation_console_failure_unreachable_logs_and_timescale_restore() -> None:
    calls: dict[str, Any] = {
        "start_run": [],
        "timescales": [],
        "fail_logs_on_case": False,
        "case_counter": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        path = request.url.path

        if path == "/state":
            st = _make_state(screen="combat", in_combat=True)
            st["timescale"] = 1.0
            return httpx.Response(200, json={"ok": True, "data": st, "state_version": 1, "error": None})

        if path == "/events":
            return httpx.Response(200, json={"ok": True, "data": {"entries": [], "latest_seq": 0}, "state_version": 1, "error": None})

        if path == "/logs":
            if calls["fail_logs_on_case"]:
                return httpx.Response(503, json={"ok": False, "data": None, "state_version": 1, "error": {"code": "BRIDGE_UNREACHABLE", "message": "bridge crashed"}})
            return httpx.Response(200, json={"ok": True, "data": {"entries": [], "latest_seq": 0}, "state_version": 1, "error": None})

        if path == "/perf":
            return httpx.Response(200, json={"ok": True, "data": {"orphan_node_count": 0}, "state_version": 1, "error": None})

        if path == "/debug/helper":
            h = body["helper"]
            p = body.get("params") or {}
            if h == "set_timescale":
                calls["timescales"].append(float(p["scale"]))
            return httpx.Response(200, json={"ok": True, "data": {"helper": h}, "state_version": 2, "error": None})

        if path == "/debug/console":
            cmd = body["command"]
            ok_cmd = "bad_cmd" not in cmd
            return httpx.Response(
                200,
                json={"ok": True, "data": {"command": cmd, "success": ok_cmd, "output": "ok" if ok_cmd else "unknown command"}, "state_version": 2, "error": None},
            )

        if path == "/act":
            if body.get("action") == "start_run":
                calls["start_run"].append(body.get("params"))
            return httpx.Response(200, json={"ok": True, "data": {"results": [{"ok": True}], "settled": True}, "state_version": 3, "error": None})

        return httpx.Response(404, json={"ok": False, "error": {"code": "NOT_FOUND", "message": path}})

    suite = {
        "suite_name": "isolation_and_guards",
        "character": "IRONCLAD",
        "seed": "ISO01",
        "timescale": 4.0,
        "cases": [
            {
                "name": "dirty_relic_case",
                "setup": {"encounter": "ENCOUNTER.BOWLBUGS_WEAK", "spawn_relics": ["RELIC.VAJRA"]},
                "steps": [],
                "assert": {"zero_errors": True},
            },
            {
                "name": "after_dirty_must_reset_run",
                "setup": {"encounter": "ENCOUNTER.BOWLBUGS_WEAK"},
                "steps": [],
                "assert": {"zero_errors": True},
            },
            {
                "name": "different_character_must_reset_run",
                "setup": {"character": "DEFECT", "encounter": "ENCOUNTER.BOWLBUGS_WEAK"},
                "steps": [],
                "assert": {"zero_errors": True},
            },
            {
                "name": "setup_console_failure_fails_case",
                "setup": {"encounter": "ENCOUNTER.BOWLBUGS_WEAK", "console_commands": ["bad_cmd"]},
                "steps": [],
                "assert": {"zero_errors": True},
            },
            {
                "name": "step_console_failure_fails_case",
                "setup": {"encounter": "ENCOUNTER.BOWLBUGS_WEAK"},
                "steps": [{"action": "console", "command": "bad_cmd"}],
                "assert": {"zero_errors": True},
            },
        ],
    }

    client = BridgeClient("http://127.0.0.1:15526", transport=httpx.MockTransport(handler))
    try:
        res = await run_scenario_suite(client, suite)
        assert res["passed"] is False
        by_name = {c["name"]: c for c in res["cases"]}
        assert by_name["dirty_relic_case"]["passed"] is True
        assert by_name["after_dirty_must_reset_run"]["passed"] is True
        assert by_name["different_character_must_reset_run"]["passed"] is True
        assert by_name["setup_console_failure_fails_case"]["passed"] is False
        assert by_name["setup_console_failure_fails_case"]["setup_ok"] is False
        assert by_name["step_console_failure_fails_case"]["passed"] is False
        assert by_name["step_console_failure_fails_case"]["steps_ok"] is False

        # Case 1 (start), Case 2 (reset after dirty relic), Case 3 (reset for DEFECT), Case 4 (reset for IRONCLAD), Case 5 (reset after failed Case 4)
        assert len(calls["start_run"]) == 5
        assert calls["start_run"][2]["character_id"] == "DEFECT"
        # Timescale set to 4.0 at start and restored to 1.0 in finally!
        assert calls["timescales"][0] == 4.0
        assert calls["timescales"][-1] == 1.0

        # Unreachable /logs MUST fail zero_errors instead of silently passing with []
        calls["fail_logs_on_case"] = True
        res_unreach = await run_scenario_suite(
            client,
            {
                "suite_name": "logs_unreachable",
                "character": "IRONCLAD",
                "cases": [
                    {
                        "name": "logs_fail_case",
                        "setup": {"encounter": "ENCOUNTER.BOWLBUGS_WEAK"},
                        "steps": [],
                        "assert": {"zero_errors": True},
                    }
                ],
            },
        )
        assert res_unreach["passed"] is False
        assert res_unreach["cases"][0]["passed"] is False
        assert any(a["path"] == "zero_errors" and not a["passed"] for a in res_unreach["cases"][0]["assertions"])
    finally:
        await client.aclose()
