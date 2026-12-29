"""Unit tests for sts2-mcp doctor, setup/install-bridge, init-config, and CLI argument parsing."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from sts2_mcp import __version__
from sts2_mcp.cli import main, parse_args
from sts2_mcp.config import ServerConfig, discover_workshop_bridge_dirs
from sts2_mcp.doctor import (
    MAX_BRIDGE_DOWNLOAD_BYTES,
    format_doctor_report,
    format_setup_report,
    generate_client_config,
    install_bridge,
    run_doctor,
)


def test_cli_parse_args_supports_serve_doctor_and_init_config() -> None:
    ns_default = parse_args([])
    assert ns_default.command == "serve"
    assert ns_default.transport == "stdio"

    ns_http = parse_args(["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "8123", "--log-level", "DEBUG"])
    assert ns_http.command == "serve"
    assert ns_http.transport == "streamable-http"
    assert ns_http.port == 8123

    ns_doc = parse_args(["doctor", "--json", "--bridge-url", "http://127.0.0.1:15599"])
    assert ns_doc.command == "doctor"
    assert ns_doc.as_json is True
    assert ns_doc.bridge_url == "http://127.0.0.1:15599"

    ns_init = parse_args(["init-config", "--client", "vscode", "--transport", "streamable-http", "--port", "9001"])
    assert ns_init.command == "init-config"
    assert ns_init.client == "vscode"
    assert ns_init.transport == "streamable-http"
    assert ns_init.port == 9001


def test_run_doctor_passes_on_valid_temp_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sts2_mcp.config._candidate_steam_roots", lambda: [])
    monkeypatch.delenv("STS2_WORKSHOP_DIR", raising=False)
    game_dir = tmp_path / "game"
    (game_dir / "data_sts2_windows_x86_64").mkdir(parents=True)
    (game_dir / "SlayTheSpire2.exe").write_bytes(b"MZ")
    (game_dir / "SlayTheSpire2.pck").write_bytes(b"GDPC")
    (game_dir / "data_sts2_windows_x86_64" / "sts2.dll").write_bytes(b"DLL")

    mod_dir = game_dir / "mods" / "Sts2McpBridge"
    mod_dir.mkdir(parents=True)
    (mod_dir / "Sts2McpBridge.dll").write_bytes(b"BRIDGE")
    (mod_dir / "Sts2McpBridge.json").write_text(f'{{"id":"Sts2McpBridge","version":"{__version__}"}}', encoding="utf-8")

    inspector_exe = tmp_path / "Sts2Inspector.exe"
    inspector_exe.write_bytes(b"MZ")

    settings_file = tmp_path / "appdata" / "steam" / "1000" / "settings.save"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(
        json.dumps({"mod_settings": {"mods_enabled": True, "mod_list": [{"id": "Sts2McpBridge", "is_enabled": True}]}}),
        encoding="utf-8",
    )

    cfg = ServerConfig(
        bridge_url="http://127.0.0.1:19997",
        game_dir=game_dir,
        appdata_dir=tmp_path / "appdata",
        inspector_exe_override=inspector_exe,
    )
    report = run_doctor(cfg)
    assert report["ok"] is True
    assert report["summary"]["fail"] == 0
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["python_env"]["status"] == "pass"
    assert by_id["game_dir"]["status"] == "pass"
    assert by_id["bridge_mod"]["status"] == "pass"
    assert by_id["inspector_exe"]["status"] == "pass"
    assert by_id["settings_save"]["status"] == "pass"
    assert by_id["bridge_http"]["status"] == "warn"

    text = format_doctor_report(report)
    assert "sts2-mcp doctor" in text
    assert "[PASS]" in text


def test_run_doctor_flags_missing_game_and_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sts2_mcp.config._candidate_steam_roots", lambda: [])
    monkeypatch.delenv("STS2_WORKSHOP_DIR", raising=False)
    cfg = ServerConfig(
        bridge_url="http://127.0.0.1:19996",
        game_dir=tmp_path / "missing_game",
        appdata_dir=tmp_path / "missing_appdata",
        inspector_exe_override=tmp_path / "missing_inspector.exe",
    )
    report = run_doctor(cfg)
    assert report["ok"] is False
    assert report["summary"]["fail"] >= 2


@pytest.mark.parametrize("client", ["claude-desktop", "claude-code", "cursor", "vscode", "antigravity"])
def test_generate_client_config_for_all_clients(client: str) -> None:
    cfg = ServerConfig(bridge_port=15530)

    stdio = generate_client_config(client=client, transport="stdio", config=cfg)
    assert stdio["transport"] == "stdio"
    root_key = "servers" if client == "vscode" else "mcpServers"
    entry = stdio["config"][root_key]["sts2-mcp"]
    assert "command" in entry
    assert entry["env"]["STS2_MCP_PORT"] == "15530"

    http = generate_client_config(client=client, transport="streamable-http", config=cfg, host="127.0.0.1", port=8899)
    assert http["config"][root_key]["sts2-mcp"]["url"] == "http://127.0.0.1:8899/mcp"
    assert "  " not in http["start_server_command"]


def test_cli_parse_args_handles_bad_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STS2_MCP_SERVER_PORT", "not_a_number")
    monkeypatch.setenv("STS2_MCP_LOG_LEVEL", "warn")
    ns1 = parse_args([])
    assert ns1.port == 8000
    assert ns1.log_level == "WARNING"

    monkeypatch.setenv("STS2_MCP_SERVER_PORT", "")
    monkeypatch.setenv("STS2_MCP_LOG_LEVEL", "INVALID_LEVEL")
    ns2 = parse_args([])
    assert ns2.port == 8000
    assert ns2.log_level == "WARNING"

    ns_init = parse_args(["init-config", "--game-dir", "C:/FakeGame", "--bridge-url", "http://localhost:15526"])
    assert ns_init.game_dir_explicit is True
    assert ns_init.bridge_url_explicit is True

    ns_init_default = parse_args(["init-config"])
    assert ns_init_default.game_dir_explicit is False
    assert ns_init_default.bridge_url_explicit is False


def test_doctor_flags_corrupt_or_incomplete_bridge_manifest_and_invalid_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sts2_mcp.config._candidate_steam_roots", lambda: [])
    monkeypatch.delenv("STS2_WORKSHOP_DIR", raising=False)
    game_dir = tmp_path / "game"
    (game_dir / "data_sts2_windows_x86_64").mkdir(parents=True)
    (game_dir / "SlayTheSpire2.exe").write_bytes(b"MZ")
    (game_dir / "SlayTheSpire2.pck").write_bytes(b"GDPC")
    (game_dir / "data_sts2_windows_x86_64" / "sts2.dll").write_bytes(b"DLL")

    mod_dir = game_dir / "mods" / "Sts2McpBridge"
    mod_dir.mkdir(parents=True)
    (mod_dir / "Sts2McpBridge.dll").write_bytes(b"BRIDGE")
    manifest = mod_dir / "Sts2McpBridge.json"

    # Corrupt JSON manifest -> fail
    manifest.write_text("{corrupt", encoding="utf-8")
    cfg = ServerConfig(
        bridge_url="http://127.0.0.1:notaport",
        game_dir=game_dir,
        appdata_dir=tmp_path / "appdata",
        inspector_exe_override=tmp_path / "missing.exe",
    )
    report = run_doctor(cfg)
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["bridge_mod"]["status"] == "fail"
    assert by_id["bridge_http"]["status"] == "warn"

    # Valid JSON missing 'version' -> warn
    manifest.write_text('{"id": "Sts2McpBridge"}', encoding="utf-8")
    report2 = run_doctor(cfg)
    by_id2 = {c["id"]: c for c in report2["checks"]}
    assert by_id2["bridge_mod"]["status"] == "warn"


def test_generate_client_config_emits_game_dir_and_non_loopback_bridge_url(tmp_path: Path) -> None:
    game_dir = tmp_path / "FakeGame"
    cfg_remote = ServerConfig(bridge_url="http://localhost:15526", game_dir=game_dir)

    # Default omits STS2_GAME_DIR, emits STS2_MCP_BRIDGE_URL when host != 127.0.0.1
    snippet1 = generate_client_config(client="claude-desktop", transport="stdio", config=cfg_remote)
    env1 = snippet1["config"]["mcpServers"]["sts2-mcp"]["env"]
    assert env1["STS2_MCP_BRIDGE_URL"] == "http://localhost:15526"
    assert "STS2_GAME_DIR" not in env1

    # include_game_dir=True explicitly emits STS2_GAME_DIR
    snippet2 = generate_client_config(
        client="claude-desktop",
        transport="stdio",
        config=cfg_remote,
        include_game_dir=True,
    )
    env2 = snippet2["config"]["mcpServers"]["sts2-mcp"]["env"]
    assert env2["STS2_GAME_DIR"] == str(game_dir)
    assert env2["STS2_MCP_BRIDGE_URL"] == "http://localhost:15526"


def test_cli_parse_args_setup_and_install_bridge_alias() -> None:
    ns_setup = parse_args(["setup", "--from-zip", "bridge.zip", "--game-dir", "C:/Game", "--dry-run", "--json"])
    assert ns_setup.command == "setup"
    assert ns_setup.from_zip == "bridge.zip"
    assert ns_setup.game_dir == "C:/Game"
    assert ns_setup.dry_run is True
    assert ns_setup.as_json is True
    assert ns_setup.enable_mod is True

    ns_alias = parse_args(["install-bridge", "--release-tag", f"v{__version__}", "--no-enable-mod"])
    assert ns_alias.command == "setup"
    assert ns_alias.release_tag == f"v{__version__}"
    assert ns_alias.enable_mod is False

    ns_build = parse_args(["setup", "--build"])
    assert ns_build.command == "setup"
    assert ns_build.build is True


def test_setup_from_zip_dry_run_install_and_json_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    settings_file = tmp_path / "appdata" / "steam" / "1000" / "settings.save"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(
        json.dumps({"mod_settings": {"mods_enabled": False, "mod_list": []}}),
        encoding="utf-8",
    )

    bridge_zip = tmp_path / f"Sts2McpBridge-v{__version__}.zip"
    with zipfile.ZipFile(bridge_zip, "w") as zf:
        zf.writestr("Sts2McpBridge/Sts2McpBridge.dll", b"FAKE_DLL_BYTES")
        zf.writestr("Sts2McpBridge/Sts2McpBridge.json", f'{{"id": "Sts2McpBridge", "version": "{__version__}"}}')

    cfg = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata")

    # 1. Dry-run leaves disk and settings.save untouched
    dry_report = install_bridge(cfg, from_zip=bridge_zip, enable_mod=True, dry_run=True)
    assert dry_report["ok"] is True
    assert dry_report["dry_run"] is True
    assert not (game_dir / "mods" / "Sts2McpBridge").exists()
    assert json.loads(settings_file.read_text(encoding="utf-8"))["mod_settings"]["mods_enabled"] is False
    assert "[DRY-RUN]" in format_setup_report(dry_report)

    # 2. Real install extracts DLL + JSON and enables mod in settings.save with backup
    real_report = install_bridge(cfg, from_zip=bridge_zip, enable_mod=True, dry_run=False)
    assert real_report["ok"] is True
    assert real_report["mode"] == "zip"
    assert (game_dir / "mods" / "Sts2McpBridge" / "Sts2McpBridge.dll").read_bytes() == b"FAKE_DLL_BYTES"
    assert (game_dir / "mods" / "Sts2McpBridge" / "Sts2McpBridge.json").is_file()
    assert real_report["install"]["manifest_version"] == __version__
    assert real_report["enable_mod"]["ok"] is True
    assert real_report["enable_mod"]["changed"] is True
    assert real_report["enable_mod"]["backup_path"] is not None
    updated_settings = json.loads(settings_file.read_text(encoding="utf-8"))
    assert updated_settings["mod_settings"]["mods_enabled"] is True
    assert any(m["id"] == "Sts2McpBridge" and m["is_enabled"] for m in updated_settings["mod_settings"]["mod_list"])
    assert "sts2-mcp setup OK" in format_setup_report(real_report)

    # 3. CLI `sts2-mcp setup --from-zip ... --dry-run --json` emits clean JSON and exits 0
    with pytest.raises(SystemExit) as exc_info:
        main(["setup", "--from-zip", str(bridge_zip), "--game-dir", str(game_dir), "--dry-run", "--json"])
    assert exc_info.value.code == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["ok"] is True
    assert cli_payload["dry_run"] is True


@pytest.mark.parametrize(
    "evil_name",
    [
        "../../evil.dll",
        "Sts2McpBridge/../../evil.dll",
        "/etc/passwd",
        r"C:\Windows\evil.dll",
    ],
)
def test_setup_from_zip_rejects_zip_slip(tmp_path: Path, evil_name: str) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("Sts2McpBridge.dll", b"DLL")
        zf.writestr("Sts2McpBridge.json", f'{{"id":"Sts2McpBridge","version":"{__version__}"}}')
        zf.writestr(evil_name, b"PWNED")

    cfg = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata")
    report = install_bridge(cfg, from_zip=evil_zip, enable_mod=False)
    assert report["ok"] is False
    assert report["error_code"] == "ZIP_SLIP_DETECTED"
    assert not (game_dir / "mods" / "Sts2McpBridge").exists()


def test_setup_release_tag_handles_404_and_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ServerConfig(game_dir=tmp_path / "game", appdata_dir=tmp_path / "appdata")

    # 404 from GitHub Releases
    monkeypatch.setattr(
        "sts2_mcp.doctor.httpx.get",
        lambda url, **kw: httpx.Response(404, request=httpx.Request("GET", url)),
    )
    r404 = install_bridge(cfg, release_tag="v9.9.9", enable_mod=False)
    assert r404["ok"] is False
    assert r404["error_code"] == "RELEASE_NOT_FOUND"
    assert "Sts2McpBridge-v9.9.9.zip" in r404["message"]

    # Network offline error
    def _raise_offline(url: str, **kw):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr("sts2_mcp.doctor.httpx.get", _raise_offline)
    r_off = install_bridge(cfg, from_url="https://example.invalid/bridge.zip", enable_mod=False)
    assert r_off["ok"] is False
    assert r_off["error_code"] == "DOWNLOAD_FAILED"


def test_workshop_bridge_discovery_and_duplicate_conflict_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build two Steam libraries linked via libraryfolders.vdf
    primary_steam = tmp_path / "SteamPrimary"
    secondary_lib = tmp_path / "SteamSecondary"
    game_dir = primary_steam / "steamapps" / "common" / "Slay the Spire 2"
    (game_dir / "data_sts2_windows_x86_64").mkdir(parents=True)
    (game_dir / "SlayTheSpire2.exe").write_bytes(b"MZ")
    (game_dir / "SlayTheSpire2.pck").write_bytes(b"GDPC")
    (game_dir / "data_sts2_windows_x86_64" / "sts2.dll").write_bytes(b"DLL")

    escaped_secondary = str(secondary_lib).replace("\\", "\\\\")
    (primary_steam / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n  "0" {{ "path" "{escaped_secondary}" }}\n}}\n',
        encoding="utf-8",
    )

    ws_item_dir = secondary_lib / "steamapps" / "workshop" / "content" / "2868840" / "3456789012"
    ws_item_dir.mkdir(parents=True)
    (ws_item_dir / "Sts2McpBridge.dll").write_bytes(b"WS_DLL")
    (ws_item_dir / "Sts2McpBridge.json").write_text(f'{{"id":"Sts2McpBridge","version":"{__version__}"}}', encoding="utf-8")

    monkeypatch.setattr("sts2_mcp.config._candidate_steam_roots", lambda: [primary_steam])
    monkeypatch.delenv("STS2_WORKSHOP_DIR", raising=False)

    discovered = discover_workshop_bridge_dirs(game_dir, steam_app_id="2868840")
    assert discovered == [ws_item_dir]

    inspector_exe = tmp_path / "Sts2Inspector.exe"
    inspector_exe.write_bytes(b"MZ")
    cfg = ServerConfig(
        bridge_url="http://127.0.0.1:19991",
        game_dir=game_dir,
        appdata_dir=tmp_path / "appdata",
        inspector_exe_override=inspector_exe,
    )

    # 1. Workshop-only install -> PASS with install_source == "steam_workshop"
    report_ws = run_doctor(cfg)
    by_id = {c["id"]: c for c in report_ws["checks"]}
    assert by_id["bridge_mod"]["status"] == "pass"
    assert by_id["bridge_mod"]["details"]["install_source"] == "steam_workshop"
    assert str(ws_item_dir) in by_id["bridge_mod"]["details"]["mod_dir"]

    # 2. Both local mods/Sts2McpBridge AND Steam Workshop exist -> WARN duplicate conflict
    local_mod_dir = game_dir / "mods" / "Sts2McpBridge"
    local_mod_dir.mkdir(parents=True)
    (local_mod_dir / "Sts2McpBridge.dll").write_bytes(b"LOCAL_DLL")
    (local_mod_dir / "Sts2McpBridge.json").write_text(f'{{"id":"Sts2McpBridge","version":"{__version__}"}}', encoding="utf-8")

    report_both = run_doctor(cfg)
    by_id_both = {c["id"]: c for c in report_both["checks"]}
    assert by_id_both["bridge_mod"]["status"] == "warn"
    assert by_id_both["bridge_mod"]["details"]["install_source"] == "both"
    assert by_id_both["bridge_mod"]["details"]["duplicate_conflict"] is True
    assert "duplicate" in by_id_both["bridge_mod"]["message"].lower()
    assert "unsubscribe" in (by_id_both["bridge_mod"]["remediation"] or "").lower()

    # 3. Remove Workshop install -> local-only reports PASS with install_source == "mods_directory"
    (ws_item_dir / "Sts2McpBridge.json").unlink()
    report_local = run_doctor(cfg)
    by_id_local = {c["id"]: c for c in report_local["checks"]}
    assert by_id_local["bridge_mod"]["status"] == "pass"
    assert by_id_local["bridge_mod"]["details"]["install_source"] == "mods_directory"


def test_doctor_bridge_http_probe_sets_trust_env_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_trust_env: list[bool] = []
    orig_client = httpx.Client

    def _spy_client(*args, **kwargs):
        seen_trust_env.append(bool(kwargs.get("trust_env", True)))
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("sts2_mcp.doctor.httpx.Client", _spy_client)
    cfg = ServerConfig(
        bridge_url="http://127.0.0.1:19992",
        game_dir=tmp_path / "missing_game",
        appdata_dir=tmp_path / "missing_appdata",
    )
    run_doctor(cfg)
    assert seen_trust_env == [False]


def test_install_bridge_security_release_tag_https_sha256_sums_download_cap_and_zip_bomb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    cfg = ServerConfig(game_dir=game_dir, appdata_dir=tmp_path / "appdata")

    # 1. Invalid release_tag rejected before any network call
    for bad_tag in ("../../evil", f"v{__version__}?x=1", "latest", "v1.2"):
        r_bad = install_bridge(cfg, release_tag=bad_tag, enable_mod=False)
        assert r_bad["ok"] is False
        assert r_bad["error_code"] == "INVALID_ARGUMENT"

    # 2. Plain HTTP URL rejected except 127.0.0.1 / localhost
    r_http = install_bridge(cfg, from_url="http://example.com/bridge.zip", enable_mod=False)
    assert r_http["ok"] is False
    assert r_http["error_code"] == "INVALID_ARGUMENT"

    r_local_dry = install_bridge(cfg, from_url="http://127.0.0.1:8080/bridge.zip", enable_mod=False, dry_run=True)
    assert r_local_dry["ok"] is True

    # Build a valid bridge zip in memory
    valid_zip_path = tmp_path / "valid.zip"
    with zipfile.ZipFile(valid_zip_path, "w") as zf:
        zf.writestr("Sts2McpBridge/Sts2McpBridge.dll", b"VALID_DLL_BYTES")
        zf.writestr("Sts2McpBridge/Sts2McpBridge.json", f'{{"id":"Sts2McpBridge","version":"{__version__}"}}')
    valid_bytes = valid_zip_path.read_bytes()
    good_sha = hashlib.sha256(valid_bytes).hexdigest()
    wrong_sha = "0" * 64

    # 3. --sha256 mismatch on local zip fails with CHECKSUM_MISMATCH
    r_zip_bad_sha = install_bridge(cfg, from_zip=valid_zip_path, sha256=wrong_sha, enable_mod=False)
    assert r_zip_bad_sha["ok"] is False
    assert r_zip_bad_sha["error_code"] == "CHECKSUM_MISMATCH"
    assert not (game_dir / "mods" / "Sts2McpBridge").exists()

    # 4. Automatic SHA256SUMS.txt verification on GitHub Releases: mismatch fails with CHECKSUM_MISMATCH
    tag = f"v{__version__}"

    def _mock_release_bad_sums(url: str, **kw) -> httpx.Response:
        if url.endswith("SHA256SUMS.txt"):
            return httpx.Response(200, text=f"{wrong_sha}  Sts2McpBridge-{tag}.zip\n", request=httpx.Request("GET", url))
        return httpx.Response(200, content=valid_bytes, request=httpx.Request("GET", url))

    monkeypatch.setattr("sts2_mcp.doctor.httpx.get", _mock_release_bad_sums)
    r_sums_mismatch = install_bridge(cfg, release_tag=tag, enable_mod=False)
    assert r_sums_mismatch["ok"] is False
    assert r_sums_mismatch["error_code"] == "CHECKSUM_MISMATCH"
    assert r_sums_mismatch["details"]["source"] == "SHA256SUMS.txt"

    # 5. Matching SHA256SUMS.txt succeeds and records sha256_verified=True
    def _mock_release_good_sums(url: str, **kw) -> httpx.Response:
        if url.endswith("SHA256SUMS.txt"):
            return httpx.Response(200, text=f"{good_sha}  Sts2McpBridge-{tag}.zip\n", request=httpx.Request("GET", url))
        return httpx.Response(200, content=valid_bytes, request=httpx.Request("GET", url))

    monkeypatch.setattr("sts2_mcp.doctor.httpx.get", _mock_release_good_sums)
    r_sums_ok = install_bridge(cfg, release_tag=tag, enable_mod=False)
    assert r_sums_ok["ok"] is True
    assert r_sums_ok["install"]["sha256_verified"] is True
    assert r_sums_ok["install"]["sha256_source"] == "SHA256SUMS.txt"

    # 6. Oversized download (> 25 MiB) rejected with DOWNLOAD_TOO_LARGE
    def _mock_oversized(url: str, **kw) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"X",
            headers={"Content-Length": str(MAX_BRIDGE_DOWNLOAD_BYTES + 1024)},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("sts2_mcp.doctor.httpx.get", _mock_oversized)
    r_big = install_bridge(cfg, from_url="https://example.invalid/huge.zip", enable_mod=False)
    assert r_big["ok"] is False
    assert r_big["error_code"] == "DOWNLOAD_TOO_LARGE"

    # 7. Zip-bomb guard rejects > 25 MiB uncompressed entry (compressed to ~26 KB)
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Sts2McpBridge.dll", b"\x00" * (26 * 1024 * 1024))
        zf.writestr("Sts2McpBridge.json", f'{{"id":"Sts2McpBridge","version":"{__version__}"}}')
    r_bomb = install_bridge(cfg, from_zip=bomb_zip, enable_mod=False)
    assert r_bomb["ok"] is False
    assert r_bomb["error_code"] == "ARCHIVE_TOO_LARGE"


def test_init_config_streamable_http_cli_prints_quoted_start_server_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spaced_game = tmp_path / "Program Files (x86)" / "Slay the Spire 2"
    main(
        [
            "init-config",
            "--client",
            "cursor",
            "--transport",
            "streamable-http",
            "--host",
            "127.0.0.1",
            "--port",
            "8765",
            "--game-dir",
            str(spaced_game),
        ]
    )
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["mcpServers"]["sts2-mcp"]["url"] == "http://127.0.0.1:8765/mcp"
    assert "--transport streamable-http" in captured.err
    assert "--port 8765" in captured.err
    # Path with spaces must be quoted cleanly
    assert f'"{spaced_game}"' in captured.err or f"'{spaced_game}'" in captured.err


def test_cli_parse_args_setup_accepts_sha256() -> None:
    ns = parse_args(["setup", "--release-tag", f"v{__version__}", "--sha256", "a" * 64])
    assert ns.command == "setup"
    assert ns.sha256 == "a" * 64
