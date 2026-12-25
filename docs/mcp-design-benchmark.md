# Application MCP Design Benchmark & `sts2_mcp` v0.3.0 Architecture Roadmap

> **Status:** Implemented in `sts2_mcp` v0.3.0 (HTTP Protocol `v1.2`). Retained below as the architectural benchmark and design record.
>
> **Purpose:** Benchmark leading application, browser, game-engine, reverse-engineering, and Slay the Spire 2 MCP servers across the 2025–2026 ecosystem, contrast them against `sts2_mcp` v0.2.0 (HTTP Protocol `v1.1`), and define a lean, high-impact **v0.3.0** upgrade blueprint for both **mod developers** and **autonomous gameplay agents**.
>
> **Design North Star:** Maximize diagnostic depth, token efficiency, and protocol polish while keeping the MCP tool surface **lean (12–14 cohesive tools)** — avoiding the 50–150 tool schema-bloat anti-pattern.

---

## 1. Current Baseline: What `sts2_mcp` v0.2.0 Already Does Well

Before adopting new patterns, we anchor our comparison to what is already shipped and verified in `sts2_mcp` v0.2.0 (`docs/protocol.md` v1.1, `bridge/` v0.2.0, `server/` v0.2.0, `tools/Sts2Inspector`, `scripts/`):

| Capability Area | Already in `sts2_mcp` v0.2.0 | Genuine Gaps / Upgrade Opportunities |
| --- | --- | --- |
| **Tool Surface Ergonomics** | 11 cohesive tools, 6 resources, 3 prompts; `stdio` + `streamable-http`; stderr-only logging. | Missing MCP SDK v2 `ToolAnnotations`, `structuredContent` / `output_schema`, and `Context` progress/log notifications (`report_progress`, `info`). |
| **Gameplay & State** | Full room/overlay/combat state (`orbs`, `allies`/Osty, `incoming_damage`, `star_cost`, `enchantment`, `affliction`, 5 card-select screens); 15 native actions; batching + `expected_state_version` optimistic lock + `wait_for_idle`. | Verbose JSON-only state repeats static descriptions every turn; no compact token-efficient text/Markdown view; no incremental state diff; no declarative `wait_for` predicates; no structured combat/run event history; no co-op teammate fields. |
| **Save Isolation & Checkpoints** | `should_save: false` default + isolated `sts2_snapshot` (`save`/`load`/`list`/`delete` in `STS2_MCP_SNAPSHOT_DIR`). | No combined rebuild-deploy-restart-snapshot-retest workflow for rapid mod iteration. |
| **Scene & Visual Debugging** | Live Godot `SceneTree` inspection (`global_rect`, full Spine `animations` list), safe `POST /scene/set` (including Spine animation switching), focusless GPU `Viewport` PNG screenshots (`crop_node_path`, `crop_rect`, inline `ImageContent`). | No short `ref` handles or clickable-only filtering; cannot click/invoke custom mod UI nodes or arbitrary controls; no visual bounding-box / ref overlay annotation on screenshots; no frame pause/stepping for transient VFX/animations. |
| **Mod Diagnostics & Perf** | `GET /mod/diagnose` (load status, entity counts, 3-layer localization/SmartFormat audit); live ring-buffer logs + offline `godot.log` parsing. | No Godot runtime performance/memory/orphan-node leak monitors; no live Harmony patch & multi-mod conflict audit. |
| **Offline Code & Asset Inspection** | `Sts2Inspector.exe` (`find`, `subclasses`, `members`, `decompile`, `strings`, `refs`) on `sts2.dll` or any mod DLL. | Cannot inspect Godot `.pck` archives (localization JSONs, scenes, Spine assets, shaders); no call-graph / caller-callee traversal; no batch queries; no offline **API-drift / Harmony target verifier** across game patches. |
| **CLI & Onboarding UX** | Auto-discovers Steam `libraryfolders.vdf` & settings; `sts2-mcp` CLI starts stdio/HTTP server. | No `sts2-mcp doctor` preflight diagnostics or `sts2-mcp init-config` generator for MCP clients. |

---

## 2. Ecosystem Benchmark Matrix

We studied **13 leading application MCP servers** across 5 categories to extract their highest-leverage patterns and explicitly evaluate what to **adopt**, **adapt**, or **avoid**.

| Category & Project | Architecture | Tool Count / Style | Signature Design Patterns | `sts2_mcp` v0.2.0 Status | v0.3.0 Action |
| --- | --- | --- | --- | --- | --- |
| **Browser:** `microsoft/playwright-mcp` | Node MCP -> Playwright | ~20–25 core + opt-in `--caps` | **Accessibility YAML snapshot + short element `ref`s** (`e1`, `e2`); `browser_wait_for` declarative conditions; `browser_console_messages` & network timelines; explicit `ToolAnnotations` (`readOnlyHint`, `destructiveHint`). | Partial (structured JSON state + logs; no compact YAML/MD, no `ref`s, no `wait_for`, no `ToolAnnotations`). | **Adopt:** Compact text state, scene node `ref`s, declarative `wait_for`, full `ToolAnnotations`. |
| **DevTools:** `ChromeDevTools/chrome-devtools-mcp` | Node MCP -> CDP / Puppeteer | ~25 grouped (Nav, Debug, Net, Perf) | **Actionable performance traces** (summarized bottlenecks, not raw dumps); **Issues panel** heuristics; source-mapped error stacks; `--autoConnect` to live running session; `take_snapshot` with `uid`s. | Partial (auto-attaches to running bridge; raw logs & loc audit; no runtime perf/leak summary). | **Adopt:** `GET /perf` Godot telemetry + orphan-node leak diff; Harmony patch conflict issues in `/mod/diagnose`. |
| **Game Engine:** `CoplayDev/unity-mcp` | Python FastMCP <-> WebSocket <-> Unity C# Main-Thread | ~48 tools + ~25 resources | Clean 3-layer main-thread dispatcher; compile/reload feedback loop; Unity Profiler & test-runner integration; Undo/transaction batching. | Strong match (3-layer FastMCP + HTTP + main-thread C# bridge + MSBuild structured diagnostics + snapshots). | **Adopt:** Runtime perf telemetry + single-call `rebuild_and_retest` closed loop. |
| **Game Engine:** `IvanMurzak/Unity-MCP` & `Godot-MCP` | Relay/IPC <-> Engine Plugin | Dynamic / RQL (`query`, `mutate`, `schema`) | **C# Reflection & `ReflectionConverter<T>`** for generic object/property inspection & method invocation without 100s of rigid wrappers; query-driven mutation batching. | Partial (`sts2_scene` inspects fixed props & sets basic fields; cannot invoke methods or click arbitrary UI). | **Adapt:** Safe allowlisted `POST /scene/action` (click UI controls + bounded node method invoke) without unsafe arbitrary code execution. |
| **Game Engine:** `Coding-Solo/godot-mcp` & `godot-mcp-runtime` | Node MCP <-> Godot Runtime / Addon | ~15–30 tools | **Live SceneTree UI discovery & click simulation**; runtime debug/error stream; live visual verification loop; pause & frame-stepping in engine debuggers. | Strong scene read + focusless screenshot; missing generic UI click & pause/frame-step. | **Adopt:** `clickable_only` scene discovery + `ForceClick` on any node + `pause_tree` / `step_frames` helpers. |
| **Game Engine:** Unreal MCP | Registry-based C++ Plugin | Action-parameterized hub | Compact action registry avoiding tool explosion; Editor stats/profiler queries; automation test runner integration. | Strong match (cohesive action-dispatched tools: `sts2_act`, `sts2_debug`, `sts2_process`). | **Keep:** Preserve action-hub cohesion (12–14 tools total). |
| **Reverse Eng.:** `mrexodia/ida-pro-mcp` | Python MCP <-> IDA / `idalib` | ~25–30 batch-first tools | **Batch-first array APIs** (`addrs[]` in one round-trip); **`callgraph(roots, max_depth)`**, `xrefs_to`, `callees`; cursor-based pagination; strict typed output schemas; `autoApprove` read-only workflows. | Partial (`Sts2Inspector` has single-query `refs`/`decompile`, no `callgraph`, no batching). | **Adopt:** `callgraph` (callers/callees) + batch queries in `Sts2Inspector.exe`; `read_only_hint=True` for auto-approval. |
| **Reverse Eng.:** `LaurieWired/GhidraMCP` | Python MCP <-> Ghidra HTTP | ~20–25 tools | High-level function summaries + segmented output preventing context overflow; cross-reference backward/forward tracing. | Partial (`max_chars` truncation on `sts2_inspect_code`). | **Adopt:** Compact signature/summary outputs and bounded depth graphs. |
| **Creative:** `ahujasid/blender-mcp` & `ableton-mcp` | Python MCP <-> Socket/OSC Plugin | ~12–20 tools | **Concise state dictionaries** instead of raw dumps; bundled multi-step mutations; clean object-hierarchy routing summaries; safe undo/checkpoint ergonomics. | Strong match (`sts2_snapshot`, `sts2_act` batching). | **Adapt:** Even leaner state summaries & delta diffs. |
| **STS2 Peer:** `elliotttate/sts2-modding-mcp` | MCP <-> `ilspycmd` + GDRE Tools + Live Bridge | **150+ tools** *(schema bloat warning!)* | **PCK asset & localization extraction/query**; **Early Access patch/API drift checks**; Harmony patching; accelerated playtesting + breakpoints/watch conditions. | Has offline DLL decompile, live loc audit, accelerated timescale; missing PCK inspection, offline API drift check, watch/wait conditions. | **Adopt (without tool bloat!):** Pure-C# offline `.pck` reader (`sts2_assets`), offline `api_check` Harmony/API drift verifier, declarative `wait_for`. **Avoid:** 150-tool sprawl. |
| **STS2 Peer:** `Gennadiyev/STS2MCP` + `sts2-compact-mcp` | C# Bridge (`:15526`) <-> Python MCP / Compact Proxy | 64 tools (upstream) -> **3 tools** (compact proxy) | **~95% schema/token reduction** via `compact`/`delta`/`full` observation modes; Markdown state formatting; **beta co-op multiplayer state**. | Lean 11 tools, JSON-only state, singleplayer-only state. | **Adopt:** `compact` Markdown state + `diff` delta mode + additive `run.players[]` co-op awareness. **Avoid:** Splitting into 64 singleplayer + `mp_*` duplicate tools. |
| **STS2 Peer:** `Yidhar/sts2-mcp` | C# `.NET 9` Bridge <-> Node MCP | ~10–15 tools | Low-latency native bridge; `state_version` concurrency guard; composite combat/reward batching; **incremental state diffs & transition event tracking**. | Already has `state_version` guard & action batching; missing state diffs & combat event timeline. | **Adopt:** Native `CombatHistory` event timeline (`sts2_events`) + state diffs. |
| **Protocol Spec:** Python `mcp` SDK v2 (2025–2026) | `mcp.server.mcpserver.MCPServer` | Protocol Standard | **`ToolAnnotations`** (`read_only_hint`, `destructive_hint`, `idempotent_hint`, `open_world_hint`); **`structured_output=True`** (`structuredContent` + backward-compatible `TextContent`); **`Context` injection** (`report_progress`, `info`); CLI `doctor` / config generator. | Uses `MCPServer` v2, but zero annotations, zero `structuredContent`, zero `Context` progress, basic CLI. | **Adopt in full:** P0 foundation for v0.3.0. |

### Key Architectural Takeaways (What Separates Best-in-Class MCPs)
1. **Token Efficiency Is First-Class Architecture, Not an Afterthought:** Both `playwright-mcp` (accessibility YAML vs raw HTML) and `sts2-compact-mcp` (3-tool compact/delta proxy over 64-tool JSON) prove that redundant schemas and verbose per-turn JSON silently destroy multi-step agent reliability. Keep the tool count **12–14**, offer a **compact Markdown state view**, and support **incremental state diffs**.
2. **Observe What Actually Happened, Not Just Static Snapshots:** `ChromeDevTools`, `ida-pro-mcp`, and `Yidhar/sts2-mcp` show that agents debug far faster when given **causal timelines** (console/network/combat events) and **declarative waits** (`wait_for`) rather than polling raw snapshots and guessing what changed between turns.
3. **Zero-External-Dependency Offline Tooling Beats Fragile Toolchains:** `elliotttate/sts2-modding-mcp` shows how critical `.pck` assets, localization files, and Early Access patch drift checks are for STS2 modders — and we can deliver all of them natively inside our existing `.NET 9` `Sts2Inspector.exe` with **zero** external binaries (no `ilspycmd`, no GDRE Tools required!).
4. **Native MCP v2 Metadata Unlocks Client UX Automatically:** Adding `ToolAnnotations`, `structuredContent`, and `Context.report_progress` immediately lets clients (Claude Code, Cursor, Antigravity, VS Code) auto-approve safe read-only inspections, render progress bars during 30s game launches or 40-card test matrices, and validate outputs cleanly.

---

## 3. Target `sts2_mcp` v0.3.0 Surface Area (Lean 13 Tools / 8 Resources / 4 Prompts)

We grow the MCP tool count by **only 2 tools** (`11 -> 13`), preserving low schema overhead while unlocking major new capabilities:

- **Existing 11 Tools (Upgraded in place):**
  1. `sts2_process` *(+ `ToolAnnotations`, `Context` progress on `launch`/`restart`/`build_and_deploy`)*
  2. `sts2_logs` *(+ `read_only_hint=True`)*
  3. `sts2_state` *(+ `format="json"|"compact"`, `diff=True` delta mode, co-op `run.players[]`, `read_only_hint=True`)*
  4. `sts2_act` *(+ `action="wait_for"` declarative watch predicates, `return_state="compact"`, `return_diff=True`)*
  5. `sts2_debug` *(+ `pause_tree`, `step_frames` helpers)*
  6. `sts2_catalog` *(+ `read_only_hint=True`)*
  7. `sts2_scene` *(+ short node `ref`s, `clickable_only`/`type_filter`, `mode="click"|"focus"|"hover"|"set_text"|"invoke"`, `mode="perf"` Godot telemetry)*
  8. `sts2_screenshot` *(+ `annotate_clickable` / `highlight_paths` offscreen bounding-box overlay, `read_only_hint=True`)*
  9. `sts2_test_flow` *(+ `flow="rebuild_and_retest"`, `Context` progress streaming, Harmony & orphan-node leak checks)*
  10. `sts2_snapshot` *(+ accurate `ToolAnnotations`)*
  11. `sts2_inspect_code` *(+ `mode="callgraph"`, `mode="api_check"`, batch `queries[]`, `read_only_hint=True`)*
- **2 New High-Value Read-Only Tools:**
  12. **`sts2_events`** *(NEW, `read_only_hint=True`)* — Query structured combat & run event history (`CombatManager.Instance.History` 17 typed entry kinds + `RunState.MapPointHistory` + bridge lifecycle events) with `since_seq`, `kind`, `round`, and `actor` filters.
  13. **`sts2_assets`** *(NEW, `read_only_hint=True`, offline)* — Pure-C# Godot `.pck` archive & localization inspector via `Sts2Inspector.exe` (`list`, `search`, `read_text`, `localization`, `check_loc`) for base game `SlayTheSpire2.pck` or any mod `.pck` without launching the game.
- **2 New MCP Resources (`6 -> 8`):** `sts2://events` (recent combat/run events), `sts2://perf` (live Godot & .NET runtime performance/memory/orphan-node telemetry).
- **1 New MCP Prompt (`3 -> 4`):** `migrate_mod_after_game_update(mod_id)` (runs offline `api_check` + `pck` loc check + targeted decompilation to fix Early Access patch drift).
- **3 New Bridge HTTP Routes (Protocol `v1.1 -> v1.2`, 100% backward compatible, `15 -> 18` routes):** `GET /events`, `GET /perf`, `POST /scene/action`.

---

## 4. Prioritized Top 10 Upgrades for `sts2_mcp` v0.3.0

Ranked by combined impact on **mod developers** and **autonomous gameplay agents**, effort-to-value ratio, and ecosystem differentiation.

---

### Rank 1 (P0) — MCP Protocol v2 Modernization: `ToolAnnotations`, `structuredContent` & `Context` Progress
- **Component:** `server/`
- **Impact:** Universal UX & client interoperability across Claude Code, Cursor, Antigravity, and VS Code.
- **Why:** Verified against the installed `mcp` SDK v2 in `server/.venv`: `MCPServer.tool()` accepts `title`, `annotations=ToolAnnotations(title=..., read_only_hint=..., destructive_hint=..., idempotent_hint=..., open_world_hint=...)`, and `structured_output=True`. Returning a `dict[str, Any]` with `structured_output=True` automatically emits **both** `structuredContent` (with JSON `output_schema`) **and** backward-compatible JSON `TextContent`, so existing text-parsing clients and unit tests continue working unchanged.
- **Concrete Design Notes (`server/`):**
  1. **Apply `ToolAnnotations` to every tool** (remember Python SDK v2 uses **snake_case** field names on `ToolAnnotations`, serialized to camelCase on the wire):
     - Pure read-only local tools (`read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False`): `sts2_logs`, `sts2_state`, `sts2_catalog`, `sts2_screenshot`, `sts2_inspect_code`, `sts2_events`, `sts2_assets`.
     - Stateful local gameplay/debug tools (`read_only_hint=False, open_world_hint=False`):
       - `sts2_act`: `destructive_hint=False, idempotent_hint=False`
       - `sts2_debug`: `destructive_hint=True, idempotent_hint=False` (mutates HP/gold/cards/powers/timescale)
       - `sts2_scene`: `destructive_hint=False, idempotent_hint=False` (or document `inspect`/`perf` vs `set`/`click`/`invoke`)
       - `sts2_snapshot`: `destructive_hint=True, idempotent_hint=False` (`delete` / `overwrite`)
       - `sts2_process`: `destructive_hint=True, idempotent_hint=False` (`stop` / `restart` / `settings.save` edit)
       - `sts2_test_flow`: `destructive_hint=False, idempotent_hint=False`
  2. **Inject `ctx: Context`** (`from mcp.server.mcpserver import Context`) on long-running tools:
     - `sts2_process` (`launch`, `restart`, `build_and_deploy`): call `await ctx.info(...)` and `await ctx.report_progress(step, total)` at build start, deploy complete, process spawn, and bridge health polling ticks.
     - `sts2_test_flow` (`card_play_matrix`, `audit_mod_localization`, `rebuild_and_retest`): call `await ctx.report_progress(i, total_cards)` per card tested and `await ctx.info(f"[{i}/{total}] {card_id}: {status}")` so clients never appear hung during 40-card matrices.
  3. **Enable `structured_output=True`** on JSON-returning tools by returning the envelope `dict[str, Any]` directly instead of `to_json(...)` (keeping `sts2_screenshot` returning `list[TextContent | ImageContent]`, and `sts2_state(format="compact")` returning concise text or `{ "ok": true, "compact": "...", ... }`). Keep `to_json` for Resources (`mime_type="application/json"`).

---

### Rank 2 (P0) — Token-Efficient State Presentation: `compact` Markdown View + Incremental State Diffs
- **Components:** `server/` (formatter + diff engine), `bridge/` (optional lightweight digest stability)
- **Impact:** **65–80% reduction in per-turn LLM context tokens** during long gameplay runs & iterative mod debugging (directly matching `playwright-mcp` & `sts2-compact-mcp` ergonomics).
- **Why:** In v0.2.0, every `sts2_state(detail="standard")` repeats full relic/power/card prose descriptions even when only energy, block, and one enemy's HP changed.
- **Concrete Design Notes (`server/`):**
  1. **Compact Tactical Renderer (`format="compact"`):**
     - Add `format: Literal["json", "compact"] = "json"` to `sts2_state` and `return_format: Literal["json", "compact"] = "json"` (or `return_state="compact"`) to `sts2_act`.
     - Render deterministic, ultra-dense Markdown with zero prose repetition:
       ```markdown
       # STS2 v42 | screen=combat | idle=true | Floor 3 (Overgrowth) | Seed TEST01
       Player: HP 68/72 | Block 5 | Energy 2/3 | Gold 112 | Incoming: 11
       Orbs (1/3): [0] Lightning (P:3 / E:8)
       Allies: [0] Osty HP 10/10 Block 0
       Powers: Strength +2
       Hand:
       - [0] Strike (1E, attack, any_enemy) [PLAYABLE] — Deal 8 damage.
       - [1] Defend (1E, skill, self) [PLAYABLE] — Gain 5 Block.
       - [2] Bash (2E, attack, any_enemy) [UNPLAYABLE: NotEnoughEnergy]
       Enemies:
       - [0] Jaw Worm HP 34/42 Block 0 | Intent: Attack 11 | Powers: Vulnerable 2
       Piles: draw=5 discard=2 exhaust=0 | Potions: [0] Fire Potion (any_enemy)
       Legal Actions: play_card(0->0), play_card(1), use_potion(0->0), end_turn
       ```
     - Works uniformly for `map`, `rewards`, `card_reward`, `shop`, `rest_site`, `event`, `treasure`, `overlay`, `main_menu`, and `game_over` (listing indexed `options` & `alternatives` cleanly).
  2. **Incremental State Diffing (`diff=True` / `return_diff=True`):**
     - Cache the last observed raw state dict per server session in `server.py` (keyed by `state_version`).
     - When `sts2_state(diff=True)` or `sts2_act(return_diff=True)` is called, compute a clean `state_diff` object comparing previous -> current state:
       - `from_version`, `to_version`, `screen_changed`, `hp_delta`, `block_delta`, `energy_delta`, `gold_delta`, `stars_delta`
       - `hand_added[]`, `hand_removed[]`, `enemy_deltas[]` (HP/block/alive/intent changes), `powers_changed[]`, `relics_added[]`, `potions_changed[]`, `overlay_changed`.
     - Automatically fall back to full `standard` state if no prior baseline exists or `screen` changed.

---

### Rank 3 (P0) — Native Combat & Run Event Timeline (`GET /events` & Tool #12 `sts2_events`)
- **Components:** `bridge/`, `server/`, `scripts/`
- **Impact:** Gives mod developers and gameplay agents **exact causal ground truth** of what happened during a card play, enemy turn, or relic trigger — replacing guesswork from before/after snapshots.
- **Verified `sts2.dll` (`v0.111.1`) APIs:**
  - `CombatManager.Instance.History` (`MegaCrit.Sts2.Core.Combat.History.CombatHistory`) has:
    - `public event Action Changed`
    - `public IEnumerable<CombatHistoryEntry> Entries` containing **17 strongly-typed subclasses** under `MegaCrit.Sts2.Core.Combat.History.Entries`: `CardPlayStartedEntry`, `CardPlayFinishedEntry`, `CardDrawnEntry`, `CardDiscardedEntry`, `CardExhaustedEntry`, `CardGeneratedEntry`, `CardAfflictedEntry`, `CreatureAttackedEntry`, `DamageReceivedEntry`, `BlockGainedEntry`, `EnergySpentEntry`, `MonsterPerformedMoveEntry`, `OrbChanneledEntry`, `PotionUsedEntry`, `PowerReceivedEntry`, `StarsModifiedEntry`, `SummonedEntry`.
    - Each entry exposes `Actor`, `HumanReadableString`, `Description`, `HappenedThisTurn(state)`, plus subtype-specific fields (card, damage result, block amount, power, orb, potion, move).
  - `CombatManager.Instance` also exposes lifecycle events: `CombatSetUp`, `CombatBegan`, `CombatEnded`, `CombatWon`, `TurnStarted`, `TurnEnded`, `CreaturesChanged`.
  - `RunState.MapPointHistory` (`IReadOnlyList<IReadOnlyList<MapPointHistoryEntry>>`) records floor-by-floor run progression.
- **Concrete Design Notes:**
  - **`bridge/` (`EventRecorder.cs` + `GET /events`):**
    - Maintain a lock-protected ring buffer (default capacity `2000`, monotonic `seq` starting at `1`, `timestamp_utc`, `combat_id`, `round`, `side`, `kind`, `actor_id`, `actor_name`, `summary`, `details: object`).
    - Subscribe once to `CombatManager.Instance.History.Changed` (appending newly added entries from `_lastRecordedCount`) and `CombatManager` lifecycle events (`combat_started`, `turn_started`, `turn_ended`, `combat_won`, `combat_ended`), plus emit `screen_changed` when `StateReader` observes a transition. Never throw inside event callbacks.
    - Route `GET /events?since_seq=0&limit=100&kind=&round=&actor=&include_run_history=false` returns `{ entries[], latest_seq, oldest_seq, total_buffered, has_more, run_history? }`. Never blocks on main thread for buffered reads!
  - **`server/`:**
    - Expose **Tool #12 `sts2_events`** (`read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False`) and **Resource `sts2://events`**.
  - **`scripts/`:**
    - Attach the slice of combat events (`since_seq`) to failing cards in `mod_card_tester.py` and per-turn summaries in `auto_play_bot.py` for instant root-cause triage.

---

### Rank 4 (P0) — Offline Godot `.pck` Asset/Localization Inspector + Mod API-Drift & Call-Graph Engine
- **Components:** `tools/Sts2Inspector/`, `server/`
- **Impact:** Closes the #1 gap compared to `elliotttate/sts2-modding-mcp` and `mrexodia/ida-pro-mcp` — **with zero external tools** (no GDRE Tools, no `ilspycmd`, no running game needed!).
- **Why:**
  1. STS2 stores all vanilla and mod localization JSONs, `.tscn` UI layouts, shaders, Spine `.atlas`/`.skel`, and textures inside Godot 4 `.pck` (`GDPC`) packs. Mod authors constantly need to look up vanilla localization keys/SmartFormat patterns or verify their own `.pck` contents offline.
  2. During STS2 Early Access, every game patch can rename or change signatures in `sts2.dll`, breaking mod `MemberRef`s and `[HarmonyPatch]` targets. Detecting broken references **offline in <1 second** saves massive debugging cycles.
  3. Understanding how STS2 hooks fire (`CombatManager` -> `Hook` -> `PowerModel`) requires caller/callee graphs, not just flat `refs` lists.
- **Concrete Design Notes (`tools/Sts2Inspector/`):**
  1. **Pure-C# Godot 4 `GDPC` PCK Reader (supports Pack Format v2 & v3, standalone `.pck` and embedded PE/EXE tail):**
     - Parse header (`"GDPC"` magic, `pack_version`, engine `major.minor.patch`, `flags`, `UInt64 file_base_offset`, `UInt64 file_table_offset` [v3] / inline file table [v2]), read entries (`path`, `offset`, `size`, `md5`, `flags`). Reject encrypted directory flag gracefully with a clear error message.
     - Add CLI modes:
       - `pck-list <pattern> [max=200]` — list virtual `res://...` paths + sizes inside base game `.pck` or `<mod>.pck`.
       - `pck-search <pattern> [--ext .json,.tscn,.gdshader] [max=100]` — grep UTF-8 text files inside the `.pck` without extracting to disk!
       - `pck-read <res_path> [max_chars=40000]` — stream a single text/JSON/scene resource directly out of the `.pck`.
       - `pck-loc <query> [--lang eng]` — search localization tables (`localization/<lang>/*.json`) by key or value, returning exact file, key, and SmartFormat template.
  2. **Offline Mod API-Drift & Harmony Patch Verifier (`api-check <mod.dll> [--sts2 <sts2.dll>]`):**
     - Using `System.Reflection.Metadata` (`PEReader` + `MetadataReader`), scan every `TypeRef` and `MemberRef` in `<mod.dll>` referencing assembly `sts2`, and verify each target type/method/field/signature exists in the installed `sts2.dll`!
     - Also inspect `[HarmonyPatch(...)]` custom attributes in `<mod.dll>` and confirm target type + method name + parameter types resolve in `sts2.dll`.
     - Output structured JSON: `{ compatible: bool, game_dll, mod_dll, missing_types[], missing_members[], broken_harmony_patches[], checked_refs_count }`.
  3. **Call-Graph & Batch Code Inspection (`callgraph` & `--batch`):**
     - Add `callgraph <Type::Method> [--direction callers|callees|both] [--depth 2] [--max 100]` (modeled on `ida-pro-mcp`'s `callgraph`).
     - Support multiple comma/space-separated targets in `members` / `decompile` / `refs` to cut MCP round-trips.
- **Concrete Design Notes (`server/`):**
  - Expose **Tool #13 `sts2_assets`** (`read_only_hint=True, open_world_hint=False`) wrapping `pck-list`, `pck-search`, `pck-read`, `pck-loc`, plus `check_loc` offline localization validation, with `target="sts2"` (auto-discovers `<STS2_GAME_DIR>/SlayTheSpire2.pck` or game `.pck`) or a mod name / `.pck` path.
  - Extend `sts2_inspect_code` with `mode="callgraph"` and `mode="api_check"`, plus optional `queries: list[str]` batch parameter.
  - Add Prompt #4 `migrate_mod_after_game_update(mod_id)`.

---

### Rank 5 (P0) — Interactive `SceneTree` (`ref`s, Custom UI Click/Invoke) & Annotated Screenshots
- **Components:** `bridge/`, `server/`
- **Impact:** Bridges `playwright-mcp` & `godot-mcp` UI mastery into STS2 — enabling AI agents to test **arbitrary custom mod UI** (mod config panels, custom mechanics widgets, custom screens) that vanilla `StateReader` cannot know about!
- **Concrete Design Notes:**
  - **`bridge/` (`SceneInspector.cs` + `POST /scene/action`):**
    1. **Short Node `ref`s & Clickable Discovery on `GET /scene`:**
       - Add query params `clickable_only: bool = false` (matches `NClickableControl`, `BaseButton`, `NCardHolder`, `LineEdit`, `TextEdit`, `OptionButton`, `Range`) and `type_filter: string = ""` (matches Godot class or C# type / base type name).
       - Assign deterministic per-snapshot short handles `ref: "n0"`, `"n1"`, ... stored in a short-lived `Dictionary<string, string>` (`ref -> NodePath`) inside `SceneInspector`, AND expose `is_clickable: bool` and `enabled: bool` in `props`.
    2. **Safe Custom UI Interaction (`POST /scene/action`):**
       - Accepts `{ "path"?: string, "ref"?: string, "action": "click" | "focus" | "hover" | "set_text" | "invoke", "method"?: string, "args"?: any[] }`.
       - `click`: on `NClickableControl` calls `ForceClick()`; on `Godot.BaseButton` calls `EmitSignal(BaseButton.SignalName.Pressed)`; on `NCardHolder` emits `NCardHolder.SignalName.Pressed`.
       - `set_text`: safely sets `LineEdit.Text` / `TextEdit.Text` and emits `text_changed`.
       - `invoke`: bounded safe main-thread reflection / `GodotObject.Call` for parameterless or primitive-argument methods on the target node (explicitly denying `System.IO`, `System.Diagnostics.Process`, `OS.Execute`, `Free`/`QueueFree` unless explicitly allowed) so mod authors can trigger custom UI hooks without writing throwaway console commands.
    3. **Visual Bounding-Box / Ref Overlay on `POST /screenshot`:**
       - Add optional fields `annotate_clickable: bool = false` and `highlight_paths: string[] | null = null` (accepts node paths or `ref`s).
       - On the **offscreen `Godot.Image` copy** (never modifying the live game scene!), draw crisp 2px high-contrast colored rectangles around each node's viewport-clamped `global_rect` and return `annotations: [{ ref, path, name, rect }]` in `data` so multimodal LLMs get instant Set-of-Mark visual grounding!
  - **`server/`:**
    - Extend `sts2_scene` with `mode: Literal["inspect", "set", "click", "focus", "hover", "set_text", "invoke", "perf"]`, `ref`, `clickable_only`, `type_filter`, `text`, `method`, `args`.
    - Extend `sts2_screenshot` with `annotate_clickable: bool = False`, `highlight_paths: list[str] | None = None`.

---

### Rank 6 (P1) — Declarative `wait_for` Conditions & Frame Stepping / Pause
- **Components:** `bridge/`, `server/`
- **Impact:** Eliminates flaky polling/sleep loops in scripts and agents (like `playwright-mcp`'s `browser_wait_for`), and enables pixel-accurate debugging of transient Spine animations & VFX frames (like Unity/Godot engine debuggers).
- **Concrete Design Notes:**
  - **`bridge/`:**
    1. **Declarative `wait_for` action in `POST /act` (Action #16):**
       - Params: `{ "screen"?: string, "overlay_type"?: string, "in_combat"?: bool, "round_gte"?: int, "state_version_gt"?: int, "is_idle"?: bool, "log_contains"?: string, "event_kind"?: string, "node_path"?: string, "poll_interval_ms"?: int (default 50), "timeout_ms"?: int (default 10000) }`.
       - All specified conditions are AND-ed; evaluates on main thread / ring buffers every `poll_interval_ms` until satisfied or timeout (`504 TIMEOUT` with `details.last_observed` showing which predicate stayed false!).
    2. **Pause & Single-Frame Stepping in `POST /debug/helper`:**
       - `pause_tree`: `{ "paused": bool }` -> sets `NGame.Instance.GetTree().Paused = paused` (safe because `HttpBridgeServer` runs on a background thread and `MainThreadDispatcher` / `ProcessModeEnum.Always` helper node can unpause it cleanly!). *Important implementation detail:* attach a tiny bridge helper `Node` with `ProcessMode = Node.ProcessModeEnum.Always` to `/root` so `CallDeferred` and frame stepping continue to execute even when `SceneTree.Paused == true`!
       - `step_frames`: `{ "frames": int (1..120) }` -> unpauses `SceneTree`, awaits `frames` `SceneTree.SignalName.ProcessFrame` ticks on the `ProcessMode.Always` node, then re-pauses — letting a mod author step frame-by-frame through a card VFX or Spine attack animation and take focusless `sts2_screenshot`s at exact frames!
  - **`server/`:** Document `wait_for` in `sts2_act` and `pause_tree` / `step_frames` in `sts2_debug`.

---

### Rank 7 (P1) — Runtime Performance Profiling, Orphan-Node Leak Detection & Live Harmony Patch Audit
- **Components:** `bridge/`, `server/`, `scripts/`
- **Impact:** Catches two of the nastiest real-world STS2 mod bugs automatically: **Godot orphan-node / memory leaks** (common in custom card VFX & UI mods) and **silent Harmony patch conflicts** between mods.
- **Concrete Design Notes:**
  - **`bridge/`:**
    1. **`GET /perf` (New Route #17):**
       - Reads Godot 4 `Performance.GetMonitor(...)` on the main thread:
         - `fps` (`TimeFps`), `process_ms` (`TimeProcess * 1000`), `physics_ms` (`TimePhysicsProcess * 1000`)
         - `memory_static_bytes` (`MemoryStatic`), `memory_static_max_bytes` (`MemoryStaticMax`)
         - `object_count` (`ObjectCount`), `node_count` (`ObjectNodeCount`), `orphan_node_count` (`ObjectOrphanNodeCount`)
         - `draw_calls` (`RenderTotalDrawCallsInFrame`), `video_mem_bytes` (`RenderVideoMemUsed`)
       - Reads .NET runtime metrics: `gc_heap_bytes` (`GC.GetTotalMemory(false)`), `gc_gen0`, `gc_gen1`, `gc_gen2` (`GC.CollectionCount(0..2)`), `working_set_bytes` (`Process.GetCurrentProcess().WorkingSet64`).
       - Optional query `reset_baseline=true` / `diff_baseline=true` stores a snapshot in memory and returns `delta: { orphan_node_delta, node_delta, gc_heap_delta_bytes, ... }`!
    2. **Harmony Patch & Conflict Audit in `GET /mod/diagnose`:**
       - Uses `HarmonyLib.Harmony.GetAllPatchedMethods()` and `HarmonyLib.Harmony.GetPatchInfo(method)` (already linked via `0Harmony.dll`!).
       - Returns `harmony_patches: [{ target_type, target_method, owners[], prefix_count, postfix_count, transpiler_count, finalizer_count, has_multi_mod_conflict }]` and `harmony_conflict_count`.
       - Filters to patches involving `mod_id` (or all mods when `mod_id` is empty). Flags multi-mod conflicts on the same target method as warnings in `summary` (does not fail `healthy` unless a patch threw, keeping existing strict assertions green).
  - **`server/`:**
    - Expose via `sts2_scene(mode="perf")` and new MCP Resource `sts2://perf`.
    - Surface `harmony_patches` / `harmony_conflict_count` in `sts2_test_flow(flow="audit_mod_localization")`.
  - **`scripts/`:**
    - Record pre/post `GET /perf` snapshots in `mod_card_tester.py` and `live_full_suite.py`, warning if `orphan_node_delta > threshold` after testing a mod's card pool!

---

### Rank 8 (P1) — Zero-Friction CLI Onboarding: `sts2-mcp doctor` & `sts2-mcp init-config`
- **Component:** `server/`
- **Impact:** Cuts first-time setup failures from minutes of manual troubleshooting down to a single 2-second command — a signature hallmark of polished developer MCPs.
- **Concrete Design Notes (`server/src/sts2_mcp/cli.py`):**
  - Keep `sts2-mcp` (no subcommand) 100% backward compatible (starts MCP server on stdio/HTTP).
  - Add subcommands:
    1. **`sts2-mcp doctor [--json]`:** Runs read-only environment checks and prints `[PASS]` / `[WARN]` / `[FAIL]` with exact copy-paste remediation commands:
       - Python & `mcp` SDK version
       - `.NET 9` SDK availability (`dotnet --version`)
       - Auto-discovered `<STS2_GAME_DIR>` + `sts2.dll` + base `.pck` presence
       - `Sts2McpBridge.dll` & `Sts2McpBridge.json` deployed under `<STS2_GAME_DIR>/mods/Sts2McpBridge/` (and version check against server version)
       - `Sts2Inspector.exe` built and runnable
       - `settings.save` located, `mods_enabled == true`, `Sts2McpBridge` enabled
       - Bridge HTTP endpoint `http://127.0.0.1:<port>/health` reachability (reports `running` vs `not running (ok if game is closed)` vs `port occupied by non-STS2 process`).
    2. **`sts2-mcp init-config --client <claude-desktop|claude-code|cursor|vscode|antigravity> [--transport stdio|streamable-http]`:** Prints a sanitized, ready-to-paste client config JSON block (using the active virtual-env `sts2-mcp.exe` path and discovered env overrides only when needed, never leaking SteamIDs or personal mod names).

---

### Rank 9 (P2) — Single-Call Mod Iteration Loop (`rebuild_and_retest`) & Regression Telemetry
- **Components:** `server/`, `scripts/`
- **Impact:** Collapses the 5-tool "edit C# -> build -> check drift -> restart -> diagnose -> play cards -> check leaks" mod-dev cycle into **1 cohesive tool call** with live progress notifications.
- **Concrete Design Notes:**
  - **`server/`:** Add `flow="rebuild_and_retest"` to `sts2_test_flow`:
    1. `build_and_deploy(project_path, deploy_dir)` — if MSBuild fails, immediately return structured `file:line:col` diagnostics **without killing the running game**.
    2. Offline `sts2_inspect_code(mode="api_check", target=mod_dll)` — fail fast if a Harmony target or `sts2.dll` signature broke!
    3. `restart(wait_ready=True)` -> `GET /mod/diagnose` (load + loc + Harmony audit).
    4. Optional `snapshot_name` restore (or `start_run(should_save=False)`) + baseline `GET /perf` -> `card_play_matrix` -> post `GET /perf` (orphan-node delta) + new `GET /events` & `GET /logs` errors.
    5. Stream `ctx.report_progress(...)` at every stage!
  - **`scripts/`:**
    - Enhance `scripts/mod_card_tester.py` to include offline `api-check` status, Harmony conflict summary, per-card combat event traces on failure, and overall orphan-node/memory delta in its Markdown + JSON reports.
    - Enhance `scripts/auto_play_bot.py` with optional `--use-compact` / event-log telemetry summary (damage dealt, damage taken, block efficiency, cards played per floor).

---

### Rank 10 (P2) — Co-op / Multiplayer State Awareness & Multi-Instance Readiness
- **Components:** `bridge/`, `server/`
- **Impact:** Future-proofs `sts2_mcp` for Slay the Spire 2's flagship co-op multiplayer mode without duplicating the tool surface (avoiding `Gennadiyev/STS2MCP`'s separate `mp_*` tool explosion).
- **Concrete Design Notes:**
  - **`bridge/` (`StateReader.cs`):**
    - Add additive fields to `run` in `GET /state`:
      - `is_multiplayer`: `bool` (`runState.Players.Count > 1`)
      - `local_player_index`: `int`
      - `players`: array of compact player summaries (`index`, `character_id`, `character_name`, `hp`, `max_hp`, `block`, `gold`, `is_local`, `is_alive`, `ended_turn` during combat).
    - Singleplayer runs keep `is_multiplayer: false` and existing `run.*` / `combat.player.*` fields 100% unchanged!
  - **`server/`:**
    - Allow optional `bridge_port: int | None = None` on `sts2_process(operation="launch")` (passing `STS2_MCP_PORT` to the child process) so modders can spawn two isolated instances on different localhost ports when testing co-op mods.

---

## 5. v0.3.0 Implementation Breakdown by Component

Structured by repository component for clean separation of concerns:

| Wave | Component | Concrete Deliverables | Protocol / File Scope |
| --- | --- | --- | --- |
| **Wave 1 (Parallel)** | `tools/Sts2Inspector/` | Pure-C# `GDPC` PCK reader (`pck-list`, `pck-search`, `pck-read`, `pck-loc`), offline `api-check` (TypeRef/MemberRef + Harmony target drift), `callgraph` (callers/callees), multi-target batching. | `tools/Sts2Inspector/` |
| **Wave 1 (Parallel)** | `bridge/` | Protocol `v1.2`: `EventRecorder.cs` (`GET /events` via `CombatHistory` + lifecycle), `PerfMonitor.cs` (`GET /perf` via `Performance.GetMonitor` + GC), `SceneInspector.cs` (`ref`s, `clickable_only`, `POST /scene/action`, offscreen screenshot bounding-box overlay), `ActionExecutor.cs` (`wait_for`), `DevConsoleBridge.cs` (`pause_tree`, `step_frames` with `ProcessMode.Always` helper node), `ModDiagnostics.cs` (Harmony patch/conflict audit), `StateReader.cs` (co-op `run.players[]`). | `bridge/`, `docs/protocol.md` (v1.2 coordination) |
| **Wave 2** | `server/` | MCP SDK v2 `ToolAnnotations`, `structured_output=True`, `Context` progress/logging; Tool #12 `sts2_events`, Tool #13 `sts2_assets`, Resources `sts2://events` & `sts2://perf`, Prompt #4 `migrate_mod_after_game_update`; `sts2_state(format="compact", diff=True)`; `sts2_test_flow(flow="rebuild_and_retest")`; CLI `sts2-mcp doctor` & `init-config`; updated `docs/protocol.md` v1.2 + pytest coverage. | `server/`, `docs/protocol.md` |
| **Wave 3** | `scripts/` | Upgrade `live_full_suite.py` (cover `v1.2` routes, 13 tools, 8 resources, 4 prompts, `compact`+`diff`, `events`, `assets`, `perf`, `wait_for`, annotated screenshot), `mod_card_tester.py` (`api-check`, Harmony conflicts, orphan-node delta, event traces on failures), and `auto_play_bot.py` (`--use-compact`, per-floor combat event telemetry). | `scripts/` |

---

## 6. Anti-Patterns Explicitly Avoided

1. **No Tool Explosion:** Rejected exposing 60–150 granular tools (`combat_play_card`, `mp_combat_play_card`, `get_relic_info`, `extract_pck_file`, etc.). Keeping **13 cohesive tools** saves ~80–90% schema tokens before a session even starts.
2. **No External Binary Dependencies for Offline Inspection:** Rejected shelling out to `ilspycmd` or GDRE Tools; keeping decompilation, API-drift checks, and Godot `GDPC` PCK reading inside our single self-contained `.NET 9` `Sts2Inspector.exe` guarantees one-command builds on any machine.
3. **No Arbitrary Unrestricted Code Execution in Live Game:** Rejected raw `eval` / arbitrary C# script compilation inside the game process; `POST /scene/action` uses bounded, allowlisted Godot UI/node interactions while preserving full game stability and save isolation.
4. **No Breaking Protocol Changes:** Protocol `v1.2` is a strict additive superset of `v1.1` — existing scripts, mock tests, and text-only MCP clients continue working unmodified.
