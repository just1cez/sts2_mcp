"""Tests for ServerConfig and ProcessManager (settings.save, godot.log, launch, build)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from sts2_mcp.config import ServerConfig
from sts2_mcp.process_manager import (
    ProcessManager,
    classify_log_line,
    parse_godot_log_text,
)


def _sample_settings() -> dict[str, Any]:
    return {
        "fullscreen": True,
        "language": "zhs",
        "mod_settings": {
            "mod_list": [
                {"id": "SampleLib", "is_enabled": True, "source": "steam_workshop"},
                {"id": "SampleMod", "is_enabled": False, "source": "mods_directory"},
            ],
            "mods_enabled": False,
        },
        "skip_intro_logo": False,
        "schema_version": 8,
    }


def test_resolve_settings_path_picks_newest_steam_profile(tmp_path: Path) -> None:
    appdata = tmp_path / "AppData"
    p1 = appdata / "steam" / "111" / "settings.save"
    p2 = appdata / "steam" / "222" / "settings.save"
    p1.parent.mkdir(parents=True)
    p2.parent.mkdir(parents=True)
    p1.write_text("{}", encoding="utf-8")
    p2.write_text("{}", encoding="utf-8")
    os.utime(p1, (1000, 1000))
    os.utime(p2, (2000, 2000))

    cfg = ServerConfig(appdata_dir=appdata, game_dir=tmp_path / "game")
    assert cfg.resolve_settings_path() == p2


def test_ensure_mod_enabled_adds_backs_up_and_is_idempotent(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.save"
    # Write with UTF-8 BOM to verify utf-8-sig handling
    settings_file.write_text("\ufeff" + json.dumps(_sample_settings(), indent=2), encoding="utf-8")

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game", settings_path_override=settings_file)
    mgr = ProcessManager(cfg)

    res = mgr.ensure_mod_enabled(
        mod_id="Sts2McpBridge",
        source="mods_directory",
        enabled=True,
        full_console=True,
        skip_intro_logo=True,
        fullscreen=False,
        backup=True,
    )
    assert res["ok"] is True
    assert res["changed"] is True
    assert res["backup_path"] is not None
    assert Path(res["backup_path"]).is_file()
    assert res["mods_enabled"] is True
    assert res["mod_entry"] == {"id": "Sts2McpBridge", "is_enabled": True, "source": "mods_directory"}

    updated = json.loads(settings_file.read_text(encoding="utf-8"))
    assert updated["mod_settings"]["mods_enabled"] is True
    assert updated["full_console"] is True
    assert updated["skip_intro_logo"] is True
    assert updated["fullscreen"] is False
    assert updated["language"] == "zhs"
    ids = [m["id"] for m in updated["mod_settings"]["mod_list"]]
    assert "Sts2McpBridge" in ids

    # Second identical call should be a no-op with no extra backup
    res2 = mgr.ensure_mod_enabled(
        mod_id="Sts2McpBridge",
        source="mods_directory",
        enabled=True,
        full_console=True,
        skip_intro_logo=True,
        fullscreen=False,
        backup=True,
    )
    assert res2["ok"] is True
    assert res2["changed"] is False
    assert res2["backup_path"] is None


def test_ensure_mod_enabled_preserves_steam_workshop_source_when_omitted(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.save"
    settings_file.write_text(json.dumps(_sample_settings(), indent=2), encoding="utf-8")

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game", settings_path_override=settings_file)
    mgr = ProcessManager(cfg)

    # Enabling an already-enabled steam_workshop mod without passing source MUST preserve steam_workshop
    res = mgr.ensure_mod_enabled(mod_id="SampleLib", enabled=True)
    assert res["ok"] is True
    assert res["mod_entry"]["source"] == "steam_workshop"

    # Explicit source override still updates source when requested
    res2 = mgr.ensure_mod_enabled(mod_id="SampleLib", enabled=True, source="mods_directory")
    assert res2["ok"] is True
    assert res2["changed"] is True
    assert res2["mod_entry"]["source"] == "mods_directory"


def test_ensure_mod_enabled_updates_existing_disabled_mod(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.save"
    settings_file.write_text(json.dumps(_sample_settings(), indent=2), encoding="utf-8")

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game", settings_path_override=settings_file)
    mgr = ProcessManager(cfg)

    res = mgr.ensure_mod_enabled(mod_id="samplemod", enabled=True)
    assert res["ok"] is True
    assert res["changed"] is True
    assert res["mod_entry"]["is_enabled"] is True

    updated = json.loads(settings_file.read_text(encoding="utf-8"))
    sample = [m for m in updated["mod_settings"]["mod_list"] if m["id"] == "SampleMod"]
    assert len(sample) == 1
    assert sample[0]["is_enabled"] is True


def test_ensure_mod_enabled_handles_missing_and_corrupt_files(tmp_path: Path) -> None:
    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game", settings_path_override=tmp_path / "missing.save")
    mgr = ProcessManager(cfg)
    missing_res = mgr.ensure_mod_enabled(mod_id="Sts2McpBridge")
    assert missing_res["ok"] is False
    assert missing_res["error_code"] == "SETTINGS_NOT_FOUND"

    bad = tmp_path / "bad.save"
    bad.write_text("{not valid json", encoding="utf-8")
    bad_res = mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", settings_path=bad)
    assert bad_res["ok"] is False
    assert bad_res["error_code"] == "SETTINGS_PARSE_ERROR"


def test_parse_godot_log_groups_backtraces_and_filters() -> None:
    sample = """\
MegaDot v4.5.1.m.14.mono.custom_build - https://godotengine.org
[INFO] [Sentry.NET] Initialized: release=v0.111.1
WARNING: 'res://SampleMod/character_visual.tscn': invalid UID
   at: open (core/io/resource_format_binary.cpp:1109)
   GDScript backtrace (most recent call first):
       [0] _initialize (res://audit.gd:7)
[ERROR] Failed to execute card effect
   at SampleMod.Cards.IceBolt.OnPlay()
System.NullReferenceException: Object reference not set
   at SampleMod.Relics.FrozenPendant.AfterTurnStart()
[DEBUG] Verbose trace line
"""
    assert classify_log_line("[ERROR] Boom") == "error"
    assert classify_log_line("System.NullReferenceException: x") == "exception"
    assert classify_log_line("WARNING: bad uid") == "warn"

    parsed = parse_godot_log_text(sample)
    assert parsed["level_counts"]["info"] == 2
    assert parsed["level_counts"]["warn"] == 1
    assert parsed["level_counts"]["error"] == 1
    assert parsed["level_counts"]["exception"] == 1
    assert parsed["level_counts"]["debug"] == 1

    warn_entry = [e for e in parsed["entries"] if e["level"] == "warn"][0]
    assert len(warn_entry["details"]) == 3

    errors_only = parse_godot_log_text(sample, errors_only=True)
    assert errors_only["matched_entries"] == 2
    assert {e["level"] for e in errors_only["entries"]} == {"error", "exception"}

    filtered = parse_godot_log_text(sample, contains="FrozenPendant")
    assert filtered["matched_entries"] == 1
    assert filtered["entries"][0]["level"] == "exception"


def test_read_godot_log_reads_file_and_lists_rotated_logs(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    main_log = logs_dir / "godot.log"
    older_log = logs_dir / "godot2026-12-22T19.54.29.log"
    main_log.write_text("[INFO] boot ok\n[ERROR] mod crash\n", encoding="utf-8")
    older_log.write_text("[INFO] old boot\n", encoding="utf-8")

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game")
    mgr = ProcessManager(cfg)

    res = mgr.read_godot_log(errors_only=True, list_files=True)
    assert res["ok"] is True
    assert res["matched_entries"] == 1
    assert len(res["available_files"]) == 2

    res_old = mgr.read_godot_log(log_file=older_log.name)
    assert res_old["ok"] is True
    assert res_old["entries"][0]["message"] == "[INFO] old boot"


def test_launch_sets_sts2_env_vars_and_detaches_stdio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    exe = game_dir / "SlayTheSpire2.exe"
    exe.write_bytes(b"MZ")

    captured: dict[str, Any] = {}

    class _FakeProc:
        pid = 42424

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr("sts2_mcp.process_manager.find_game_processes", lambda: [])
    monkeypatch.setattr("sts2_mcp.process_manager.subprocess.Popen", _fake_popen)

    cfg = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata", bridge_port=15599)
    mgr = ProcessManager(cfg)

    res = mgr.launch(renderer="opengl", windowed=True, skip_intro=True, width=1600, height=900, extra_args=["--verbose"])
    assert res["ok"] is True
    assert res["pid"] == 42424
    assert res["renderer"] == "opengl3"

    assert captured["cmd"] == [
        str(exe),
        "--rendering-driver",
        "opengl3",
        "--windowed",
        "--resolution",
        "1600x900",
        "--verbose",
    ]
    kw = captured["kwargs"]
    assert kw["stdin"] == subprocess.DEVNULL
    assert kw["stdout"] == subprocess.DEVNULL
    assert kw["stderr"] == subprocess.DEVNULL
    assert kw["env"]["STS2_MCP_PORT"] == "15599"
    assert kw["env"]["SteamAppId"] == "2868840"
    assert kw["env"]["SteamGameId"] == "2868840"
    assert kw["env"]["STS2_DEV_WINDOWED"] == "1"
    assert kw["env"]["STS2_DEV_SKIP"] == "1"

    bad_renderer = mgr.launch(renderer="software")
    assert bad_renderer["ok"] is False
    assert bad_renderer["error_code"] == "INVALID_ARGUMENT"

    # Multi-instance launch with explicit alternate bridge_port overrides STS2_MCP_PORT even when one process exists
    monkeypatch.setattr("sts2_mcp.process_manager.find_game_processes", lambda: [{"pid": 1111, "name": "SlayTheSpire2.exe"}])
    res_alt = mgr.launch(bridge_port=15678)
    assert res_alt["ok"] is True
    assert res_alt["already_running"] is False
    assert res_alt["bridge_port"] == 15678
    assert captured["kwargs"]["env"]["STS2_MCP_PORT"] == "15678"


async def test_build_and_deploy_invokes_dotnet_and_parses_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    csproj = bridge_dir / "Sts2McpBridge.csproj"
    csproj.write_text("<Project />", encoding="utf-8")

    game_dir = tmp_path / "game"
    deployed_dir = game_dir / "mods" / "Sts2McpBridge"
    deployed_dir.mkdir(parents=True)
    (deployed_dir / "Sts2McpBridge.dll").write_bytes(b"dll")
    (deployed_dir / "Sts2McpBridge.json").write_text("{}", encoding="utf-8")

    seen_cmd: list[str] = []

    class _FakeAsyncProc:
        returncode = 0

        async def communicate(self):
            return (
                b"Build succeeded.\nProgram.cs(12,5): warning CS0168: unused var\n",
                b"",
            )

    async def _fake_exec(*cmd, **kwargs):
        seen_cmd.extend(cmd)
        return _FakeAsyncProc()

    monkeypatch.setattr("sts2_mcp.process_manager.asyncio.create_subprocess_exec", _fake_exec)

    cfg = ServerConfig(
        game_dir=game_dir,
        appdata_dir=tmp_path / "appdata",
        workspace_root=tmp_path,
        bridge_project_override=csproj,
    )
    mgr = ProcessManager(cfg)

    res = await mgr.build_and_deploy(target="bridge", configuration="Release", deploy=True)
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert "-p:DeployToGame=true" in seen_cmd
    assert f"-p:Sts2GameDir={game_dir}" in seen_cmd
    assert len(res["diagnostics"]) == 1
    assert res["warning_count"] == 1
    assert res["error_count"] == 0
    assert res["structured_diagnostics"][0]["file"] == "Program.cs"
    assert res["structured_diagnostics"][0]["line"] == 12
    assert res["structured_diagnostics"][0]["column"] == 5
    assert res["structured_diagnostics"][0]["code"] == "CS0168"
    assert len(res["deployed_files"]) == 2


async def test_build_and_deploy_custom_mod_to_deploy_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_proj_dir = tmp_path / "MyCharMod"
    out_dir = mod_proj_dir / "bin" / "Release" / "net9.0"
    out_dir.mkdir(parents=True)
    csproj = mod_proj_dir / "MyCharMod.csproj"
    csproj.write_text("<Project />", encoding="utf-8")
    (out_dir / "MyCharMod.dll").write_bytes(b"MODDLL")
    (mod_proj_dir / "MyCharMod.json").write_text('{"id":"MyCharMod"}', encoding="utf-8")

    deploy_target = tmp_path / "game" / "mods" / "MyCharMod"

    class _FakeAsyncProc:
        returncode = 0

        async def communicate(self):
            return (b"Build succeeded.\n", b"")

    async def _fake_exec(*cmd, **kwargs):
        return _FakeAsyncProc()

    monkeypatch.setattr("sts2_mcp.process_manager.asyncio.create_subprocess_exec", _fake_exec)

    cfg = ServerConfig(game_dir=tmp_path / "game", appdata_dir=tmp_path / "appdata", workspace_root=tmp_path)
    mgr = ProcessManager(cfg)
    res = await mgr.build_and_deploy(
        target="custom",
        project_path=str(csproj),
        deploy=True,
        deploy_dir=str(deploy_target),
    )
    assert res["ok"] is True
    assert (deploy_target / "MyCharMod.dll").is_file()
    assert (deploy_target / "MyCharMod.json").is_file()
    assert len(res["deployed_files"]) == 2


def test_server_config_env_overrides_and_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_dll = tmp_path / "custom" / "sts2.dll"
    custom_pck = tmp_path / "custom" / "SlayTheSpire2.pck"
    monkeypatch.setenv("STS2_DLL", str(custom_dll))
    monkeypatch.setenv("STS2_PCK", str(custom_pck))
    monkeypatch.setenv("STS2_APPDATA_DIR", "")
    monkeypatch.setenv("STS2_MCP_HTTP_TIMEOUT_S", "42.0")
    monkeypatch.delenv("STS2_MCP_SCREENSHOT_DIR", raising=False)

    # Implicit game_dir picks up STS2_DLL and STS2_PCK; empty STS2_APPDATA_DIR does not produce Path("")
    cfg_env = ServerConfig(workspace_root=tmp_path / "no_bridge_here")
    assert cfg_env.sts2_dll_path == custom_dll
    assert cfg_env.base_pck_path == custom_pck
    assert cfg_env.appdata_dir != Path("")
    assert cfg_env.appdata_dir.name == "SlayTheSpire2"
    assert cfg_env.http_timeout_s == 42.0
    assert cfg_env.screenshot_dir is not None and cfg_env.screenshot_dir.name == "sts2_mcp_screenshots"

    # Explicit game_dir is NOT silently overridden by ambient STS2_DLL / STS2_PCK; explicit http_timeout_s wins
    explicit_game = tmp_path / "explicit_game"
    cfg_explicit = ServerConfig(game_dir=explicit_game, http_timeout_s=7.5)
    assert cfg_explicit.sts2_dll_path == explicit_game / "data_sts2_windows_x86_64" / "sts2.dll"
    assert cfg_explicit.base_pck_path == explicit_game / "SlayTheSpire2.pck"
    assert cfg_explicit.http_timeout_s == 7.5


def test_launch_validates_args_unsets_dev_env_and_handles_popen_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "SlayTheSpire2.exe").write_bytes(b"MZ")

    monkeypatch.setenv("STS2_DEV_WINDOWED", "1")
    monkeypatch.setenv("STS2_DEV_SKIP", "1")
    monkeypatch.setattr("sts2_mcp.process_manager.find_game_processes", lambda: [])

    captured_env: dict[str, str] = {}

    class _FakeProc:
        pid = 9001

    def _fake_popen(cmd, **kwargs):
        captured_env.clear()
        captured_env.update(kwargs["env"])
        return _FakeProc()

    monkeypatch.setattr("sts2_mcp.process_manager.subprocess.Popen", _fake_popen)
    cfg = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata")
    mgr = ProcessManager(cfg)

    assert mgr.launch(bridge_port=80)["error_code"] == "INVALID_ARGUMENT"
    assert mgr.launch(width=0, height=720)["error_code"] == "INVALID_ARGUMENT"

    res = mgr.launch(windowed=False, skip_intro=False)
    assert res["ok"] is True
    assert "STS2_DEV_WINDOWED" not in captured_env
    assert "STS2_DEV_SKIP" not in captured_env

    def _raise_oserror(*args, **kwargs):
        raise OSError("access denied")

    monkeypatch.setattr("sts2_mcp.process_manager.subprocess.Popen", _raise_oserror)
    err_res = mgr.launch()
    assert err_res["ok"] is False
    assert err_res["error_code"] == "LAUNCH_FAILED"


async def test_build_and_deploy_bridge_via_project_path_and_custom_no_tfm_default_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_cmds: list[list[str]] = []

    class _FakeAsyncProc:
        returncode = 0

        async def communicate(self):
            return (b"Build succeeded.\n", b"")

    async def _fake_exec(*cmd, **kwargs):
        seen_cmds.append(list(cmd))
        return _FakeAsyncProc()

    monkeypatch.setattr("sts2_mcp.process_manager.asyncio.create_subprocess_exec", _fake_exec)

    game_dir = tmp_path / "game"
    cfg = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata", workspace_root=tmp_path)
    mgr = ProcessManager(cfg)

    # 1. Passing Sts2McpBridge.csproj via project_path still sets is_bridge=True MSBuild props
    bridge_csproj = tmp_path / "custom_bridge" / "Sts2McpBridge.csproj"
    bridge_csproj.parent.mkdir(parents=True)
    bridge_csproj.write_text("<Project />", encoding="utf-8")
    r_bridge = await mgr.build_and_deploy(target="custom", project_path=str(bridge_csproj), deploy=True)
    assert r_bridge["ok"] is True
    assert "-p:DeployToGame=true" in seen_cmds[-1]
    assert f"-p:Sts2GameDir={game_dir}" in seen_cmds[-1]

    # 2. Custom mod with AppendTargetFrameworkToOutputPath=false (bin/Release/<Mod>.dll) and no deploy_dir/mod_id
    mod_dir = tmp_path / "NoTfmMod"
    bin_rel = mod_dir / "bin" / "Release"
    bin_rel.mkdir(parents=True)
    mod_csproj = mod_dir / "NoTfmMod.csproj"
    mod_csproj.write_text("<Project />", encoding="utf-8")
    (bin_rel / "NoTfmMod.dll").write_bytes(b"DLL")
    (mod_dir / "NoTfmMod.json").write_text('{"id":"NoTfmMod"}', encoding="utf-8")

    r_mod = await mgr.build_and_deploy(target="custom", project_path=str(mod_csproj), deploy=True)
    assert r_mod["ok"] is True
    default_dest = game_dir / "mods" / "NoTfmMod"
    assert (default_dest / "NoTfmMod.dll").is_file()
    assert (default_dest / "NoTfmMod.json").is_file()


def test_ensure_mod_enabled_catches_oserror_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings_file = tmp_path / "settings.save"
    settings_file.write_text('{"mod_settings": {"mods_enabled": false, "mod_list": []}}', encoding="utf-8")

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game", settings_path_override=settings_file)
    mgr = ProcessManager(cfg)

    def _boom(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr("sts2_mcp.process_manager.shutil.copy2", _boom)
    res = mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", backup=True)
    assert res["ok"] is False
    assert res["error_code"] == "SETTINGS_IO_ERROR"


def test_ensure_mod_enabled_strict_id_source_pair_and_enabled_false_no_global_force(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.save"
    settings_file.write_text(
        json.dumps(
            {
                "mod_settings": {
                    "mods_enabled": False,
                    "mod_list": [
                        {"id": "DualMod", "is_enabled": True, "source": "steam_workshop"},
                        {"id": "DualMod", "is_enabled": True, "source": "mods_directory"},
                    ],
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game", settings_path_override=settings_file)
    mgr = ProcessManager(cfg)

    # Disabling only mods_directory entry preserves steam_workshop entry AND does NOT force mods_enabled=True
    r_dis = mgr.ensure_mod_enabled(mod_id="DualMod", source="mods_directory", enabled=False)
    assert r_dis["ok"] is True
    assert r_dis["changed"] is True
    assert r_dis["mods_enabled"] is False
    saved = json.loads(settings_file.read_text(encoding="utf-8"))
    assert saved["mod_settings"]["mods_enabled"] is False
    by_src = {m["source"]: m["is_enabled"] for m in saved["mod_settings"]["mod_list"]}
    assert by_src == {"steam_workshop": True, "mods_directory": False}

    # Disabling steam_workshop entry independently leaves mods_directory untouched
    r_dis_ws = mgr.ensure_mod_enabled(mod_id="DualMod", source="steam_workshop", enabled=False)
    assert r_dis_ws["ok"] is True
    assert r_dis_ws["mods_enabled"] is False
    saved2 = json.loads(settings_file.read_text(encoding="utf-8"))
    by_src2 = {m["source"]: m["is_enabled"] for m in saved2["mod_settings"]["mod_list"]}
    assert by_src2 == {"steam_workshop": False, "mods_directory": False}

    # Enabling a new source for an existing mod id appends a separate entry instead of mutating other sources
    r_new_src = mgr.ensure_mod_enabled(mod_id="SampleOnly", source="steam_workshop", enabled=False)
    assert r_new_src["ok"] is True
    assert r_new_src["mods_enabled"] is False
    r_other_src = mgr.ensure_mod_enabled(mod_id="SampleOnly", source="mods_directory", enabled=True)
    assert r_other_src["ok"] is True
    assert r_other_src["mods_enabled"] is True
    saved3 = json.loads(settings_file.read_text(encoding="utf-8"))
    sample_entries = [m for m in saved3["mod_settings"]["mod_list"] if m["id"] == "SampleOnly"]
    assert len(sample_entries) == 2
    assert {(m["source"], m["is_enabled"]) for m in sample_entries} == {
        ("steam_workshop", False),
        ("mods_directory", True),
    }


def test_read_godot_log_rejects_traversal_and_outside_paths(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    good_log = logs_dir / "godot.log"
    good_log.write_text("[INFO] ok\n", encoding="utf-8")
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP SECRET\n", encoding="utf-8")

    cfg = ServerConfig(appdata_dir=tmp_path, game_dir=tmp_path / "game")
    mgr = ProcessManager(cfg)

    # Valid filename & valid absolute path inside logs_dir succeed
    assert mgr.read_godot_log(log_file="godot.log")["ok"] is True
    assert mgr.read_godot_log(log_file=str(good_log))["ok"] is True

    # Parent traversal rejected
    r_trav = mgr.read_godot_log(log_file="../secret.txt")
    assert r_trav["ok"] is False
    assert r_trav["error_code"] == "FORBIDDEN"

    # Absolute path outside logs_dir rejected
    r_abs = mgr.read_godot_log(log_file=str(outside_secret))
    assert r_abs["ok"] is False
    assert r_abs["error_code"] == "FORBIDDEN"

    # NUL byte rejected
    r_nul = mgr.read_godot_log(log_file="godot.log\x00.txt")
    assert r_nul["ok"] is False
    assert r_nul["error_code"] == "INVALID_ARGUMENT"


async def test_multi_instance_launch_and_stop_port_targeting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "SlayTheSpire2.exe").write_bytes(b"MZ")

    launched_ports: list[str] = []

    class _FakeProc:
        pid = 7777

    def _fake_popen(cmd, **kwargs):
        launched_ports.append(kwargs["env"]["STS2_MCP_PORT"])
        return _FakeProc()

    monkeypatch.setattr("sts2_mcp.process_manager.subprocess.Popen", _fake_popen)
    monkeypatch.setattr(
        "sts2_mcp.process_manager.find_game_processes",
        lambda: [{"pid": 1111, "name": "SlayTheSpire2.exe"}, {"pid": 2222, "name": "SlayTheSpire2.exe"}],
    )

    live_bridges: dict[int, dict[str, Any]] = {
        15526: {"ready": True, "pid": 1111, "screen": "main_menu"},
    }
    monkeypatch.setattr(
        "sts2_mcp.process_manager._probe_bridge_health",
        lambda port, timeout_s=1.0: live_bridges.get(int(port)),
    )

    # 1. Player 2 configured with STS2_MCP_PORT=15527 can launch while Player 1 is running on 15526!
    cfg_p2 = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata", bridge_port=15527)
    mgr_p2 = ProcessManager(cfg_p2)
    r_launch_p2 = mgr_p2.launch()
    assert r_launch_p2["ok"] is True
    assert r_launch_p2["already_running"] is False
    assert r_launch_p2["bridge_port"] == 15527
    assert launched_ports == ["15527"]

    # 2. Launching on a port whose bridge IS already live returns already_running with THAT bridge's pid (even if allow_multiple=True)
    r_dup_p1 = mgr_p2.launch(bridge_port=15526, allow_multiple=True)
    assert r_dup_p1["ok"] is True
    assert r_dup_p1["already_running"] is True
    assert r_dup_p1["pid"] == 1111
    assert len(launched_ports) == 1  # did not spawn duplicate!

    # 3. Stop targeting port 15527 when 15527 has NO responding bridge does NOT kill Player 1 (PID 1111)
    killed_pids: list[int] = []
    running_pids: set[int] = {1111, 2222}

    async def _fake_terminate(self, target_pid: int, *, force: bool) -> None:
        killed_pids.append(target_pid)
        running_pids.discard(target_pid)

    monkeypatch.setattr(ProcessManager, "_terminate_pid", _fake_terminate)
    monkeypatch.setattr("sts2_mcp.process_manager.is_pid_running", lambda pid: pid in running_pids)

    r_stop_p2_empty = await mgr_p2.stop()
    assert r_stop_p2_empty["ok"] is True
    assert r_stop_p2_empty["stopped_pids"] == []
    assert killed_pids == []

    # 4. Stop targeting port 15527 when P2 IS live kills ONLY P2 (PID 2222), preserving P1 (PID 1111)!
    live_bridges[15527] = {"ready": True, "pid": 2222, "screen": "coop_lobby"}
    r_stop_p2_live = await mgr_p2.stop()
    assert r_stop_p2_live["ok"] is True
    assert r_stop_p2_live["stopped_pids"] == [2222]
    assert killed_pids == [2222]
    assert 1111 in running_pids

    # 5. Stop on default port 15526 when 15526 is live kills ONLY PID 1111
    cfg_p1 = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata", bridge_port=15526)
    mgr_p1 = ProcessManager(cfg_p1)
    r_stop_p1 = await mgr_p1.stop()
    assert r_stop_p1["ok"] is True
    assert r_stop_p1["stopped_pids"] == [1111]
    assert killed_pids == [2222, 1111]


async def test_deploy_built_files_and_build_and_deploy_handle_dll_lock_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_dir = tmp_path / "LockedMod"
    bin_rel = mod_dir / "bin" / "Release" / "net9.0"
    bin_rel.mkdir(parents=True)
    csproj = mod_dir / "LockedMod.csproj"
    csproj.write_text("<Project />", encoding="utf-8")
    (bin_rel / "LockedMod.dll").write_bytes(b"MODDLL")
    (mod_dir / "LockedMod.json").write_text('{"id":"LockedMod"}', encoding="utf-8")

    cfg = ServerConfig(game_dir=tmp_path / "game", appdata_dir=tmp_path / "appdata", workspace_root=tmp_path)
    mgr = ProcessManager(cfg)

    def _raise_lock(*args, **kwargs):
        raise PermissionError("WinError 32: file in use by SlayTheSpire2.exe")

    monkeypatch.setattr("sts2_mcp.process_manager.shutil.copy2", _raise_lock)
    res_lock = mgr.deploy_built_files(target="custom", project_path=csproj)
    assert res_lock["ok"] is False
    assert res_lock["error_code"] == "DEPLOY_IO_ERROR"

    def _raise_samefile(*args, **kwargs):
        raise shutil.SameFileError("same file")

    monkeypatch.setattr("sts2_mcp.process_manager.shutil.copy2", _raise_samefile)
    res_same = mgr.deploy_built_files(target="custom", project_path=csproj)
    assert res_same["ok"] is False
    assert res_same["error_code"] == "DEPLOY_IO_ERROR"

    # build_and_deploy(deploy=False) collects built_files without touching mods/
    class _FakeAsyncProc:
        returncode = 0

        async def communicate(self):
            return (b"Build succeeded.\n", b"")

    async def _fake_exec(*cmd, **kwargs):
        return _FakeAsyncProc()

    monkeypatch.setattr("sts2_mcp.process_manager.asyncio.create_subprocess_exec", _fake_exec)
    res_no_deploy = await mgr.build_and_deploy(target="custom", project_path=str(csproj), deploy=False)
    assert res_no_deploy["ok"] is True
    assert res_no_deploy["deployed_files"] == []
    assert any(p.endswith("LockedMod.dll") for p in res_no_deploy["built_files"])


def test_inspector_exe_path_resolves_cross_platform_binary_names(tmp_path: Path) -> None:
    unix_bin = tmp_path / "tools" / "Sts2Inspector" / "bin" / "Release" / "net9.0" / "Sts2Inspector"
    unix_bin.parent.mkdir(parents=True)
    unix_bin.write_bytes(b"\x7fELF")

    cfg = ServerConfig(game_dir=tmp_path / "game", workspace_root=tmp_path)
    assert cfg.inspector_exe_path == unix_bin

    win_exe = unix_bin.with_name("Sts2Inspector.exe")
    win_exe.write_bytes(b"MZ")
    assert cfg.inspector_exe_path.name in {"Sts2Inspector.exe", "Sts2Inspector"}
