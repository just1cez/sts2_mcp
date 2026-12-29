# sts2-mcp Python Server (v0.4.1 / Protocol v1.3)

FastMCP server exposing **13 cohesive tools** (with MCP SDK v2 `ToolAnnotations`, `structuredContent`, and `Context` progress streaming), **8 MCP resources**, and **4 MCP prompts** for Slay the Spire 2 mod testing, declarative scenario assertions, offline assembly diff & `.pck` integrity audits, visual UI/Spine debugging, co-op multiplayer automation, and full-run gameplay.

Compact state rendering (`sts2_state(format="compact")`) reduces payload size by **65–80% typical, up to 94% on full combat states**, paired with per-session incremental state diffs (`diff=True` / `return_diff=True`) including Co-op lobby, `last_error`, `connected_player_ids`, teammate deltas, and non-lossy `potions`/`orbs`/`allies` updates.

For the full tool reference, architecture overview, and HTTP wire contract, see [../README.md](../README.md) and [../docs/protocol.md](../docs/protocol.md).

## Environment Setup

Requires **Python 3.10+** (matches `pyproject.toml`). Live game launching, `Sts2McpBridge`, and `tasklist` process discovery target **Windows x64** (offline unit tests and `.NET 9` `Sts2Inspector` also run cross-platform on Linux/macOS). Run the following commands from `<PATH_TO_REPO>\server`:

```powershell
cd <PATH_TO_REPO>\server
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,yaml]"
# Optional release packaging extra:
# .\.venv\Scripts\python.exe -m pip install -e ".[dev,yaml,release]"
```

## CLI Commands

Run from `<PATH_TO_REPO>\server`:

### Bridge Setup & Installer (`setup` / `install-bridge`)

If you already subscribed to `Sts2McpBridge` on **Steam Workshop**, you do not need to run `setup` — `sts2-mcp doctor` automatically detects Workshop installs and warns if both local `mods\Sts2McpBridge\` and Steam Workshop copies exist simultaneously.

```powershell
# Auto-detect (builds from repo checkout if dotnet + bridge/.csproj exist, otherwise fetches release)
.\.venv\Scripts\sts2-mcp.exe setup --dry-run
.\.venv\Scripts\sts2-mcp.exe setup --build
.\.venv\Scripts\sts2-mcp.exe setup --from-zip <PATH_TO_ZIP> --sha256 <EXPECTED_SHA256>
.\.venv\Scripts\sts2-mcp.exe setup --release-tag v0.4.1 --json
.\.venv\Scripts\sts2-mcp.exe install-bridge --from-url <HTTPS_RELEASE_ZIP_URL> --sha256 <EXPECTED_SHA256> --no-enable-mod
```

> Release downloads enforce HTTPS (allowing plain HTTP only for `127.0.0.1` / `localhost`), enforce 25 MiB download & uncompressed zip-bomb limits, and automatically verify `SHA256SUMS.txt` when available on GitHub Releases (or an explicit `--sha256` digest).

### Preflight Diagnostics & Client Config Generator
```powershell
.\.venv\Scripts\sts2-mcp.exe doctor
.\.venv\Scripts\sts2-mcp.exe doctor --json
.\.venv\Scripts\sts2-mcp.exe init-config --client claude-desktop --transport stdio
.\.venv\Scripts\sts2-mcp.exe init-config --client vscode --transport streamable-http
```

`sts2-mcp doctor` checks Python/MCP dependencies, `.NET 9` SDK, STS2 installation, `Sts2McpBridge` (passing for either **Steam Workshop** `install_source: "steam_workshop"` or local `install_source: "mods_directory"`, and warning on duplicate installs), `Sts2Inspector`, `settings.save`, Steam session, and localhost bridge `/health` (with `trust_env=False` to bypass system/VPN proxies).

### Stdio Server (default, for IDE / CLI MCP clients)
```powershell
.\.venv\Scripts\sts2-mcp.exe
# or:
.\.venv\Scripts\python.exe -m sts2_mcp
```

### Streamable HTTP Server (optional)
```powershell
.\.venv\Scripts\sts2-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8000
```

All logging goes exclusively to `stderr`; `stdout` is strictly reserved for MCP JSON-RPC frames when serving.

## Declarative Scenario Testing (`sts2_test_flow(flow="run_scenarios")`)

Run repeatable, isolated, unsaved (`should_save: false`) mod or card behavior suites from `.json` (built-in) or `.yaml`/`.yml` (with `pip install 'sts2-mcp[yaml]'`) or inline dicts:

- Starter vanilla fixtures:
  - `examples/scenarios/vanilla_ironclad_basics.json` (`CARD.BASH`, `CARD.DEFEND_IRONCLAD`, `CARD.STRIKE_IRONCLAD` + `POWER.STRENGTH`)
  - `examples/scenarios/vanilla_defect_orbs.json` (`CARD.ZAP`, `CARD.DUALCAST`, `ORB.LIGHTNING`)
- Supports smart `card_id` / `potion_id` resolution in `steps[]`, strict assertion-key validation, cross-case run isolation with `finally` timescale restoration, before/after state deltas, power stacks, `events_contain`, ordered subsequence `events_order`, `zero_errors`, and `max_orphan_delta`, plus Markdown reports (`render_scenario_markdown`).

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `STS2_MCP_BRIDGE_URL` | `http://127.0.0.1:<STS2_MCP_PORT>` | Full bridge base URL (takes precedence over `STS2_MCP_PORT`) |
| `STS2_MCP_PORT` | `15526` | Localhost bridge TCP port when `STS2_MCP_BRIDGE_URL` is unset (multi-instance safe) |
| `STS2_MCP_HTTP_TIMEOUT_S` | `15.0` | Default HTTP client request timeout in seconds |
| `STS2_MCP_SERVER_HOST` | `127.0.0.1` | Default bind host for `--transport streamable-http` / `sse` |
| `STS2_MCP_SERVER_PORT` | `8000` | Default bind port for `--transport streamable-http` / `sse` |
| `STS2_MCP_LOG_LEVEL` | `WARNING` | Stderr verbosity (`DEBUG\|INFO\|WARNING\|ERROR\|CRITICAL`) |
| `STS2_GAME_DIR` | *(auto-discovered)* | Slay the Spire 2 install directory (`<STS2_GAME_DIR>`) |
| `STS2_WORKSHOP_DIR` | *(auto-discovered)* | Optional Steam Workshop content directory override for `Sts2McpBridge` discovery |
| `STS2_DLL` | `<STS2_GAME_DIR>\data_sts2_windows_x86_64\sts2.dll` | Explicit `sts2.dll` override for offline inspection |
| `STS2_PCK` | `<STS2_GAME_DIR>\SlayTheSpire2.pck` | Explicit base `.pck` archive override for offline asset inspection |
| `STS2_APPDATA_DIR` | `%APPDATA%\SlayTheSpire2` | STS2 AppData directory (`logs/`, `steam/*/settings.save`) |
| `STS2_SETTINGS_PATH` | *(newest profile)* | Explicit `settings.save` path override |
| `STS2_BRIDGE_PROJECT` | `<PATH_TO_REPO>\bridge\Sts2McpBridge.csproj` | Explicit bridge `.csproj` path override for `build_and_deploy` / `setup --build` |
| `STS2_INSPECTOR_EXE` | `<PATH_TO_REPO>\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector(.exe)` | Explicit `Sts2Inspector` binary override |
| `STS2_MCP_SCREENSHOT_DIR` | `<PATH_TO_REPO>\screenshots` (repo) or `<temp>\sts2_mcp_screenshots` | Default screenshot output directory |
| `STS2_MCP_SNAPSHOT_DIR` | `<temp>\sts2_mcp_snapshots` | Isolated run checkpoint directory (never overwrites real saves) |
| `STS2_STEAM_APP_ID` | `2868840` | Steam App ID injected into `SteamAppId`/`SteamGameId` on launch & Workshop scan |

## MCP Surface Summary

- **13 Tools:** `sts2_process`, `sts2_logs`, `sts2_state`, `sts2_act`, `sts2_debug`, `sts2_catalog`, `sts2_scene`, `sts2_screenshot`, `sts2_test_flow`, `sts2_snapshot`, `sts2_inspect_code` (incl. `mode="diff"`), `sts2_events`, `sts2_assets` (incl. `mode="audit"`).
- **8 Resources:** `sts2://health`, `sts2://state`, `sts2://logs/errors`, `sts2://events`, `sts2://perf`, `sts2://catalog/{kind}`, `sts2://docs/protocol`, `sts2://docs/api-notes`.
- **4 Prompts:** `test_character_mod`, `diagnose_mod_crash`, `play_sts2_run`, `migrate_mod_after_game_update`.

## Running Tests

The Python test suite (**83 tests**) covers Steam Workshop detection & duplicate-mod warnings, `settings.save` `(id, source)` multi-source matching, `setup` SHA-256 / `SHA256SUMS.txt` / zip-bomb / HTTPS security hardening, `read_godot_log` path confinement, multi-instance `bridge_port` isolation, `rebuild_and_retest` DLL-lock-safe ordering, per-session `state_cache` isolation, declarative scenarios, Co-op state formatting, and a live stdio MCP smoke test.

From `<PATH_TO_REPO>\server`:

```powershell
.\.venv\Scripts\pytest.exe .\tests -v
```

Or from `<PATH_TO_REPO>`:

```powershell
.\server\.venv\Scripts\pytest.exe .\server\tests -v
```
