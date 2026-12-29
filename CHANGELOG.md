# Changelog

All notable changes to **STS2 MCP** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.1] - 2026-12-29

### Added

- **Steam Workshop Compliance, First-Class Detection & Packager**
  - Added [`scripts/package_workshop.py`](./scripts/package_workshop.py) to stage clean `megacrit/sts2-mod-uploader` workspaces (`content/Sts2McpBridge.dll`, `content/Sts2McpBridge.json`, `workshop.json`, optional `<= 1 MB` preview) and enforce an automated 3-rule Mega Crit Workshop Compliance Audit (strict `.dll`/`.json` allowlist, manifest validation, and `Sts2Inspector refs` + PE metadata binary scan asserting zero `System.Diagnostics.Process`, `DllImportAttribute`, or `NativeLibrary` references).
  - Added first-class Steam Workshop discovery across Steam libraries (`libraryfolders.vdf`) in `ServerConfig`, `sts2-mcp doctor`, and `Sts2Inspector` resolution: `doctor` now passes on either `steam_workshop` or local `mods_directory` installs and warns with remediation when a duplicate dual-install conflict (`both`) is detected.
  - Updated `Sts2McpBridge.json` author to `just1cez` with Steam Workshop–ready metadata (`has_dll: true`, `has_pck: false`, `affects_gameplay: false`).
- **Bridge Runtime Private-Reflection Self-Check (`ReflectionAudit`)**
  - Added `bridge/ReflectionAudit.cs` exposed via `GET /mod/diagnose` as additive `bridge_reflection_audit` (`{ ok, checked_count, missing[] }`), verifying all 55 private `BindingFlags.NonPublic` reflection bindings against `sts2.dll` at runtime.
- **Standalone `.NET 9` C# Unit Test Suite (`Sts2Inspector.Tests`)**
  - Added pure `.NET 9` xUnit test project `tools/Sts2Inspector.Tests/` (**13 unit tests**, zero game-file dependency via `PersistedAssemblyBuilder`, collectible `AssemblyLoadContext`, and synthetic GDPC v2/v3 `.pck` builders) covering `PckReader`, `PckAuditor`, `AssemblyDiffer`, and `ApiChecker`.
  - Expanded Python `pytest` test suite from 68 to **83 tests**.

### Fixed

- **Bridge P0 Correctness, Race & Liveness Hardening (`bridge/`)**
  - Removed `System.Diagnostics.Process` dependency from `PerfMonitor.cs` in favor of `System.Environment.WorkingSet` for full Steam Workshop compliance.
  - Fixed `victory` vs `game_over` detection (`NGameOverScreen._history.Win` with fallbacks), `hand_select` card filtering (`holder.Visible` + `_currentSelectionFilter`), `choose_cards` duplicate-index and `_prefs.Cancelable` validation, `choose_option` overlay/`hand_select` guards (preventing fallthrough to underlying room controls), `skip` on `hand_select` and `MinSelect == 0` grid screens, `map.is_travel_enabled` gating on `map_move` & legal actions, `map_move(cancel_vote=true)` singleplayer rejection, `vote_next_act` boss/synchronizer guards, and Co-op `end_turn` settlement when combat ends.
  - Fixed `NTreasureRoom.OpenChest()` async race condition (`IsTreasureRelicCollectionReady` + `IsIdleOnMainThread` mid-open/mid-award guards).
  - Hardened `SnapshotManager`: preserved `preFinishedRoom` when `CurrentRoom.IsPreFinished == true`, enforced singleplayer-only (`409 ILLEGAL_ACTION` on multiplayer runs/snapshots), disconnected active `CoopLobbyManager` before loading, and cleaned up partial load failures.
  - Stabilized `card.instance_id` using per-object identity hash (`card_0x<hex>` via `RuntimeHelpers.GetHashCode`), fixed `combat.allies` teammate character IDs, fixed `ModDiagnostics` to audit only `ModLoadState.Loaded` mods when `mod_id` is omitted (so disabled mods do not falsely fail `healthy`), added `_lobbyGeneration` race guard in `CoopLobbyManager`, fixed `step_frames` timeout recovery and `pause_tree(paused: false)` mutation-gate bypass, wrapped `POST /scene/set` / `POST /snapshot/save` / `DELETE /snapshot` in `MutationGate`, and fixed `POST /screenshot` to downscale before drawing annotations so bounding boxes stay crisp at output resolution.
  - Exempted `GET /health` and `GET /logs` from the HTTP concurrency gate to prevent starvation under load and drained in-flight HTTP tasks before shutdown disposal.
- **Python MCP Server P0 Hardening (`server/`)**
  - Fixed `sts2_test_flow(flow="rebuild_and_retest")` Windows DLL lock failures by building with `deploy=False`, running offline `api_check` + `pck_audit` on `bin/Release/` before stopping the game, then stopping, deploying via `deploy_built_files` (with `DEPLOY_IO_ERROR` handling), and relaunching.
  - Fixed multi-instance `bridge_port` targeting in `sts2_process` (`launch`/`stop`/`restart` + `allow_multiple`) so stopping one instance targets its port PID and never kills sibling Co-op instances.
  - Set `trust_env=False` on localhost `BridgeClient` and `doctor` `/health` probes to bypass Windows VPN/system proxies while preserving proxy support for remote GitHub release downloads.
  - Scoped `state_cache` per MCP session (64-entry LRU) with invalidation across mutating/failed calls, and made `diff=True` non-lossy by emitting updated `potions`, `orbs`, `allies`, `coop_lobby.last_error`, `connected_player_ids`, and Co-op `teammate_deltas`.
  - Fixed false-positive pass masks in `scenario_runner` (cross-case run isolation, `finally` timescale restoration, `console` `data.success` checks, `bridge.logs()` failure checks on `zero_errors`, strict assertion key validation) and `card_play_matrix` (`bridge.state()`/`logs()` failure detection).
  - Preserved non-matching mod sources in `ensure_mod_enabled` without forcing `mods_enabled=True` when disabling, and added graceful wheel packaging (`[tool.setuptools.package-data]`) and doc fallbacks for `sts2://docs/*`.
- **Offline Inspector, Scripts & CI/Release Hardening (`tools/`, `scripts/`, `.github/`)**
  - Fixed `Sts2Inspector`: trailing-NUL handling in `PckReader` for Godot 4 `.import` files; `ApiChecker` virtual/abstract `override` and unimplemented abstract/interface drift checks, accessibility enforcement, string-typed `[HarmonyPatch]` constructors, and `ambiguous_target_overload` detection; `AssemblyDiffer` newly-added abstract members, `parameter_renamed`, parameter defaults, and generic variance/constraint changes; `PckAuditor` real Spine `"skeleton"` JSON checks so unrelated `.json` files no longer mask `spine_skeleton_missing`; `--dll` argument ordering and `sts2.dll` search paths.
  - Fixed silent `GET /logs` error-audit bypass across `coop_dual_test.py`, `auto_play_bot.py`, `mod_card_tester.py`, and `run_benchmark.py`; fixed `package_release.py` extract path (`<STS2_GAME_DIR>/mods/`) and version-scoped `SHA256SUMS.txt`; fixed `mod_scenario_runner.py` timescale restoration & `--tag` exit code; fixed `run_benchmark.py` plugin `sys.modules` registration and `--use-diff` LLM prompt token accounting.
  - Hardened `.github/workflows/ci.yml` (added `dotnet test Sts2Inspector.Tests` across Ubuntu & Windows) and `.github/workflows/release.yml` (`$ErrorActionPreference = 'Stop'`, `$PSNativeCommandUseErrorActionPreference = $true`, explicit `$LASTEXITCODE` checks, Tag-vs-Repo version consistency gate, `draft: true`, scoped `SHA256SUMS.txt`, and rooted `Sts2Inspector/` zip).

### Security

- Guarded `stackalloc` in `GameHelpers.NormalizeIdentifier` (`<= 256` chars), blocked all leading-`_` Godot lifecycle overrides (`_Notification`, `_ExitTree`, etc.) and dangerous `NGame`/`Node`/`Window` methods in `POST /scene/action` `invoke`, rejected `Sec-Fetch-Site: same-site` on mutating bridge routes, and hardened `POST /screenshot` path validation (`.png`-only, no `..`, no NTFS ADS `:`, confined explicit directories).
- Strictly confined `read_godot_log` within `logs_dir.resolve()` (rejecting `..` traversal and outside paths with `FORBIDDEN`/`INVALID_ARGUMENT`).
- Hardened `sts2-mcp setup` (`install_bridge`) with semver `release_tag` validation, HTTPS enforcement, 25 MiB download & uncompressed zip-bomb limits, `--sha256`, and automatic `SHA256SUMS.txt` verification (`CHECKSUM_MISMATCH`).
- Hardened `scripts/check_sanitization.py` to reject tracked binary artifacts (`.dll`, `.exe`, `.pck`, `.zip`, `.whl`, `.pdb`) and hardcoded Steam library drive paths.

### Changed

- Synchronized `Sts2McpBridge`, `sts2-mcp` Python Server, and `Sts2Inspector` versions to `0.4.1` (HTTP Protocol remains `v1.3`).
- Unified `README.md` and `README_EN.md` onboarding into clean Steam Workshop / Prebuilt vs From-Source tracks, added explicit Windows x64 prerequisites and `streamable-http` authentication warning, documented all 8 `doctor` checks, and synced `docs/protocol.md` and `server/README.md`.

---

## [0.4.0] - 2026-12-26

### Added

- **Local ENet Co-op Multiplayer Automation (Protocol v1.3)**
  - Added `CoopLobbyManager` in `Sts2McpBridge` with 6 debug helpers (`coop_host`, `coop_join`, `coop_ready`, `coop_set_character`, `coop_disconnect`, `coop_status`) to host, join, ready up, and manage local ENet Co-op lobbies without overwriting real save slots (`should_save: false` default).
  - Added native `undo_end_turn` combat action, Co-op map-vote synchronization in `map_move`, and `map_votes_count_gte` predicate in `wait_for`.
  - Extended `GET /state` and `format="compact"` Markdown rendering with `screen="coop_lobby"`, `coop_lobby` lobby metadata, and `run.multiplayer` telemetry (`net_type`, `local_net_id`, `connected_player_ids`, `map_votes`, `event_is_shared`, `event_votes`, `treasure_votes`, `act_change_waiting`, `combat_ready_to_end_turn`, and `waiting_for_teammates_end_turn`).
  - Added automated dual-instance end-to-end Co-op test script [`scripts/coop_dual_test.py`](./scripts/coop_dual_test.py).
- **Declarative Mod & Card Scenario Assertion Framework**
  - Added `sts2_mcp.scenario_runner` (`load_scenario_suite`, `evaluate_assertions`, `run_scenario_suite`, `render_scenario_markdown`) supporting JSON and optional YAML suites with smart `card_id` / `potion_id` resolution, before/after state deltas, power checks, `/events` presence & causal ordering (`events_contain`, `events_order`), `zero_errors`, and `/perf` `max_orphan_delta`.
  - Added `flow="run_scenarios"` to `sts2_test_flow` and standalone CLI runner [`scripts/mod_scenario_runner.py`](./scripts/mod_scenario_runner.py) (supporting `--tag`, `--fail-fast`, `--json`, and directory discovery).
  - Added vanilla example scenario suites under `examples/scenarios/` (`vanilla_ironclad_basics.json`, `vanilla_defect_orbs.json`).
- **Offline Assembly Diff & Godot `.pck` Integrity Auditing (`Sts2Inspector`)**
  - Added `Sts2Inspector diff <old.dll> <new.dll>` (exposed via `sts2_inspect_code(mode="diff")`) to identify breaking API changes between Slay the Spire 2 versions, with optional `--mod <mod.dll>` impact filtering.
  - Added `Sts2Inspector pck-audit` (exposed via `sts2_assets(mode="audit")`) to audit Godot 4 `.pck` integrity, SmartFormat localization syntax, and missing/broken resource references offline.
  - Integrated offline `pck_audit` alongside `api_check` into `sts2_test_flow(flow="rebuild_and_retest")`.
- **One-Command Onboarding CLI (`sts2-mcp setup`)**
  - Added `sts2-mcp setup` (alias: `sts2-mcp install-bridge`) supporting `--build`, `--from-zip`, `--from-url`, `--release-tag`, `--enable-mod/--no-enable-mod`, `--dry-run`, and `--json`.
- **Pluggable Multi-Seed Benchmark Harness**
  - Added [`scripts/run_benchmark.py`](./scripts/run_benchmark.py) with `BasePolicy`, built-in `HeuristicPolicy`, seeded `RandomLegalPolicy`, OpenAI-compatible HTTP `OpenAICompatiblePolicy` (`--policy llm` via `STS2_BENCH_LLM_*`), and dynamic `module_or_file:ClassName` plugin loading.
  - Reports per-seed and aggregate climb outcomes, `/events` combat telemetry, and exact raw JSON vs `compact` Markdown vs `compact+diff` character and estimated token savings (%).
- **CI, Automated Releases & Public-Repo Guardrails**
  - Added GitHub Actions CI (`.github/workflows/ci.yml`) running `pytest`, script `py_compile -W error`, `check_sanitization.py` across Python 3.10/3.12 on Ubuntu & Windows, and building/smoke-testing `Sts2Inspector` on .NET 9.
  - Added tag-driven GitHub Release workflow (`.github/workflows/release.yml`) building Python `sdist`/`wheel`, `Sts2Inspector` (`net9` + `win-x64`), and `SHA256SUMS.txt`.
  - Added [`scripts/check_sanitization.py`](./scripts/check_sanitization.py) (public-repo path/SteamID/artifact sanitization + 7-file version sync checker) and [`scripts/package_release.py`](./scripts/package_release.py) (local Bridge + Inspector release packager).
- **Documentation**
  - Added full English documentation ([`README_EN.md`](./README_EN.md)) and this `CHANGELOG.md`.

### Changed

- Upgraded HTTP Bridge Protocol from `v1.2` to `v1.3` (backward-compatible superset of `v1.2`).
- Synchronized `Sts2McpBridge`, `sts2-mcp` Python Server, and `Sts2Inspector` versions to `0.4.0`.

---

## [0.3.0] - 2026-12-18

### Added

- **Protocol v1.2 & Token-Efficient Perception**
  - Added `format="compact"` dense Markdown rendering (65%–94% payload reduction) and session-cached incremental `diff=True` state deltas in `sts2_state` and `sts2_act`.
  - Added `GET /events` (`sts2_events`) recording all 17 strongly-typed `CombatManager.History` combat events, run/combat lifecycle transitions, and `MapPointHistory`.
  - Added `GET /perf` (`sts2_scene(mode="perf")`) exposing Godot `Performance.GetMonitor`, draw calls, VRAM, orphan-node baseline deltas, and .NET GC heap telemetry.
  - Added `POST /scene/action` (`click`, `focus`, `hover`, `set_text`, safe `invoke`), short node handles (`ref`), `clickable_only` filtering, off-screen `annotate_clickable` / `highlight_paths` screenshot overlays, and `pause_tree` / `step_frames` frame-stepping helpers.
- **Offline `.dll` & Godot 4 `.pck` Analysis (`Sts2Inspector`)**
  - Added pure C# `.NET 9` Godot 4 `GDPC` `.pck` reader (`pck-list`, `pck-search`, `pck-read`, `pck-loc`) and exposed it via `sts2_assets`.
  - Added offline Mod API-drift & `[HarmonyPatch]` checker (`api-check`) and async-folding IL `callgraph` traversal to `Sts2Inspector` and `sts2_inspect_code`.
- **MCP SDK v2 Engineering & Closed-Loop Mod Workflows**
  - Upgraded Python server to MCP SDK v2 (`mcp>=2.0.0`) with full `ToolAnnotations`, `structuredContent`, `Context` progress streaming, 13 Tools / 8 Resources / 4 Prompts, and `streamable-http` transport.
  - Added `sts2-mcp doctor` (7-point read-only environment preflight) and `sts2-mcp init-config` (client config generator for Claude Desktop, Claude Code, Cursor, VS Code, and Antigravity).
  - Added `rebuild_and_retest` closed-loop Mod workflow, Harmony multi-mod conflict auditing in `/mod/diagnose`, and structured MSBuild `file:line:col` diagnostics.
  - Added deterministic zero-LLM `scripts/auto_play_bot.py` and upgraded `scripts/mod_card_tester.py`, `scripts/live_full_suite.py`, `AGENTS.md`, and `docs/mcp-design-benchmark.md`.

---

## [0.2.0] - 2026-12-10

### Added

- Initial release of **STS2 MCP**:
  - In-game C# `.NET 9` `Sts2McpBridge` mod (`HttpBridgeServer` loopback-only listener, `MainThreadDispatcher`, `StateReader`, `ActionExecutor`, `DevConsoleBridge`, `CatalogReader`, `SceneInspector`, `SnapshotManager`, `ModDiagnostics`, and `LogBuffer`).
  - Python FastMCP server (`sts2-mcp`) with process lifecycle management (`SteamAppId` injection, safe `settings.save` backup, offline `godot.log` parser), save-slot isolation (`should_save: false`), and isolated run checkpoints.
  - Offline `.NET 9` `Sts2Inspector` CLI (`find`, `subclasses`, `members`, `decompile`, `strings`, `refs`) powered by `ICSharpCode.Decompiler`.
  - Canonical HTTP protocol specification (`docs/protocol.md`), STS2 `v0.111.1` verified API notes (`docs/sts2-api-notes.md`), and live smoke/full test scripts.
