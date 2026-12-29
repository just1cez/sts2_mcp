<div align="center">

<p>
  <a href="./README.md">中文</a> | <strong>English</strong>
</p>

# STS2 MCP

**Native MCP Automation Engine, Closed-Loop Mod Testing Framework, Co-op Harness & Offline `.dll`/`.pck` Analysis Suite for Slay the Spire 2**

*No screen scraping, no synthetic mouse clicks, no window focus hijacking — drive, test, benchmark, and debug Slay the Spire 2 directly through native game APIs, Godot SceneTree, and an offline `.NET 9` decompilation & asset engine.*

<p>
  <img src="https://img.shields.io/badge/Slay_the_Spire_2-v0.111.1-c84b31?style=flat-square" alt="Slay the Spire 2 v0.111.1" />
  <img src="https://img.shields.io/badge/Version-v0.4.1-2563eb?style=flat-square" alt="Version v0.4.1" />
  <img src="https://img.shields.io/badge/MCP_SDK-v2_(stdio_%7C_HTTP)-7c3aed?style=flat-square" alt="MCP SDK v2" />
  <img src="https://img.shields.io/badge/Protocol-v1.3_(18_Routes)-0891b2?style=flat-square" alt="HTTP Protocol v1.3" />
  <img src="https://img.shields.io/badge/.NET-9.0-512bd4?style=flat-square&logo=dotnet&logoColor=white" alt=".NET 9" />
  <img src="https://img.shields.io/badge/Python-3.10+-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-16a34a?style=flat-square" alt="MIT License" /></a>
</p>

<p>
  <a href="#why-sts2-mcp">Why STS2 MCP</a> •
  <a href="#quick-start">Quick Start</a> •
  <a href="#connecting-mcp-clients">MCP Clients</a> •
  <a href="#prompt-examples">Prompts</a> •
  <a href="#architecture">Architecture</a> •
  <a href="#complete-capability-reference">Capabilities</a> •
  <a href="#standalone-scripts--offline-cli">Scripts &amp; CLI</a> •
  <a href="#troubleshooting">Troubleshooting</a>
</p>

</div>

---

## Why STS2 MCP?

| Dimension | Traditional Vision / Input Bots & Manual Mod QA | With STS2 MCP |
| --- | --- | --- |
| **Execution Path** | Screenshot OCR + OS mouse/keyboard macros; requires foreground focus and breaks on DPI/scaling | **Native game APIs + Godot `SceneTree`**, running reliably in the background without stealing focus |
| **Token Efficiency** | High-res images or raw JSON every turn rapidly exhaust context windows | **`format="compact"` dense Markdown saves 65%–80% (up to 94% in full combat)** + session-cached `diff=True` incremental deltas |
| **Mod Testing Loop** | Edit code → build → restart game → manually draw cards → dig through logs | **`rebuild_and_retest` & declarative `run_scenarios`**: build → offline `api_check` + `pck_audit` → restart → assertions → leak & Harmony check |
| **Game Patch Migration** | Launch game, hit crashes, guess which `sts2.dll` signatures broke | **Pure C# offline `Sts2Inspector`**: decompile `sts2.dll`, `diff` old vs new DLLs, check IL callgraphs, verify `[HarmonyPatch]` targets, and audit `.pck` files |
| **Co-op Testing** | Requires two machines or tedious manual dual-window clicking | **Local dual-instance ENet Co-op** (`coop_host`, `coop_join`, `coop_ready`, `undo_end_turn`, map voting & turn sync) |
| **Save Safety** | Easy to accidentally overwrite or corrupt player progression | **`should_save: false` zero-disk runs** + isolated `STS2_MCP_SNAPSHOT_DIR` checkpoints — real saves stay untouched |

### Who Is This For?

- **Mod Developers**: Runtime discovery of any custom character, card, relic, potion, power, or event via `ModelDb.All` (zero hardcoding); declarative JSON/YAML behavior assertions (`mod_scenario_runner.py` & `flow="run_scenarios"`); 3-layer localization & SmartFormat audits; Harmony multi-mod patch conflict detection; frame-stepping VFX debugging; Godot orphan-node leak telemetry; and zero-external-dependency offline `.dll`/`.pck` inspection (`diff`, `api-check`, `callgraph`, `pck-audit`).
- **AI Agent & Gameplay Researchers**: Full coverage of main menu, Neow/events, act map topology, combat (orbs, Osty pets, incoming damage), all 5 card-selection overlays, shops, rest sites, treasure rooms, end screens, and Co-op `coop_lobby` / `run.multiplayer` state; 17 strongly-typed `CombatManager.History` causal events; optimistic concurrency control; and a pluggable multi-seed benchmark harness (`run_benchmark.py`) with built-in heuristic, random, and OpenAI-compatible LLM policies.

---

## Core Features

1. **Token-Efficient Native Perception & Causal Event Stream**
   `sts2_state` renders dense `format="compact"` Markdown and session-cached incremental `diff=True` deltas; `sts2_events` streams all **17 strongly-typed `CombatManager.History` events**, combat/run lifecycle events, and `MapPointHistory`.
2. **Closed-Loop Mod Regression, Declarative Scenarios & Offline `.dll`/`.pck` Auditing**
   Run declarative JSON/YAML behavior suites (`scripts/mod_scenario_runner.py` or `sts2_test_flow(flow="run_scenarios")`) asserting exact HP/Block/Energy/Power deltas, causal event order, zero runtime errors, and orphan-node budgets. Use pure `.NET 9` `Sts2Inspector` offline (no `ilspycmd` or GDRE Tools needed) to decompile assemblies, `diff` game updates, verify `[HarmonyPatch]` drift (`api-check`), trace async-folding callgraphs, and run `pck-audit` on Godot 4 `.pck` archives.
3. **Focus-Free Visual Annotations, Custom Mod UI Interaction & Frame Stepping**
   Discover interactive nodes via `clickable_only=True` and click/focus/type on arbitrary custom Mod UI using short `ref` handles (`n0`/`n1`); capture off-screen `sts2_screenshot(annotate_clickable=True)` overlays; pause and step 1–120 frames with `pause_tree` / `step_frames` to inspect Spine animations and VFX; monitor FPS, draw calls, VRAM, orphan nodes, and .NET GC deltas via `/perf`.
4. **Local ENet Co-op Dual-Instance Automation (Protocol v1.3)**
   Drive two local Slay the Spire 2 instances on isolated bridge ports (`15526` / `15527`) through `coop_host`, `coop_join`, `coop_ready`, `coop_set_character`, `coop_disconnect`, shared map voting (`map_votes`), `end_turn` waiting (`waiting_for_teammates_end_turn`), and `undo_end_turn` — verified end-to-end by `scripts/coop_dual_test.py`.
5. **Cohesive MCP SDK v2 Architecture, Steam Workshop Compliance & CI Guardrails**
   Avoids schema bloat by keeping the entire surface area to **13 Tools / 8 Resources / 4 Prompts** with MCP v2 `ToolAnnotations` (7 read-only tools safe for auto-approval), `structuredContent`, `Context` progress streaming, and `stdio` / `streamable-http` transports. `Sts2McpBridge` passes Mega Crit Steam Workshop compliance (pure C# DLL, zero external processes, zero P/Invoke), paired with `sts2-mcp setup` (local build or SHA-256-verified prebuilt install), 8-point `sts2-mcp doctor`, `sts2-mcp init-config`, [`scripts/package_workshop.py`](./scripts/package_workshop.py), multi-seed benchmarking (`scripts/run_benchmark.py`), and public-repo sanitization CI (`scripts/check_sanitization.py`).

> [!IMPORTANT]
> **Safety, Security & Save-Slot Isolation Guarantees**
> - **Never touches real player saves**: `start_run` and `coop_host`/`coop_join` default to `should_save: false`; checkpoints are stored in `STS2_MCP_SNAPSHOT_DIR` and restored without touching save slots; `abandon_run` on the main menu refuses to delete real saves unless `delete_save: true` is explicitly passed.
> - **Loopback-only HTTP + CSRF protection**: `Sts2McpBridge` binds strictly to loopback addresses (default `127.0.0.1:15526`), rejects browser cross-origin (`Origin` / `Sec-Fetch-Site`) requests, blocks leading-`_` Godot lifecycle overrides and dangerous methods on `POST /scene/action`, and confines `POST /screenshot` to `.png` files within allowed output directories.
> - **Safe config backups & clean stdio**: Every modification to `settings.save` creates a timestamped backup and preserves existing mod sources (e.g., `steam_workshop`). All Python server logs write strictly to `stderr`; `stdout` carries only MCP JSON-RPC frames.

---

## Quick Start

### Prerequisites

| Dependency | Requirement | Notes |
| --- | --- | --- |
| **Operating System** | **Windows x64** | Required to run `SlayTheSpire2.exe` and `Sts2McpBridge` (offline `Sts2Inspector` and Python tests also run on Linux CI) |
| **Slay the Spire 2** | Steam version (verified `v0.111.1` / Godot 4.5.1 Mono) | Auto-discovered via Steam registry & `libraryfolders.vdf`, or set `STS2_GAME_DIR` |
| **Python** | `3.10+` (recommended `3.12`) | Runs the FastMCP server, CLI tools, and automation scripts |
| **.NET SDK** | `.NET 9.0+` (**Option B only**) | Required only to build `Sts2McpBridge`, `Sts2Inspector`, or custom mods from source; not needed with Steam Workshop or prebuilt Releases |

Run all commands below from the **repository root** (`<PATH_TO_REPO>`):

### Option A — Quick Install (No .NET SDK Needed)

1. **Install the In-Game Bridge Mod**: Subscribe to **STS2 MCP Bridge** on Steam Workshop and enable mods in-game *(or install a published Release via `sts2-mcp setup --release-tag v0.4.1` once published, with automatic SHA-256 verification)*.
2. **Create a Python Virtual Environment & Install `sts2-mcp`**:
   ```powershell
   python -m venv .\server\.venv
   .\server\.venv\Scripts\python.exe -m pip install -e ".\server"
   # Optional: include pytest and YAML scenario support (`pyyaml`):
   # .\server\.venv\Scripts\python.exe -m pip install -e ".\server[dev,yaml]"

   # Optional: if not using Steam Workshop, install from a published Release tag once available:
   # .\server\.venv\Scripts\sts2-mcp.exe setup --release-tag v0.4.1
   ```
3. **Generate Client Config & Run Preflight Diagnostics**:
   ```powershell
   # Supported clients: claude-desktop | claude-code | cursor | vscode | antigravity
   .\server\.venv\Scripts\sts2-mcp.exe init-config --client claude-desktop

   # Run 8-point read-only environment preflight
   .\server\.venv\Scripts\sts2-mcp.exe doctor
   ```

### Option B — From Source (Mod Developers / Contributors)

1. **Create a Python Virtual Environment & Install Dev Dependencies**:
   ```powershell
   python -m venv .\server\.venv
   .\server\.venv\Scripts\python.exe -m pip install -e ".\server[dev]"
   # For YAML scenario suites (`pyyaml`), install:
   # .\server\.venv\Scripts\python.exe -m pip install -e ".\server[dev,yaml]"
   ```
2. **Build & Deploy `Sts2McpBridge` + Enable `settings.save` and Build `Sts2Inspector`**:
   ```powershell
   # Builds & deploys Sts2McpBridge to <STS2_GAME_DIR>\mods\Sts2McpBridge\ and safely enables
   # settings.save (with timestamped backup) in one command (supports --dry-run):
   .\server\.venv\Scripts\sts2-mcp.exe setup --build

   # Build the offline .dll / .pck analysis CLI (Sts2Inspector)
   dotnet build .\tools\Sts2Inspector\Sts2Inspector.csproj -c Release
   ```
3. **Run Read-Only Preflight Diagnostics (`doctor`)**:
   ```powershell
   .\server\.venv\Scripts\sts2-mcp.exe doctor
   # Machine-readable JSON output:
   .\server\.venv\Scripts\sts2-mcp.exe doctor --json
   ```

<details>
<summary><b>Advanced: Custom Game Directory, Manual <code>dotnet build</code>, or Local Zip Install</b></summary>

```powershell
# If your game lives outside standard Steam libraries:
dotnet build .\bridge\Sts2McpBridge.csproj -c Release -p:DeployToGame=true -p:Sts2GameDir="<STS2_GAME_DIR>"

# Install from a locally downloaded bridge zip (supports --sha256 checksum verification):
.\server\.venv\Scripts\sts2-mcp.exe setup --from-zip "<PATH_TO_BRIDGE_ZIP>" --sha256 "<EXPECTED_SHA256>"
```

</details>

`doctor` runs **8 read-only preflight checks**:
1. **Python & MCP SDK** (`python_env`: `mcp`, `httpx`, `pydantic`)
2. **.NET 9 SDK** (`dotnet_sdk`)
3. **Slay the Spire 2 installation** (`game_dir`: `SlayTheSpire2.exe`, `sts2.dll`, `SlayTheSpire2.pck`)
4. **`Sts2McpBridge` deployment & version sync** (`bridge_mod`: supports both **Steam Workshop** and local `mods/` directory, and detects **Workshop + local dual-install conflicts** with remediation)
5. **Offline `Sts2Inspector` CLI** (`inspector_exe`)
6. **`settings.save` mod flags** (`settings_save`: `mods_enabled` & `Sts2McpBridge`)
7. **Steam client session** (`steam_client`: checks active signed-in Steam session on Windows)
8. **Localhost Bridge HTTP endpoint** (`bridge_http`: probes `/health` directly, bypassing system proxies)

> [!TIP]
> Seeing `WARN` for `bridge_http` before launching the game is completely normal. Once connected to an MCP client, the AI can call `sts2_process(operation="launch")` to launch the game windowed, skip intro logos, and inject `SteamAppId=2868840` automatically.

---

## Connecting MCP Clients

### Recommended: Generate Config via `init-config`

```powershell
# Supported clients: claude-desktop | claude-code | cursor | vscode | antigravity
.\server\.venv\Scripts\sts2-mcp.exe init-config --client claude-desktop
.\server\.venv\Scripts\sts2-mcp.exe init-config --client vscode
.\server\.venv\Scripts\sts2-mcp.exe init-config --client antigravity --transport streamable-http --host 127.0.0.1 --port 8000

# Optionally pin a custom game directory or bridge URL:
.\server\.venv\Scripts\sts2-mcp.exe init-config --client cursor --game-dir "<STS2_GAME_DIR>" --bridge-url "http://127.0.0.1:15526"
```

### Manual Configuration Templates

<details>
<summary><b>Claude Desktop / Claude Code / Cursor / Antigravity (<code>stdio</code>, recommended)</b></summary>

```json
{
  "mcpServers": {
    "sts2-mcp": {
      "command": "<PATH_TO_REPO>\\server\\.venv\\Scripts\\sts2-mcp.exe",
      "args": [
        "--log-level",
        "WARNING"
      ],
      "env": {
        "STS2_GAME_DIR": "<STS2_GAME_DIR>"
      }
    }
  }
}
```

> If Slay the Spire 2 is installed in a standard Steam library, you can omit the `"env"` block and rely on automatic discovery.

</details>

<details>
<summary><b>VS Code / GitHub Copilot (<code>.vscode/mcp.json</code>)</b></summary>

```json
{
  "servers": {
    "sts2-mcp": {
      "type": "stdio",
      "command": "<PATH_TO_REPO>\\server\\.venv\\Scripts\\sts2-mcp.exe",
      "args": [
        "--log-level",
        "WARNING"
      ]
    }
  }
}
```

</details>

<details>
<summary><b>Streamable HTTP Mode (local / trusted LAN multi-client)</b></summary>

> [!WARNING]
> **Security Note**: `streamable-http` mode is **unauthenticated**. Bind strictly to `127.0.0.1` (default) or a trusted local network only — **never expose it to the public internet** or untrusted networks.

Start a persistent HTTP MCP server:

```powershell
.\server\.venv\Scripts\sts2-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8000 --log-level INFO
```

Then point your MCP client to `http://127.0.0.1:8000/mcp` (`"type": "http"` in VS Code; `"url"` under `mcpServers` in other clients).

</details>

---

## Prompt Examples

Once connected, paste any of these prompts directly into your AI assistant:

### 1. 30-Second Connectivity Smoke Check
> Launch Slay the Spire 2, start an unsaved `IRONCLAD` run with seed `MCPTEST001`, show me my current hand, energy, and enemy intents in `compact` format, and capture an annotated clickable screenshot.

### 2. Custom Character Mod Closed-Loop Regression (`rebuild_and_retest`)
> Run `rebuild_and_retest` on `MyCharacterMod` (`CHARACTER.SAMPLE_HERO`, project `<PATH_TO_MOD>\MyCharacterMod.csproj`): build and deploy it, run offline `api_check` and `pck_audit`, restart the game, audit Harmony conflicts and localization, test all custom cards, and report any orphan-node leaks or runtime errors.

### 3. Declarative Mod Behavior Scenario Verification
> Run the declarative scenario suite at `examples/scenarios/vanilla_ironclad_basics.json` via `sts2_test_flow(flow="run_scenarios")` and summarize every assertion result and event sequence.

### 4. Offline Patch Migration After a Game Update (No Game Launch Required)
> Slay the Spire 2 just updated. Diff the old and new `sts2.dll` filtered against `MyCharacterMod` with `sts2_inspect_code(mode="diff")`, verify `[HarmonyPatch]` targets via `api_check`, decompile any changed methods, and propose exact code fixes.

### 5. Frame-by-Frame VFX Debugging & Low-Token Playthrough
> Enter a combat encounter, pause the scene tree, step forward 3 frames with annotated screenshots to inspect animations, then resume and clear the first 3 floors using `compact` + `diff` state updates and `sts2_events`.

> Clients supporting MCP Prompts can also invoke the 4 built-in templates directly: `test_character_mod`, `diagnose_mod_crash`, `play_sts2_run`, and `migrate_mod_after_game_update`.

---

## Architecture

```mermaid
flowchart TB
    Client["AI / MCP Clients & Automation Scripts<br/>(Claude Desktop / Claude Code / Cursor / VS Code / Antigravity / scripts/)"]

    subgraph ServerLayer["Python FastMCP Server (server/, v0.4.1, MCP SDK v2)"]
        MCP["sts2-mcp CLI & Server<br/>13 Tools · 8 Resources · 4 Prompts<br/>compact / diff / scenario_runner / setup / doctor / init-config"]
        Proc["Process & Config Manager<br/>SteamAppId injection · multi-instance ports · settings.save auto-backup"]
    end

    subgraph OfflineLayer["Offline Analysis Engine (No Game Process Required)"]
        Inspector["Sts2Inspector (.NET 9, v0.4.1)<br/>sts2.dll decompile / callgraph / api-check / diff<br/>Pure C# Godot 4 .pck reader & pck-audit"]
        OfflineFiles["sts2.dll · SlayTheSpire2.pck · Mod DLL/PCK · godot.log"]
    end

    subgraph GameLayer["In-Game C# Bridge Mod (bridge/, .NET 9, 127.0.0.1:15526+)"]
        Http["HttpBridgeServer (Protocol v1.3, 18 Routes)<br/>+ MainThreadDispatcher (CallDeferred) + Mutation Mutex"]
        Core["StateReader · ActionExecutor (18 Actions / wait_for)<br/>EventRecorder (17 CombatHistory) · SnapshotManager · CoopLobbyManager"]
        Debug["SceneInspector (short ref / custom UI / annotated shots) · PerfMonitor<br/>ModDiagnostics (Harmony conflicts) · DevConsole (24 Helpers) & Frame Step"]
    end

    Client <-->|"MCP JSON-RPC<br/>(stdio [default] / streamable-http)"| MCP
    MCP --- Proc
    MCP -->|"Offline CLI subprocess"| Inspector
    Inspector --> OfflineFiles
    MCP <-->|"HTTP/1.1 JSON<br/>(loopback 127.0.0.1 only)"| Http
    Http --> Core
    Http --> Debug
```

<details>
<summary><b>Expand Repository Layout</b></summary>

```text
sts2_mcp/
├── .github/workflows/             # CI (Python 3.10/3.12 + .NET 9 Inspector/xUnit) & tag-driven Release workflows
├── bridge/                        # In-game C# (.NET 9) HTTP Bridge Mod (v0.4.1, Protocol v1.3)
│   ├── Sts2McpBridge.csproj       # Auto-discovers sts2.dll / GodotSharp.dll / 0Harmony.dll
│   ├── Sts2McpBridge.json         # Pure DLL mod manifest (has_dll: true, has_pck: false, affects_gameplay: false)
│   ├── ModEntry.cs                # [ModInitializer] entry, 18 HTTP routes, mutation lock
│   ├── HttpBridgeServer.cs        # Loopback HttpListener, Origin/CSRF guard, standard JSON envelope
│   ├── MainThreadDispatcher.cs    # Safe Godot main-thread CallDeferred marshaller
│   ├── BridgeRuntimeNode.cs       # SceneTree.ProcessFrame controller (frame stepping + ENet tick)
│   ├── CoopLobbyManager.cs        # Local ENet Co-op StartRunLobby host/join/ready lifecycle
│   ├── StateReader.cs             # Full screen/Co-op/combat/overlay/map DTO builder
│   ├── ActionExecutor.cs          # 18 native actions (incl. undo_end_turn, vote_next_act, map voting, wait_for)
│   ├── EventRecorder.cs           # Thread-safe ring buffer (17 CombatHistory + lifecycle + MapPointHistory)
│   ├── PerfMonitor.cs             # Godot Performance.GetMonitor + .NET GC + orphan-node deltas
│   ├── SnapshotManager.cs         # Isolated singleplayer run checkpoint save/load/list/delete (preserves preFinishedRoom)
│   ├── ModDiagnostics.cs          # GET /mod/diagnose: loaded mods, 3-layer loc, Harmony conflicts & reflection audit
│   ├── ReflectionAudit.cs         # Runtime self-check for 55 private sts2.dll reflection bindings (bridge_reflection_audit)
│   ├── DevConsoleBridge.cs        # Native DevConsole + 24 helpers (incl. pause_tree, step_frames, coop_*)
│   ├── CatalogReader.cs           # Runtime ModelDb.All entity discovery (vanilla + all mods)
│   ├── SceneInspector.cs          # Short ref discovery, POST /scene/action, Spine, cropped/annotated shots
│   ├── LogBuffer.cs               # Thread-safe in-memory log & exception ring buffer
│   ├── BridgeConfig.cs            # Environment variables & loopback validation
│   ├── BridgeException.cs         # Canonical HTTP status & protocol error codes
│   ├── GameHelpers.cs             # ModelDb resolution, stable card_0x<hex> IDs & BBCode sanitization
│   └── ProtocolModels.cs          # Protocol v1.3 request/response DTOs
├── server/                        # Python FastMCP Server (v0.4.1, mcp >= 2.0)
│   ├── pyproject.toml             # Package metadata, optional [dev,yaml] extras & `sts2-mcp` entry point
│   ├── src/sts2_mcp/              # server / bridge_client / state_formatter / scenario_runner / doctor / code_inspector / process_manager / config / models / cli
│   └── tests/                     # 83 pytest unit, stdio, compact/diff, scenario_runner, setup/doctor & inspector tests
├── tools/
│   ├── Sts2Inspector/             # Pure .NET 9 offline CLI (v0.4.1): decompile, callgraph, api-check, diff, Godot 4 .pck & pck-audit
│   └── Sts2Inspector.Tests/       # Standalone .NET 9 xUnit suite (13 tests, zero game-file dependency)
├── examples/scenarios/            # Declarative vanilla scenario test suites (Ironclad & Defect)
├── scripts/                       # Standalone verification, Mod QA, benchmark, Co-op, Workshop, sanitization & packaging scripts
│   ├── check_sanitization.py      # Public-repo sanitization, binary guard & 7-file version-sync verifier
│   ├── package_workshop.py        # Steam Workshop pure-DLL stager & 3-rule Mega Crit compliance auditor
│   ├── package_release.py         # Local ZIP packager for Sts2McpBridge + Sts2Inspector + SHA256SUMS.txt
│   ├── run_benchmark.py           # Pluggable-policy multi-seed benchmark harness (heuristic/random/llm/plugin)
│   ├── mod_scenario_runner.py     # Standalone declarative JSON/YAML scenario CLI runner
│   ├── coop_dual_test.py          # Automated dual-instance local ENet Co-op end-to-end test
│   ├── mod_card_tester.py         # Full character/mod card play regression + api-check + leak report
│   ├── auto_play_bot.py           # Zero-LLM deterministic heuristic Spire-climbing bot
│   ├── live_smoke_test.py         # Quick live MCP stdio smoke check
│   └── live_full_suite.py         # Comprehensive live end-to-end integration test suite (v0.4.1 / Protocol v1.3)
├── docs/                          # Protocol v1.3 spec, STS2 v0.111.1 API notes, MCP design benchmark ADR
├── CHANGELOG.md                   # Keep a Changelog history (v0.4.1, v0.4.0, v0.3.0, v0.2.0)
├── AGENTS.md                      # Contributor, protocol-sync, and public-repo sanitization rules
└── LICENSE                        # MIT License
```

</details>

---

## Complete Capability Reference

### Capability Overview (13 Tools · 8 Resources · 4 Prompts)

| Category | Tools | Annotations | Core Capabilities |
| --- | --- | --- | --- |
| **Observation & Events** | `sts2_state`, `sts2_events`, `sts2_logs`, `sts2_catalog` | Read-only | `compact` Markdown & incremental `diff`, 17 combat event types, live + offline crash logs, `ModelDb.All` catalog |
| **Actions & Debugging** | `sts2_act`, `sts2_debug`, `sts2_snapshot` | Stateful / Destructive | 18 native actions (incl. `wait_for`, `undo_end_turn`, `vote_next_act`), 24 helpers (incl. `pause_tree`, `step_frames`, `coop_*`), isolated checkpoints |
| **Scene, Visuals & Perf** | `sts2_scene`, `sts2_screenshot` | Mixed | Short `ref` custom Mod UI control, focus-free cropped/annotated screenshots, FPS/orphan-node/GC leak telemetry |
| **Mod QA & Offline Tools** | `sts2_process`, `sts2_test_flow`, `sts2_inspect_code`, `sts2_assets` | Mixed | Multi-instance build/deploy/launch, `run_scenarios` & `rebuild_and_retest`, offline `diff`/`api_check`/`callgraph`/`pck-audit` |

<details>
<summary><b>Expand All 13 MCP Tools (ToolAnnotations & Key Parameters)</b></summary>

| # | Tool | Annotation | Responsibility & Key Parameters |
| --- | --- | --- | --- |
| 1 | `sts2_process` | `destructive` | Game process lifecycle, C# build/deploy & `settings.save`: `operation` (`status` / `launch` / `stop` / `restart` / `build_and_deploy` / `ensure_mod_enabled`), multi-instance `bridge_port`, structured MSBuild `file:line:col` diagnostics, `Context` progress |
| 2 | `sts2_logs` | `read_only` | Live bridge log ring buffer + offline `godot.log` crash parser (`source`: `bridge` / `godot_file` / `both`, `since_seq`, `level`, `contains`, `category`, `errors_only`) |
| 3 | `sts2_state` | `read_only` | Structured state snapshot & `legal_actions`: `detail` (`summary` / `standard` / `full`), `format` (`json` / `compact`), `diff=True`; covers orbs, Osty pet, incoming damage, enchantments/afflictions/stars, real `CardSelectorPrefs`, `coop_lobby`, and `run.multiplayer` |
| 4 | `sts2_act` | `stateful` | Single or batched native actions (18): `start_run` (default `should_save: false`), `abandon_run`, `continue_run`, `play_card`, `use_potion`, `discard_potion`, `end_turn`, `undo_end_turn` (Co-op), `choose_option`, `choose_cards` (`confirm`/`cancel`), `proceed`, `skip`, `map_move` (supports Co-op voting & `cancel_vote`), `vote_next_act` (Co-op), `open_map`, `close_map`, `wait_idle`, `wait_for` (incl. Co-op predicates such as `map_votes_count_gte`); supports `expected_state_version`, `return_state="compact"`, `return_diff=True` |
| 5 | `sts2_debug` | `destructive` | Native `DevConsole` (`mode="console"`) and 24 debug helpers (`mode="helper"`): `set_timescale`, `spawn_card`, `spawn_relic`, `spawn_potion`, `set_hp`, `set_gold`, `set_energy`, `set_block`, `apply_power`, `kill_all_enemies`, `win_combat`, `start_encounter`, `open_room`, `draw_cards`, `heal_full`, `pause_tree`, `step_frames`, `coop_host`, `coop_join`, `coop_ready`, `coop_set_character`, `coop_disconnect`, `coop_status`, `list_helpers` |
| 6 | `sts2_catalog` | `read_only` | Runtime `ModelDb.All` & loaded mods query (`kind`: `characters` / `cards` / `relics` / `potions` / `powers` / `encounters` / `events` / `monsters` / `acts` / `mods`, `mod_only`, `query`, `character_id`, `limit`, `offset`) |
| 7 | `sts2_scene` | `stateful` | Godot `SceneTree` inspection, interaction & perf: `mode="inspect"` (`clickable_only`, `type_filter`, short `ref`, `global_rect`, Spine animations); `mode="set"` (by `path`/`ref`); `mode="click"\|"focus"\|"hover"\|"set_text"\|"invoke"`; `mode="perf"` (FPS, draw calls, orphan-node & GC deltas) |
| 8 | `sts2_screenshot` | `read_only` | Focus-free GPU `Viewport` PNG capture: full viewport, `crop_node_path` / `crop_rect`, `annotate_clickable=True` / `highlight_paths` off-screen overlays, `max_width` resize, inline `ImageContent` via `return_image=True` |
| 9 | `sts2_test_flow` | `destructive` | 7 turnkey Mod workflows: `verify_mod_loaded`, `launch_and_start_run`, `quick_combat_check`, `audit_mod_localization` (3-layer loc + Harmony conflicts), `card_play_matrix`, `run_scenarios` (declarative JSON/YAML/dict behavior assertions), `rebuild_and_retest` (build → offline `api_check` + `pck_audit` → restart → diagnose → card matrix → perf/event audit) |
| 10 | `sts2_snapshot` | `destructive` | Isolated Run checkpoints (`save` / `load` / `list` / `delete`) stored in `STS2_MCP_SNAPSHOT_DIR` with zero-disk restore |
| 11 | `sts2_inspect_code` | `read_only` | Offline `.NET` assembly analysis (`mode`: `find` / `subclasses` / `members` / `decompile` / `strings` / `refs` / `callgraph` / `api_check` / `diff`), batch `queries`, `target` (`sts2`, mod ID, or `.dll` path) |
| 12 | `sts2_events` | `read_only` | Structured event timeline covering 17 `CombatManager.History` types + lifecycle events (`since_seq`, `limit`, `kind`, `round`, `actor`, `include_run_history=True`) |
| 13 | `sts2_assets` | `read_only` | Offline Godot 4 `.pck` reader & auditor (`mode`: `list` / `search` / `read_text` / `localization` / `check_loc` / `audit`) for base game or custom mod `.pck` archives |

</details>

<details>
<summary><b>Expand All 8 MCP Resources & 4 MCP Prompts</b></summary>

#### MCP Resources (7 static + 1 template)

| URI | MIME Type | Description |
| --- | --- | --- |
| `sts2://health` | `application/json` | Local process status + live Bridge health |
| `sts2://state` | `application/json` | Current game state snapshot (`detail="standard"`) |
| `sts2://events` | `application/json` | Recent combat event timeline and `MapPointHistory` |
| `sts2://perf` | `application/json` | Live Godot performance counters, orphan nodes, and .NET GC telemetry |
| `sts2://logs/errors` | `application/json` | Live Bridge error ring buffer + offline `godot.log` errors/exceptions |
| `sts2://catalog/{kind}` | `application/json` | Runtime `ModelDb` catalog for `{kind}` (resource template) |
| `sts2://docs/protocol` | `text/markdown` | Full Bridge ↔ Server HTTP protocol specification (`docs/protocol.md`) |
| `sts2://docs/api-notes` | `text/markdown` | Verified STS2 `v0.111.1` `sts2.dll` API notes (`docs/sts2-api-notes.md`) |

#### MCP Prompts (4 built-in guides)

- `test_character_mod(mod_id, character_id="", seed="MCPTEST001")` — End-to-end character mod build, localization/Harmony audit, card matrix, Spine/UI screenshots, and leak check.
- `diagnose_mod_crash(mod_id="", symptom="")` — Combined offline `godot.log`, live exception buffer, and assembly decompilation crash triage.
- `play_sts2_run(character_id="IRONCLAD", seed="", goal="complete Act 1")` — Low-token gameplay loop using `compact` + `diff` + `legal_actions`.
- `migrate_mod_after_game_update(mod_id, game_version="")` — Game update migration guide combining `diff`, `api_check`, `callgraph`, and `sts2_assets`.

</details>

<details>
<summary><b>Expand Environment Variables Reference</b></summary>

| Variable | Scope | Default | Description |
| --- | --- | --- | --- |
| `STS2_GAME_DIR` | Bridge(build) / Server / Inspector | Steam auto-discovery | Slay the Spire 2 installation directory override |
| `STS2_DLL` | Server / Inspector | `<STS2_GAME_DIR>\data_sts2_windows_x86_64\sts2.dll` | Explicit `sts2.dll` path |
| `STS2_PCK` | Server / Inspector | `<STS2_GAME_DIR>\SlayTheSpire2.pck` | Explicit base `.pck` path |
| `STS2_APPDATA_DIR` | Server | `%APPDATA%\SlayTheSpire2` | STS2 user data & `godot.log` root |
| `STS2_SETTINGS_PATH` | Server | Latest Steam profile | Explicit `settings.save` path |
| `STS2_STEAM_APP_ID` | Server | `2868840` | `SteamAppId`/`SteamGameId` injected on launch for Workshop mods |
| `STS2_MCP_PORT` | Bridge / Server | `15526` | Bridge localhost HTTP port (supports multi-instance Co-op) |
| `STS2_MCP_HOST` | Bridge | `127.0.0.1` | Bridge bind host (enforced loopback-only) |
| `STS2_MCP_BRIDGE_URL` | Server | `http://127.0.0.1:<port>` | Full Bridge base URL override |
| `STS2_MCP_TIMEOUT_MS` | Bridge | `15000` | Main-thread dispatch timeout (`500..120000` ms) |
| `STS2_MCP_LOG_CAPACITY` | Bridge | `2000` | In-memory log ring buffer size (`100..50000`) |
| `STS2_MCP_SCREENSHOT_DIR` | Bridge / Server | `<repo>\screenshots` or `<temp>\sts2_mcp_screenshots` | Default screenshot output directory |
| `STS2_MCP_SNAPSHOT_DIR` | Bridge / Server | `<temp>\sts2_mcp_snapshots` | Isolated Run checkpoint snapshot directory |
| `STS2_BRIDGE_PROJECT` | Server | `<repo>\bridge\Sts2McpBridge.csproj` | Override Bridge `.csproj` path |
| `STS2_INSPECTOR_EXE` | Server | `<repo>\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe` | Override `Sts2Inspector` executable path |
| `STS2_MCP_HTTP_TIMEOUT_S` | Server | `15.0` | Server-to-Bridge HTTP timeout (seconds) |
| `STS2_MCP_SERVER_HOST` | Server CLI | `127.0.0.1` | Default `streamable-http` / `sse` bind host (unauthenticated — loopback or trusted LAN only) |
| `STS2_MCP_SERVER_PORT` | Server CLI | `8000` | Default `streamable-http` / `sse` bind port |
| `STS2_MCP_LOG_LEVEL` | Server CLI | `WARNING` | `stderr` verbosity (`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`) |
| `STS2_BENCH_LLM_URL` | `run_benchmark.py` | *(unset)* | OpenAI-compatible `/chat/completions` URL for `--policy llm` |
| `STS2_BENCH_LLM_MODEL` | `run_benchmark.py` | *(unset)* | Model name for `--policy llm` |
| `STS2_BENCH_LLM_API_KEY` | `run_benchmark.py` | *(optional)* | Bearer token for `--policy llm` (omit for local unauthenticated endpoints) |

</details>

---

## Standalone Scripts & Offline CLI

Run full test suites, declarative mod scenarios, multi-seed policy benchmarks, dual-instance Co-op checks, and offline analysis straight from the command line (no LLM required):

| Tool / Script | Purpose | Requires Game? | Quick Command |
| --- | --- | :---: | --- |
| **Python Unit & Stdio Tests** | **83** pytest tests covering protocol, compact/diff, scenario runner, Workshop detection, doctor/setup & inspector | No | `.\server\.venv\Scripts\pytest.exe .\server\tests -v` |
| **C# `Sts2Inspector.Tests`** | **13** standalone `.NET 9` xUnit tests (zero game-file dependency: `PckReader`, `PckAuditor`, `AssemblyDiffer`, `ApiChecker`) | No | `dotnet test .\tools\Sts2Inspector.Tests\Sts2Inspector.Tests.csproj -c Release` |
| [`scripts/check_sanitization.py`](./scripts/check_sanitization.py) | Public-repo sanitization (`AGENTS.md`), binary guard & 7-file version-sync checker | No | `.\server\.venv\Scripts\python.exe .\scripts\check_sanitization.py` |
| [`scripts/package_workshop.py`](./scripts/package_workshop.py) | Steam Workshop pure-DLL stager + 3-rule Mega Crit compliance audit (zero `Process`/P/Invoke) | Build only | `.\server\.venv\Scripts\python.exe .\scripts\package_workshop.py --dry-run --json` |
| [`scripts/package_release.py`](./scripts/package_release.py) | Local ZIP packager for `Sts2McpBridge`, `Sts2Inspector`, and `SHA256SUMS.txt` | Build only | `.\server\.venv\Scripts\python.exe .\scripts\package_release.py` |
| [`scripts/mod_scenario_runner.py`](./scripts/mod_scenario_runner.py) | Declarative JSON/YAML card & mod behavior scenario CLI runner | Yes | `.\server\.venv\Scripts\python.exe .\scripts\mod_scenario_runner.py .\examples\scenarios\vanilla_ironclad_basics.json --timescale 4.0 --launch --stop-on-exit` |
| [`scripts/run_benchmark.py`](./scripts/run_benchmark.py) | Pluggable-policy multi-seed Spire-climbing benchmark + JSON/compact/diff token savings | Yes | `.\server\.venv\Scripts\python.exe .\scripts\run_benchmark.py --policy heuristic --characters IRONCLAD --seeds BENCH01,BENCH02 --max-floors 17 --use-compact --use-diff --launch --stop-on-exit` |
| [`scripts/coop_dual_test.py`](./scripts/coop_dual_test.py) | Automated dual-instance local ENet Co-op end-to-end verification | Yes (x2) | `.\server\.venv\Scripts\python.exe .\scripts\coop_dual_test.py --stop-on-exit` |
| [`scripts/mod_card_tester.py`](./scripts/mod_card_tester.py) | Full character/mod card play regression + `api-check` + Harmony + orphan leak report | Yes | `.\server\.venv\Scripts\python.exe .\scripts\mod_card_tester.py --character IRONCLAD --max-cards 15 --timescale 4.0` |
| [`scripts/auto_play_bot.py`](./scripts/auto_play_bot.py) | Deterministic zero-LLM heuristic player bot with `/events` telemetry | Yes | `.\server\.venv\Scripts\python.exe .\scripts\auto_play_bot.py --character IRONCLAD --max-floors 5 --use-compact --launch --stop-on-exit` |
| [`scripts/live_smoke_test.py`](./scripts/live_smoke_test.py) / [`live_full_suite.py`](./scripts/live_full_suite.py) | Live MCP stdio smoke & full end-to-end integration test suites | Yes | `.\server\.venv\Scripts\python.exe .\scripts\live_full_suite.py --timescale 3.0` |
| [`Sts2Inspector`](./tools/Sts2Inspector/Program.cs) | Offline `.dll` decompile / `diff` / `api-check` / `callgraph` & `.pck` / `pck-audit` CLI | No | `.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe --help` |

<details>
<summary><b>Expand Detailed CLI Examples (Scenarios, Benchmarks, Co-op & Sts2Inspector)</b></summary>

#### Declarative Scenario Runner

```powershell
# Run all suites under examples/scenarios/ filtered by tag, halting on first failure
.\server\.venv\Scripts\python.exe .\scripts\mod_scenario_runner.py `
  .\examples\scenarios --tag combat --fail-fast --timescale 4.0 --output-dir reports/scenarios
```

#### Pluggable Multi-Seed Benchmark Harness

```powershell
# Compare random baseline vs heuristic vs custom policy class
.\server\.venv\Scripts\python.exe .\scripts\run_benchmark.py `
  --policy random --characters IRONCLAD --seed-count 3 --max-floors 10 --use-compact --use-diff

# Evaluate an OpenAI-compatible LLM endpoint (configured purely via env vars)
$env:STS2_BENCH_LLM_URL = "http://127.0.0.1:11434/v1/chat/completions"
$env:STS2_BENCH_LLM_MODEL = "qwen2.5:14b"
.\server\.venv\Scripts\python.exe .\scripts\run_benchmark.py `
  --policy llm --characters IRONCLAD --seeds BENCH01 --max-floors 5 --use-compact --use-diff

# Load a custom Python policy plugin (`class MyPolicy(BasePolicy)`):
.\server\.venv\Scripts\python.exe .\scripts\run_benchmark.py `
  --policy path/to/my_policy.py:MyPolicy --characters IRONCLAD --seeds BENCH01
```

#### Local Dual-Instance ENet Co-op Verification

```powershell
# Auto-launch Host (port 15526, IRONCLAD) and Client (port 15527, DEFECT), verify lobby,
# map voting, end_turn waiting, undo_end_turn, turn advancement, and clean teardown:
.\server\.venv\Scripts\python.exe .\scripts\coop_dual_test.py `
  --host-port 15526 --client-port 15527 --enet-port 33771 --seed COOPTEST01 --stop-on-exit
```

#### `Sts2Inspector` Offline CLI Commands

```powershell
# Search types, subclasses, members, and decompile methods
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe find CombatManager
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe subclasses CardModel
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe decompile MegaCrit.Sts2.Core.Models.CardModel::IsValidTarget

# Callgraph (auto-folds async state machines), API drift check & cross-version assembly diff
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe callgraph CombatManager::SetUpCombat --direction both --depth 2 --json
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe api-check ".\bridge\bin\Release\Sts2McpBridge.dll"
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe diff "<OLD_STS2_DLL>" "<NEW_STS2_DLL>" --mod "<MOD_DLL>" --json

# Pure C# Godot 4 .pck inspection & integrity/localization audit
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-list localization/eng --max 50
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-loc STRIKE --lang eng --json
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-audit --pck "<MOD_PCK>" --base-pck "<STS2_PCK>" --json
```

</details>

---

## CI, Releases, Steam Workshop & Sanitization Guarantees

- **Continuous Integration ([`.github/workflows/ci.yml`](./.github/workflows/ci.yml))**: Runs on every push to `main` and every pull request across `ubuntu-latest` and `windows-latest`:
  - Python `3.10` & `3.12`: installs `./server[dev]`, runs all **83** `pytest server/tests -v` tests, syntax-checks every `scripts/*.py` with `python -W error -m py_compile`, and enforces `scripts/check_sanitization.py`.
  - `.NET 9`: builds `Sts2Inspector` in `Release`, runs all **13** `dotnet test ./tools/Sts2Inspector.Tests/Sts2Inspector.Tests.csproj -c Release` unit tests (zero game-file dependency), and smoke-tests `Sts2Inspector --help`.
- **Automated Releases ([`.github/workflows/release.yml`](./.github/workflows/release.yml))**: Triggered on `v*` tags with strict `$LASTEXITCODE` checks and a Tag-vs-Repo version consistency gate; runs full test suites, builds Python `sdist`/`wheel`, `Sts2Inspector` (`net9` + self-contained `win-x64`), and version-scoped `SHA256SUMS.txt`, and creates a Draft GitHub Release with notes extracted from [`CHANGELOG.md`](./CHANGELOG.md). Because `Sts2McpBridge.dll` compiles against the proprietary local `sts2.dll`, maintainers package `Sts2McpBridge-v<ver>.zip` locally via `scripts/package_release.py` and stage compliant Steam Workshop packages via `scripts/package_workshop.py`.
- **Public-Repo Sanitization (`AGENTS.md` + `scripts/check_sanitization.py`)**: Guarantees zero hardcoded personal/local paths, usernames, Steam64 IDs, private keys, personal mod references, or generated artifacts (`.png`, `.log`, `.dll`, `.exe`, `.pck`, `.zip`, `.whl`, `.pdb`, `settings.save*`, `reports/`, `screenshots/`) and enforces exact version parity across all 7 component/protocol files.

---

## Troubleshooting

<details>
<summary><b>1. Cannot locate Slay the Spire 2 or <code>sts2.dll</code> / <code>SlayTheSpire2.pck</code></b></summary>

Run `.\server\.venv\Scripts\sts2-mcp.exe doctor` to inspect auto-discovery. For custom installs, set `STS2_GAME_DIR="<STS2_GAME_DIR>"` (or pass `-p:Sts2GameDir="<STS2_GAME_DIR>"` to `dotnet build`), or override `STS2_DLL` / `STS2_PCK` directly.

</details>

<details>
<summary><b>2. Game is running, but <code>http://127.0.0.1:15526</code> is unreachable</b></summary>

1. Verify you subscribed to **STS2 MCP Bridge** on Steam Workshop or ran `sts2-mcp setup --build` so `<STS2_GAME_DIR>\mods\Sts2McpBridge\` contains both `Sts2McpBridge.dll` and `Sts2McpBridge.json`. If both Workshop and local copies exist, run `sts2-mcp doctor` and remove one to avoid a duplicate mod conflict.
2. Confirm `mod_settings.mods_enabled` is `true` and `Sts2McpBridge` is enabled in `settings.save`.
3. If port `15526` is in use (or when running dual-instance Co-op), override `STS2_MCP_PORT` or pass `bridge_port=15527` to `sts2_process(operation="launch")`.

</details>

<details>
<summary><b>3. Steam Workshop mods do not load when launched directly</b></summary>

Ensure the Steam client is running and signed in, and launch via `sts2_process(operation="launch")` (which injects `SteamAppId=2868840` and `SteamGameId=2868840` automatically).

</details>

<details>
<summary><b>4. Background screenshots look blank or glitchy on a specific GPU driver</b></summary>

`sts2_process(operation="launch")` defaults to `renderer="vulkan"`. Try switching to `renderer="d3d12"` or `renderer="opengl3"`.

</details>

<details>
<summary><b>5. Game crashes on startup before the HTTP Bridge initializes</b></summary>

Use offline diagnostics immediately: call `sts2_logs(source="godot_file", errors_only=True)` to inspect grouped stack traces, then run `sts2_inspect_code(mode="api_check", target="<ModId>")` and `sts2_assets(mode="audit", target="<ModId>")`.

</details>

---

## Documentation & Verification Commands

- **[CHANGELOG.md](./CHANGELOG.md)** — Full version history (`v0.4.1`, `v0.4.0`, `v0.3.0`, `v0.2.0`)
- **[docs/protocol.md](./docs/protocol.md)** — Bridge ↔ Server HTTP JSON protocol specification (`v1.3`, 18 routes)
- **[docs/sts2-api-notes.md](./docs/sts2-api-notes.md)** — Verified Slay the Spire 2 `v0.111.1` `sts2.dll` API reference
- **[docs/mcp-design-benchmark.md](./docs/mcp-design-benchmark.md)** — Benchmark of 13 reference MCP servers & architecture ADR
- **[server/README.md](./server/README.md)** — Python MCP Server installation, CLI & test reference
- **[AGENTS.md](./AGENTS.md)** — Contribution, protocol-alignment & sanitization standards

```powershell
# Verification commands (repository root, Windows PowerShell 5.1)
dotnet build .\bridge\Sts2McpBridge.csproj -c Release
dotnet build .\tools\Sts2Inspector\Sts2Inspector.csproj -c Release
dotnet test .\tools\Sts2Inspector.Tests\Sts2Inspector.Tests.csproj -c Release
.\server\.venv\Scripts\pytest.exe .\server\tests -v
.\server\.venv\Scripts\python.exe -W error -m py_compile (Get-ChildItem .\scripts\*.py | ForEach-Object FullName)
.\server\.venv\Scripts\python.exe .\scripts\check_sanitization.py
.\server\.venv\Scripts\python.exe .\scripts\package_workshop.py --dry-run --skip-build --json
```

---

## License & Acknowledgements

Licensed under the **[MIT License](./LICENSE)**.

Thanks to [Mega Crit](https://www.megacrit.com/) (Slay the Spire 2), [Godot Engine](https://godotengine.org/), [Harmony](https://github.com/pardeike/Harmony), [ICSharpCode.Decompiler](https://github.com/icsharpcode/ILSpy), and the [Model Context Protocol](https://modelcontextprotocol.io/) community.
