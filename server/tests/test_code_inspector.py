"""Tests for offline CodeInspector wrapper around tools/Sts2Inspector."""

from __future__ import annotations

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
