# sts2-mcp Python Server (v0.2.0 / Protocol v1.1)

MCP server exposing **11 cohesive tools**, **6 MCP resources**, and **3 MCP prompts** for Slay the Spire 2 (`v0.111.1`) mod testing, offline assembly decompilation, and full-run gameplay automation, communicating with the in-game `Sts2McpBridge` mod over localhost HTTP (`docs/protocol.md`).

## Environment Setup

```powershell
# From the repository root (Python 3.10+ / 3.12 recommended):
cd server
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## Running the MCP Server

### Stdio (default, for IDE / CLI MCP clients)
```powershell
.\.venv\Scripts\sts2-mcp.exe
# or:
.\.venv\Scripts\python.exe -m sts2_mcp
```

### Streamable HTTP (optional)
```powershell
.\.venv\Scripts\sts2-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8000
```

All logging goes exclusively to `stderr`; `stdout` is strictly reserved for MCP JSON-RPC frames.

## Environment Variables

- `STS2_MCP_BRIDGE_URL`: Bridge base URL (default `http://127.0.0.1:15526`)
- `STS2_MCP_PORT`: Bridge port if `STS2_MCP_BRIDGE_URL` is unset (default `15526`)
- `STS2_GAME_DIR`: Slay the Spire 2 installation directory (auto-detected from Steam `libraryfolders.vdf` / common Steam paths if unset)
- `STS2_APPDATA_DIR`: STS2 AppData directory (default `%APPDATA%\SlayTheSpire2`)
- `STS2_SETTINGS_PATH`: Explicit `settings.save` path override
- `STS2_MCP_SCREENSHOT_DIR`: Default screenshot output directory
- `STS2_INSPECTOR_EXE`: Explicit path to `Sts2Inspector.exe`
- `STS2_STEAM_APP_ID`: Steam App ID injected into `SteamAppId`/`SteamGameId` on launch (default `2868840`)
- `STS2_MCP_LOG_LEVEL`: `DEBUG|INFO|WARNING|ERROR|CRITICAL` (default `WARNING`)

## MCP Surface

### Tools (11)
1. `sts2_process` — `status`, `launch` (sets `SteamAppId`, `STS2_DEV_WINDOWED=1`, `STS2_DEV_SKIP=1`), `stop`, `restart`, `build_and_deploy` (with structured file:line MSBuild diagnostics & custom mod deploy), `ensure_mod_enabled`.
2. `sts2_logs` — Query live bridge log/exception ring buffer and/or offline `godot.log`.
3. `sts2_state` — Fetch structured state snapshot (`summary` / `standard` / `full`) with `incoming_damage`, `orbs`, `allies`, `overlay.selected_indices`/`alternatives`, and `legal_actions`.
4. `sts2_act` — Execute single or batched native game actions (`start_run`, `play_card`, `use_potion`, `discard_potion`, `end_turn`, `choose_option`, `choose_cards`, `proceed`, `skip`, `map_move`, `open_map`, `close_map`, `wait_idle`) with `expected_state_version` guard and `wait_for_idle`.
5. `sts2_debug` — Run raw `DevConsole` commands or high-level mod-testing helpers.
6. `sts2_catalog` — Dynamically search runtime `ModelDb` entities (including modded characters/cards/relics/powers/etc.).
7. `sts2_scene` — Inspect live Godot `SceneTree` (transforms, Control `global_rect`, text, Spine `animations` list) or set node properties / play animations.
8. `sts2_screenshot` — Focusless Godot Viewport PNG capture with optional `crop_node_path` / `crop_rect` cropping and inline MCP `ImageContent`.
9. `sts2_test_flow` — Composite mod-testing workflows (`launch_and_start_run`, `verify_mod_loaded`, `quick_combat_check`, `audit_mod_localization`, `card_play_matrix`).
10. `sts2_snapshot` — Isolated run checkpointing (`save`, `load`, `list`, `delete` in `STS2_MCP_SNAPSHOT_DIR`, never touching real saves).
11. `sts2_inspect_code` — Offline `Sts2Inspector.exe` assembly search & C# decompilation against `sts2.dll` or any mod DLL.

### Resources (6)
- `sts2://health`
- `sts2://state`
- `sts2://logs/errors`
- `sts2://catalog/{kind}`
- `sts2://docs/protocol`
- `sts2://docs/api-notes`

### Prompts (3)
- `test_character_mod`
- `diagnose_mod_crash`
- `play_sts2_run`

## Running Tests

```powershell
cd server
.\.venv\Scripts\pytest.exe -v
```
