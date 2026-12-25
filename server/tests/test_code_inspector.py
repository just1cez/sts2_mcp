"""Tests for offline CodeInspector wrapper around tools/Sts2Inspector."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sts2_mcp.code_inspector import CodeInspector
from sts2_mcp.config import ServerConfig


async def test_code_inspector_real_sts2_dll_find_members_decompile() -> None:
    cfg = ServerConfig()
    if not cfg.inspector_exe_path.is_file() or not cfg.sts2_dll_path.is_file():
        pytest.skip("Sts2Inspector.exe or sts2.dll not available in this environment")

    inspector = CodeInspector(cfg)

    r_find = await inspector.inspect(mode="find", query="OrbQueue", target="sts2")
    assert r_find["ok"] is True
    orb_queue_lines = [line.strip() for line in r_find["output"].splitlines() if line.strip().endswith(".OrbQueue")]
    assert orb_queue_lines, f"OrbQueue type not found in output:\n{r_find['output']}"
    orb_queue_type = orb_queue_lines[0]

    r_members = await inspector.inspect(mode="members", query=orb_queue_type, target="sts2")
    assert r_members["ok"] is True
    assert "Capacity" in r_members["output"] and "Orbs" in r_members["output"]

    r_decompile = await inspector.inspect(
        mode="decompile",
        query="MegaCrit.Sts2.Core.Platform.Steam.SteamInitializer",
        target="sts2",
        max_chars=4000,
    )
    assert r_decompile["ok"] is True
    assert "2868840" in r_decompile["output"]

    # Also verify resolving a mod DLL by name (Sts2McpBridge built in workspace or deployed in mods/)
    if inspector.resolve_target_dll("Sts2McpBridge") is not None:
        r_mod = await inspector.inspect(mode="find", query="ModEntry", target="Sts2McpBridge")
        assert r_mod["ok"] is True
        assert "ModEntry" in r_mod["output"]

        r_api = await inspector.inspect(mode="api_check", target="Sts2McpBridge")
        assert r_api["ok"] is True
        assert r_api["compatible"] is True
        assert r_api["report"]["checked_refs_count"] > 100

    # Verify real v0.3.0 callgraph on sts2.dll
    r_cg = await inspector.inspect(
        mode="callgraph",
        query="MegaCrit.Sts2.Core.Combat.CombatManager::SetUpCombat",
        target="sts2",
        direction="both",
        depth=1,
        max_results=30,
    )
    assert r_cg["ok"] is True
    assert "SetUpCombat" in r_cg["output"]

    # Verify real v0.3.0 PCK asset modes on SlayTheSpire2.pck (if installed)
    if cfg.base_pck_path.is_file():
        r_list = await inspector.inspect_assets(mode="list", query="localization/eng", target="sts2", max_results=20)
        assert r_list["ok"] is True
        assert ".json" in r_list["output"]

        r_loc = await inspector.inspect_assets(mode="localization", query="STRIKE", target="sts2", lang="eng", max_results=20)
        assert r_loc["ok"] is True
        assert "STRIKE" in r_loc["output"].upper()

        r_chk = await inspector.inspect_assets(mode="check_loc", query="localization/eng/cards.json", target="sts2", lang="eng", max_results=2)
        assert r_chk["ok"] is True
        assert r_chk["checked_files"] >= 1
        assert r_chk["checked_keys"] > 50


async def test_code_inspector_validation_and_missing_target(tmp_path: Path) -> None:
    cfg = ServerConfig(game_dir=tmp_path / "no_game")
    inspector = CodeInspector(cfg)

    r_bad_mode = await inspector.inspect(mode="bogus", query="Foo")
    assert r_bad_mode["ok"] is False
    assert r_bad_mode["error_code"] == "INVALID_ARGUMENT"

    r_empty = await inspector.inspect(mode="find", query="   ")
    assert r_empty["ok"] is False
    assert r_empty["error_code"] == "INVALID_ARGUMENT"

    r_missing = await inspector.inspect(mode="find", query="Foo", target="NonExistentModXYZ")
    assert r_missing["ok"] is False
    assert r_missing["error_code"] in {"TARGET_DLL_NOT_FOUND", "INSPECTOR_NOT_FOUND"}


def test_resolve_target_dll_finds_bridge_without_tfm_dir(tmp_path: Path) -> None:
    bridge_dll = tmp_path / "bridge" / "bin" / "Release" / "Sts2McpBridge.dll"
    bridge_dll.parent.mkdir(parents=True)
    bridge_dll.write_bytes(b"BRIDGE")

    cfg = ServerConfig(game_dir=tmp_path / "empty_game", workspace_root=tmp_path)
    inspector = CodeInspector(cfg)
    assert inspector.resolve_target_dll("Sts2McpBridge") == bridge_dll


async def test_code_inspector_callgraph_api_check_and_pck_assets_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    (game_dir / "data_sts2_windows_x86_64").mkdir(parents=True)
    sts2_dll = game_dir / "data_sts2_windows_x86_64" / "sts2.dll"
    sts2_dll.write_bytes(b"STS2")
    base_pck = game_dir / "SlayTheSpire2.pck"
    base_pck.write_bytes(b"GDPC")
    mod_dir = game_dir / "mods" / "SampleMod"
    mod_dir.mkdir(parents=True)
    (mod_dir / "SampleMod.dll").write_bytes(b"MOD")
    (mod_dir / "SampleMod.pck").write_bytes(b"GDPC")
    exe = tmp_path / "Sts2Inspector.exe"
    exe.write_bytes(b"MZ")

    seen_cmds: list[list[str]] = []

    async def _fake_run(self, cmd: list[str], *, timeout_s: float = 30.0):
        seen_cmds.append(cmd)
        if "api-check" in cmd:
            return (0, '{"compatible": true, "checked_refs_count": 42, "missing_types": [], "missing_members": [], "broken_harmony_patches": []}', "", 12)
        if "callgraph" in cmd:
            return (0, "Callers:\n- CombatManager::PlayCard\nCallees:\n- CreatureCmd::Damage", "", 8)
        if "pck-list" in cmd:
            return (0, "res://localization/eng/cards.json  1204\nres://localization/eng/bad.json  99", "", 5)
        if "pck-read" in cmd:
            if "bad.json" in " ".join(cmd):
                return (0, '{"CARD.BAD.title": "Broken {Damage", "CARD.EMPTY.desc": ""}', "", 3)
            return (0, '{"CARD.STRIKE.title": "Strike", "CARD.STRIKE.desc": "Deal {Damage:diff()} damage."}', "", 3)
        if "pck-loc" in cmd:
            return (0, "res://localization/eng/cards.json :: CARD.STRIKE.title = Strike", "", 4)
        return (0, "OK", "", 2)

    monkeypatch.setattr(CodeInspector, "_run_exe", _fake_run)

    cfg = ServerConfig(game_dir=game_dir, inspector_exe_override=exe)
    inspector = CodeInspector(cfg)

    r_api = await inspector.inspect(mode="api_check", target="SampleMod")
    assert r_api["ok"] is True
    assert r_api["compatible"] is True
    assert r_api["report"]["checked_refs_count"] == 42

    r_cg = await inspector.inspect(mode="callgraph", query="CardModel::OnPlay", direction="callees", depth=3, max_results=50)
    assert r_cg["ok"] is True
    assert "CreatureCmd::Damage" in r_cg["output"]

    r_batch = await inspector.inspect(mode="members", queries=["CombatManager", "RunManager"])
    assert r_batch["ok"] is True
    assert "CombatManager" in seen_cmds[-1] and "RunManager" in seen_cmds[-1]

    r_loc = await inspector.inspect_assets(mode="localization", query="Strike", target="sts2", lang="eng")
    assert r_loc["ok"] is True
    assert "CARD.STRIKE.title" in r_loc["output"]

    r_chk = await inspector.inspect_assets(mode="check_loc", target="SampleMod", lang="eng")
    assert r_chk["ok"] is True
    assert r_chk["healthy"] is False
    issue_types = {i["issue_type"] for i in r_chk["issues"]}
    assert issue_types == {"format_error", "empty_text"}


async def test_check_loc_json_list_filtering_and_truncation_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True)
    (game_dir / "SlayTheSpire2.pck").write_bytes(b"GDPC")
    exe = tmp_path / "Sts2Inspector.exe"
    exe.write_bytes(b"MZ")

    seen_cmds: list[list[str]] = []

    async def _fake_run(self, cmd: list[str], *, timeout_s: float = 30.0):
        seen_cmds.append(cmd)
        if "pck-list" in cmd:
            payload = {
                "entries": [
                    {"path": "res://localization/eng/readme.txt", "size": 50, "encrypted": False},
                    {"path": "res://localization/eng/notes.md", "size": 50, "encrypted": False},
                    {"path": "res://localization/eng/big file.json", "size": 999999, "encrypted": False},
                    {"path": "res://localization/eng/cards.json", "size": 200, "encrypted": False},
                    {"path": "res://localization/eng/relics.json", "size": 200, "encrypted": False},
                ]
            }
            return (0, json.dumps(payload), "", 5)
        if "pck-read" in cmd:
            if "res://localization/eng/big file.json" in cmd:
                return (0, '{"A": "partial"\n... [truncated; entry size=999999 bytes, cap=500000 chars]\n', "", 4)
            return (0, '{"CARD.OK.title": "OK"}', "", 3)
        return (0, "", "", 1)

    monkeypatch.setattr(CodeInspector, "_run_exe", _fake_run)
    cfg = ServerConfig(game_dir=game_dir, inspector_exe_override=exe)
    inspector = CodeInspector(cfg)

    # max_results=2 should skip non-json files FIRST and check the first 2 .json files (even with spaces in path)
    res = await inspector.inspect_assets(mode="check_loc", target="sts2", lang="*", max_results=2)
    assert res["ok"] is True
    assert res["checked_files"] == 2
    assert res["checked_keys"] == 1
    assert res["issue_count"] == 1
    assert res["issues"][0]["issue_type"] == "file_too_large"
    assert res["issues"][0]["file"] == "res://localization/eng/big file.json"

    list_cmd = seen_cmds[0]
    assert "localization/" in list_cmd
    assert "--max" in list_cmd and "10000" in list_cmd and "--json" in list_cmd
    read_cmds = [c for c in seen_cmds if "pck-read" in c]
    assert len(read_cmds) == 2
    assert all("500000" in c for c in read_cmds)


async def test_batch_callgraph_single_invocation_and_api_check_clamps_max_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    (game_dir / "data_sts2_windows_x86_64").mkdir(parents=True)
    (game_dir / "data_sts2_windows_x86_64" / "sts2.dll").write_bytes(b"STS2")
    mod_dir = game_dir / "mods" / "SampleMod"
    mod_dir.mkdir(parents=True)
    (mod_dir / "SampleMod.dll").write_bytes(b"MOD")
    exe = tmp_path / "Sts2Inspector.exe"
    exe.write_bytes(b"MZ")

    seen_cmds: list[list[str]] = []

    async def _fake_run(self, cmd: list[str], *, timeout_s: float = 30.0):
        seen_cmds.append(cmd)
        if "callgraph" in cmd:
            return (0, "Roots (2): A::One, B::Two", "", 6)
        if "api-check" in cmd:
            return (0, '{"compatible": true, "pad": "' + ("x" * 2500) + '"}', "", 4)
        return (0, "OK", "", 1)

    monkeypatch.setattr(CodeInspector, "_run_exe", _fake_run)
    cfg = ServerConfig(game_dir=game_dir, inspector_exe_override=exe)
    inspector = CodeInspector(cfg)

    r_cg = await inspector.inspect(
        mode="callgraph",
        queries=["TypeA::One", "TypeB::Two"],
        direction="INVALID_DIR",
        depth=2,
        max_results=50,
    )
    assert r_cg["ok"] is True
    assert len(seen_cmds) == 1
    cg_cmd = seen_cmds[0]
    assert "TypeA::One" in cg_cmd and "TypeB::Two" in cg_cmd
    dir_idx = cg_cmd.index("--direction")
    assert cg_cmd[dir_idx + 1] == "both"

    r_api = await inspector.inspect(mode="api_check", target="SampleMod", max_chars=10)
    assert r_api["ok"] is True
    assert r_api["compatible"] is True
    # Clamped minimum is 1000 chars, not 10
    assert r_api["truncated"] is True
    assert len(r_api["output"]) >= 1000
