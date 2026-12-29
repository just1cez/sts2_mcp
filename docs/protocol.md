# STS2 MCP Bridge HTTP Protocol Specification

- **Protocol Version:** `1.3` (backward-compatible superset of `1.1` and `1.2`)
- **Target Game:** Slay the Spire 2 (`v0.111.1`, Godot 4.5.1 Mono / .NET 9)
- **Transport:** HTTP/1.1 JSON over localhost loopback (`127.0.0.1`)
- **Default Base URL:** `http://127.0.0.1:15526`

This document is the canonical contract between:
- **In-Game C# Bridge Mod** (`bridge/`, HTTP server hosted inside `SlayTheSpire2.exe`)
- **Python MCP Server** (`server/`, HTTP client exposing cohesive MCP tools, resources, and prompts to AI clients)
- **Automation & Regression Scripts** (`scripts/`)

---

## 1. Configuration & Transport Rules

### Environment Variables
| Variable | Side | Default | Purpose |
| --- | --- | --- | --- |
| `STS2_MCP_PORT` | Bridge & Server | `15526` | TCP port on `127.0.0.1` |
| `STS2_MCP_HOST` | Bridge | `127.0.0.1` | Bind host (loopback only for security) |
| `STS2_MCP_BRIDGE_URL` | Server | `http://127.0.0.1:<STS2_MCP_PORT>` | Full bridge base URL (takes precedence over `STS2_MCP_PORT`) |
| `STS2_MCP_TIMEOUT_MS` | Bridge | `15000` | Main-thread dispatch timeout in milliseconds (clamped `500..120000`) |
| `STS2_MCP_LOG_CAPACITY` | Bridge | `2000` | In-memory bridge log ring-buffer capacity (clamped `100..50000`) |
| `STS2_MCP_SCREENSHOT_DIR` | Bridge & Server | Bridge: `<temp>/sts2_mcp_screenshots`; Server: `<PATH_TO_REPO>/screenshots` (fallback `<temp>/sts2_mcp_screenshots`) | Default output directory when `/screenshot` omits `path` |
| `STS2_MCP_SNAPSHOT_DIR` | Bridge & Server | `<temp>/sts2_mcp_snapshots` | Isolated directory for run checkpoints (never touches STS2 save files) |
| `STS2_STEAM_APP_ID` | Server | `2868840` | Steam App ID injected into `SteamAppId`/`SteamGameId` on direct launch |

### Conventions
- All request and response bodies use `Content-Type: application/json; charset=utf-8`.
- All JSON keys and query parameter names use `snake_case`.
- Clients MUST ignore unknown extra fields for forward compatibility; servers MAY omit optional fields or set them to `null`.
- All Godot `SceneTree`, `Viewport`, `NGame`, `ModelDb`, `RunManager`, `CombatManager`, and `DevConsole` accesses MUST be marshalled onto the Godot main thread inside the bridge.
- `GET /health` and `GET /logs` MUST remain responsive (lock-based / short timeout) even if the main thread is busy loading or mid-animation.

---

## 2. Standard Response Envelope

Every endpoint returns the same JSON envelope:

### Success (`ok: true`)
```json
{
  "ok": true,
  "data": { "...": "..." },
  "state_version": 42,
  "error": null
}
```

### Error (`ok: false`)
```json
{
  "ok": false,
  "data": null,
  "state_version": 42,
  "error": {
    "code": "STATE_VERSION_MISMATCH",
    "message": "Expected state_version 41, current is 42.",
    "details": {
      "expected": 41,
      "actual": 42
    }
  }
}
```

### Fields
| Field | Type | Description |
| --- | --- | --- |
| `ok` | `bool` | `true` on success, `false` on error |
| `data` | `object \| null` | Endpoint payload on success; `null` or partial diagnostic data (e.g., partial batch results) on error |
| `state_version` | `int` | Monotonic non-negative counter (`>= 0`) incremented on meaningful game state changes and after action execution |
| `error` | `object \| null` | `{ "code": string, "message": string, "details": object \| null }` when `ok == false`, else `null` |

### HTTP Status Codes & Error Codes
| HTTP Status | `error.code` | Meaning |
| --- | --- | --- |
| `200` | — | Success (`ok: true`) |
| `400` | `INVALID_ARGUMENT` | Missing/malformed JSON, unknown query parameter, invalid snapshot name, unknown action/helper/kind |
| `403` | `FORBIDDEN` | Action or method invocation denied by safety allowlist/denylist (e.g. `POST /scene/action` `invoke`) |
| `404` | `NOT_FOUND` | Unknown HTTP route, missing scene node, missing snapshot, or entity ID not found |
| `409` | `STATE_VERSION_MISMATCH` | `expected_state_version` did not match current `state_version` |
| `409` | `ILLEGAL_ACTION` | Action is not valid in the current screen/combat state |
| `409` | `NOT_IDLE` | Action rejected because game is busy animating/processing |
| `409` | `ALREADY_EXISTS` | Snapshot already exists when `overwrite: false` |
| `422` | `VALIDATION_ERROR` | Well-formed request with semantically invalid arguments (e.g., out-of-range index) |
| `500` | `ACTION_FAILED` | Action was attempted in-game but failed during execution |
| `500` | `CONSOLE_ERROR` | DevConsole invocation threw or could not be executed |
| `500` | `INTERNAL_ERROR` | Unhandled exception inside bridge handler |
| `503` | `NOT_READY` | Game engine / `NGame` has not finished initializing yet |
| `504` | `TIMEOUT` | Main-thread dispatch or `wait_for_idle` exceeded `timeout_ms` |

---

## 3. Canonical Enumerations

### `screen` values
Canonical values returned by `/health`, `/state`, and `/screenshot`:
- `"booting"` — Engine starting / `NGame` not ready
- `"main_menu"` — Title / main menu screen
- `"coop_lobby"` — Local ENet Co-op lobby managed by `CoopLobbyManager` before run embarkation (v1.3)
- `"character_select"` — Character & run setup screen
- `"map"` — Act map screen
- `"combat"` — Active combat encounter
- `"rewards"` — Post-combat / room rewards list
- `"card_reward"` — Choosing a card reward
- `"shop"` — Merchant room / shop inventory
- `"rest_site"` — Campfire / rest site
- `"event"` — Narrative event / Neow room
- `"treasure"` — Treasure chest room
- `"overlay"` — Modal / card selection / deck view / pause overlay
- `"game_over"` — Defeat summary screen
- `"victory"` — Victory / credits summary screen
- `"unknown"` — Unrecognized scene (inspect `scene_path` via `/scene`)

### `overlay.type` values
`"none"`, `"event"`, `"dialogue"`, `"rewards"`, `"card_reward"`, `"hand_select"`, `"card_select"`, `"shop"`, `"rest_site"`, `"treasure"`, `"modal"`, `"capstone"`, `"overlay"`, `"game_over"`, `"victory"`

### `level` values (logs)
`"debug"`, `"info"`, `"warn"`, `"error"`, `"exception"`

---

## 4. Endpoints

### 4.1 `GET /health`
Fast liveness & readiness check. Exempt from the bridge's HTTP concurrency gate so it remains responsive under load.

**Response `data`:**
```json
{
  "bridge_version": "0.4.1",
  "protocol_version": "1.3",
  "game_version": "v0.111.1",
  "pid": 12345,
  "uptime_ms": 18432,
  "screen": "main_menu",
  "ready": true,
  "is_idle": true,
  "is_paused": false,
  "in_run": false,
  "in_combat": false,
  "loaded_mods": ["Sts2McpBridge", "SampleLib", "SampleMod"],
  "state_version": 3
}
```

---

### 4.2 `GET /logs`
Reads the bridge's in-memory thread-safe ring buffer of STS2 logs and unhandled exceptions.

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `since_seq` | `int` | `0` | Return entries with `seq > since_seq` |
| `limit` | `int` | `200` | Max entries to return (`1..2000`) |
| `level` | `string` | `""` | Optional comma-separated levels (e.g. `warn,error,exception`) |
| `contains` | `string` | `""` | Optional case-insensitive substring match against `message` or `stack_trace` |
| `category` | `string` | `""` | Optional case-insensitive substring match against `category` |

**Response `data`:**
```json
{
  "entries": [
    {
      "seq": 101,
      "timestamp_utc": "2026-12-22T23:40:01.123Z",
      "level": "error",
      "category": "ModManager",
      "message": "NullReferenceException in SampleMod.Cards.IceBolt",
      "exception_type": "System.NullReferenceException",
      "stack_trace": "   at SampleMod.Cards.IceBolt.OnPlay(...)"
    }
  ],
  "latest_seq": 150,
  "oldest_seq": 1,
  "dropped_count": 0,
  "total_buffered": 150,
  "has_more": false
}
```
- `exception_type` and `stack_trace` are `null` for non-exception log entries.
- Clients should store `latest_seq` and pass it as `since_seq` on subsequent polls.

---

### 4.3 `GET /state`
Returns a structured snapshot of the current game screen, run, combat, map, active overlay/choices, and `legal_actions`.

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `detail` | `string` | `"standard"` | `"summary"`, `"standard"`, or `"full"` |

**Detail Levels:**
- `summary`: top-level screen/idle flags, compact `run` (no deck/relic descriptions), compact `combat` (round, energy, HP/block, incoming_damage, orbs summary, allies summary, enemy HP/intent summary, hand count), active `overlay` summary, and `legal_actions`.
- `standard`: full combat state (hand cards with dynamic cost/star_cost/keywords/enchantment/affliction/playability/target_type/description, pile counts, player & enemy powers, orbs, allies/pets, incoming_damage, intents, relics, potions), map `available_nodes`, full `overlay` (`options`, `alternatives`, `selected_indices`), and `legal_actions`.
- `full`: everything in `standard` plus full `run.deck`, `combat.piles.draw`, `combat.piles.discard`, `combat.piles.exhaust`, full `map.nodes` graph, and debug metadata.

**Response `data`:**
```json
{
  "screen": "combat",
  "scene_path": "/root/NGame/CurrentRun/CombatRoom",
  "is_idle": true,
  "in_run": true,
  "in_combat": true,
  "timescale": 1.0,
  "run": {
    "character_id": "CHARACTER.SAMPLEMOD-SAMPLE_HERO",
    "character_name": "Sample Hero",
    "seed": "TESTSEED123",
    "ascension": 0,
    "act_index": 0,
    "act_name": "Overgrowth",
    "floor": 1,
    "act_floor": 1,
    "hp": 72,
    "max_hp": 72,
    "gold": 99,
    "room_type": "monster",
    "deck_count": 10,
    "max_potion_slots": 3,
    "is_multiplayer": false,
    "local_player_index": 0,
    "players": [
      {
        "index": 0,
        "net_id": 1,
        "character_id": "CHARACTER.SAMPLEMOD-SAMPLE_HERO",
        "character_name": "Sample Hero",
        "hp": 72,
        "max_hp": 72,
        "block": 0,
        "gold": 99,
        "is_local": true,
        "is_alive": true,
        "ended_turn": false
      }
    ],
    "multiplayer": null,
    "relics": [
      {
        "id": "RELIC.FROZEN_PENDANT",
        "name": "Frozen Pendant",
        "description": "At the start of combat, gain 1 Frost.",
        "counter": null,
        "status": "normal",
        "is_used_up": false
      }
    ],
    "potions": [
      {
        "slot": 0,
        "id": "POTION.FIRE_POTION",
        "name": "Fire Potion",
        "description": "Deal 20 damage.",
        "can_use": true,
        "target_type": "any_enemy"
      }
    ],
    "deck": null
  },
  "combat": {
    "round": 1,
    "side": "player",
    "is_play_phase": true,
    "incoming_damage": 11,
    "player": {
      "hp": 72,
      "max_hp": 72,
      "block": 0,
      "energy": 3,
      "max_energy": 3,
      "stars": 0,
      "orbs": {
        "capacity": 3,
        "items": [
          {
            "index": 0,
            "id": "ORB.LIGHTNING",
            "name": "Lightning",
            "passive_value": 3,
            "evoke_value": 8,
            "description": "Passive: Deal 3 damage. Evoke: Deal 8 damage."
          }
        ]
      },
      "powers": [
        {
          "id": "POWER.STRENGTH",
          "name": "Strength",
          "amount": 2,
          "description": "Increases attack damage by 2."
        }
      ]
    },
    "allies": [
      {
        "index": 0,
        "id": "MONSTER.OSTY",
        "name": "Osty",
        "hp": 10,
        "max_hp": 10,
        "block": 0,
        "is_alive": true,
        "is_pet": true,
        "pet_owner": "CHARACTER.NECROBINDER",
        "powers": []
      }
    ],
    "hand": [
      {
        "index": 0,
        "instance_id": "card_0x1a2b3c4d",
        "id": "CARD.STRIKE_IRONCLAD",
        "name": "Strike",
        "type": "attack",
        "rarity": "basic",
        "cost": 1,
        "cost_x": false,
        "star_cost": 0,
        "upgraded": false,
        "upgrade_level": 0,
        "target_type": "any_enemy",
        "playable": true,
        "unplayable_reason": null,
        "unplayable_preventer": null,
        "keywords": ["exhaust"],
        "enchantment": null,
        "affliction": null,
        "description": "Deal 6 damage."
      }
    ],
    "piles": {
      "draw_count": 5,
      "discard_count": 0,
      "exhaust_count": 0,
      "draw": null,
      "discard": null,
      "exhaust": null
    },
    "enemies": [
      {
        "index": 0,
        "id": "MONSTER.JAW_WORM",
        "name": "Jaw Worm",
        "hp": 42,
        "max_hp": 42,
        "block": 0,
        "is_alive": true,
        "is_targetable": true,
        "intent": {
          "type": "attack",
          "label": "Attack 11",
          "damage": 11,
          "hits": 1
        },
        "powers": []
      }
    ]
  },
  "map": null,
  "overlay": null,
  "legal_actions": [
    {
      "action": "play_card",
      "label": "Play Strike -> Jaw Worm",
      "params": { "card_index": 0, "target_index": 0 }
    },
    {
      "action": "end_turn",
      "label": "End Turn",
      "params": {}
    }
  ]
}
```

**Notes on v1.1 / v1.2 / v1.3 state fields:**
- `coop_lobby` (top-level, v1.3): omitted when inactive; when a local ENet Co-op lobby is active, contains `{ "active": true, "role": "host"|"client"|"none", "port": 33771, "host": "127.0.0.1", "net_id": 1, "seed": "...", "ascension": 0, "should_save": false, "is_beginning_run": false, "last_error": null, "players": [{ "net_id": 1, "slot_id": 0, "character_id": "CHARACTER.IRONCLAD", "character_name": "Ironclad", "is_ready": false, "is_local": true }] }`.
- `run.is_multiplayer` (`bool`), `run.local_player_index` (`int`), `run.players[]` (each entry includes `net_id`, `is_local`, `is_alive`, `hp`/`max_hp`, `block`, `gold`, and `ended_turn`), and `run.multiplayer` (v1.3, omitted in singleplayer):
  - `run.multiplayer` exposes `{ "net_type": "Host"|"Client", "local_net_id": ulong, "connected_player_ids": ulong[], "map_votes": [{ "player_index", "net_id", "col", "row" }], "event_is_shared": bool, "event_votes": [{ "player_index", "net_id", "option_index" }], "treasure_votes": [{ "player_index", "net_id", "vote_received", "relic_index" }], "act_change_waiting": bool, "combat_ready_to_end_turn": [{ "player_index", "net_id", "ended_turn" }], "waiting_for_teammates_end_turn": bool }`.
  - Existing singleplayer `run.*` and `combat.player.*` fields remain 100% unchanged.
- `combat.player.orbs`: populated as `{ "capacity": int, "items": [...] }` whenever `PlayerCombatState.OrbQueue` exists (even if `items` is empty when `capacity > 0`, e.g. Defect), or `null` when the character has no orb queue (`capacity == 0` and `items` empty).
- `combat.allies`: list of non-player allied creatures/pets (e.g. Necrobinder's Osty pet). Empty `[]` when no allies are present.
- `combat.incoming_damage`: integer sum of `damage * hits` across all living enemies with attack intents this turn (`0` if none).
- `combat.hand[].instance_id` (and deck/pile card DTOs): stable per-object identity hash formatted as `card_0x<hex>` (`RuntimeHelpers.GetHashCode(card)`), independent of hand position so playing or reordering cards never shifts another card's `instance_id`.
- `enchantment`: `null` or `{ "id": string, "name": string, "amount": int | null, "description": string | null }`.
- `affliction`: `null` or `{ "id": string, "name": string, "description": string | null }`.

**`map` shape (when on map screen or `detail=full` during a run):**
```json
{
  "current_coord": { "col": 2, "row": 0 },
  "is_open": true,
  "is_travel_enabled": true,
  "available_nodes": [
    { "index": 0, "col": 2, "row": 1, "type": "monster", "label": "Monster (2, 1)" }
  ],
  "nodes": null
}
```
- `map.is_travel_enabled` (`bool`): reflects whether `NMapScreen` currently allows traveling (`IsTravelEnabled || IsDebugTravelEnabled`). When `false` (for example, mid-combat or before a room finishes), `map.available_nodes` is `[]` and `map_move` legal actions are omitted.

**`overlay` shape (when a choice screen, event, dialogue, rewards, shop, rest site, treasure, or card/hand selection is active):**
```json
{
  "type": "card_reward",
  "title": "Choose a Card",
  "prompt": "Select 1 card",
  "min_select": 1,
  "max_select": 1,
  "selected_indices": [],
  "require_confirmation": false,
  "can_cancel": false,
  "can_skip": true,
  "can_proceed": false,
  "options": [
    {
      "index": 0,
      "id": "CARD.SAMPLE_ICE_BOLT",
      "label": "Ice Bolt",
      "description": "Deal 8 damage. Apply 2 Frost.",
      "kind": "card_reward",
      "cost": null,
      "enabled": true,
      "metadata": { "rarity": "common", "cost": 1 }
    },
    {
      "index": 3,
      "id": "ALT_SKIP",
      "label": "Skip",
      "description": "Skip card reward",
      "kind": "card_reward_alternative",
      "cost": null,
      "enabled": true,
      "metadata": { "alt_index": 0 }
    }
  ],
  "alternatives": [
    {
      "index": 0,
      "option_index": 3,
      "id": "ALT_SKIP",
      "label": "Skip",
      "description": "Skip card reward",
      "enabled": true
    }
  ]
}
```
- For `hand_select` and all 5 card-select screens (`NSimpleCardSelectScreen`, `NDeckCardSelectScreen`, `NDeckUpgradeSelectScreen`, `NDeckTransformSelectScreen`, `NDeckEnchantSelectScreen`), `min_select`, `max_select`, `prompt`, `selected_indices`, `require_confirmation`, and `can_cancel` MUST reflect the real `CardSelectorPrefs` and active selection state.
- For `card_reward`, alternative buttons (e.g. Skip, Singing Bowl, Reroll) are listed in `overlay.alternatives` AND included in `overlay.options` with `kind: "card_reward_alternative"` so callers can invoke them via `choose_option` (or `skip` for skipping).

---

### 4.4 `POST /act`
Executes a single action or a sequential batch of actions on the main thread.

**Request Body (single action):**
```json
{
  "action": "play_card",
  "params": {
    "card_index": 0,
    "target_index": 0
  },
  "expected_state_version": 42,
  "wait_for_idle": true,
  "timeout_ms": 10000,
  "return_state": "standard"
}
```

**Request Body (batch):**
```json
{
  "actions": [
    { "action": "play_card", "params": { "card_index": 0, "target_index": 0 } },
    { "action": "end_turn", "params": {} }
  ],
  "expected_state_version": 42,
  "wait_for_idle": true,
  "timeout_ms": 15000,
  "return_state": "standard",
  "stop_on_error": true
}
```

**Request Fields:**
| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `action` | `string` | — | Single action name (mutually exclusive with `actions`) |
| `params` | `object` | `{}` | Parameters for `action` |
| `actions` | `array` | — | List of `{ "action": string, "params"?: object }` executed sequentially |
| `expected_state_version` | `int \| null` | `null` | Optimistic concurrency guard; fails with `409 STATE_VERSION_MISMATCH` if stale |
| `wait_for_idle` | `bool` | `true` | Wait for action queue and animations to settle after each action |
| `timeout_ms` | `int` | `10000` | Max wait duration in milliseconds (`100..60000`) |
| `return_state` | `string` | `"standard"` | `"none"`, `"summary"`, `"standard"`, or `"full"` |
| `stop_on_error` | `bool` | `true` | For batches, abort remaining actions on first failure |

**Supported Actions (18):**
| Action | `params` Schema | Behavior |
| --- | --- | --- |
| `start_run` | `{ "character_id": string, "seed"?: string, "ascension"?: int, "should_save"?: bool, "force"?: bool }` | Start a new run with chosen character (accepts full `ModelId` or case-insensitive entry/name like `"SampleHero"` or `"IRONCLAD"`). Defaults `should_save: false` for safe save-slot isolation. If `force: true`, abandons/cleans up an active run first. |
| `abandon_run` | `{ "delete_save"?: bool }` | Abandon active run and return to main menu. When called from `main_menu` with an existing save slot, requires `delete_save: true` (default `false` avoids accidentally deleting player saves). |
| `continue_run` | `{}` | Continue saved run from main menu. |
| `play_card` | `{ "card_index"?: int, "instance_id"?: string, "card_id"?: string, "target_index"?: int }` | Play a card from hand. `target_index` indexes `combat.enemies` (auto-selected if omitted and exactly 1 targetable enemy exists). |
| `use_potion` | `{ "slot": int, "target_index"?: int }` | Use potion in 0-based `slot`. |
| `discard_potion` | `{ "slot": int }` | Discard potion in 0-based `slot`. |
| `end_turn` | `{}` | End player combat turn. In Co-op (v1.3), marks local player ready to end turn without hanging while waiting for teammates (`details.waiting_for_teammates`). |
| `undo_end_turn` | `{}` | Enqueues `UndoEndPlayerTurnAction` in Co-op combat when local player is ready to end turn while teammates are still acting (v1.3; `details: { undone, turn_number }`). |
| `choose_option` | `{ "index"?: int, "id"?: string, "label"?: string }` | Choose an option from the active screen/overlay (event, dialogue, rest site, reward, card reward alternative, shop item/removal, treasure chest/relic, modal). In Co-op shared events & treasure voting (v1.3), submits the local vote without blocking for remote peers. |
| `choose_cards` | `{ "indices": int[], "confirm"?: bool, "cancel"?: bool }` | Select card(s) in `hand_select`, `card_reward`, or any of the 5 deck/simple card-select overlays (default `confirm: true`, `cancel: false`). |
| `proceed` | `{}` | Trigger proceed / continue / leave / confirm / dialogue-advance / game-over return-to-main-menu button on current screen. |
| `skip` | `{}` | Skip an optional prompt or reward (e.g., card reward skip button, or `TreasureRoomRelicSynchronizer.SkipRelicLocally()` in Co-op). |
| `map_move` | `{ "col"?: int, "row"?: int, "index"?: int, "cancel_vote"?: bool }` | Move to a reachable map node by `(col, row)` or 0-based `index` into `map.available_nodes`. In Co-op (v1.3), votes via `VoteForMapCoordAction` without failing while waiting for teammates, and `cancel_vote: true` cancels the active map vote. |
| `vote_next_act` | `{}` | Enqueues `VoteToMoveToNextActAction` for the current act index in Co-op transitions (v1.3; `details: { act_index, waiting_for_other_players }`). |
| `open_map` | `{}` | Open the Act map overlay during a run. |
| `close_map` | `{}` | Close the Act map overlay during a run. |
| `wait_idle` | `{ "timeout_ms"?: int }` | No-op action that waits until `is_idle == true`. |
| `wait_for` | `{ "screen"?: string, "overlay_type"?: string, "in_combat"?: bool, "round_gte"?: int, "state_version_gt"?: int, "is_idle"?: bool, "log_contains"?: string, "event_kind"?: string, "node_path"?: string, "lobby_player_count_gte"?: int, "in_run"?: bool, "all_players_ready_end_turn"?: bool, "teammate_ended_turn"?: bool, "map_votes_count_gte"?: int, "fresh"?: bool, "since_seq"?: int, "poll_interval_ms"?: int, "timeout_ms"?: int }` | Declarative predicate wait (v1.2 + v1.3 Co-op predicates). All specified conditions are AND-ed and evaluated every `poll_interval_ms` (default `50`, clamped `20..1000`) until satisfied or `timeout_ms` expires (`504 TIMEOUT` with `error.details.failed_predicates` and `error.details.last_observed`). For `event_kind` and `log_contains`, setting `fresh: true` snapshots the current event/log `latest_seq` at start so only newly arriving entries match, while `since_seq` sets an explicit minimum sequence cursor (`seq > since_seq`, taking precedence over `fresh`). |

**Response `data`:**
```json
{
  "results": [
    {
      "index": 0,
      "action": "play_card",
      "ok": true,
      "message": "Played Strike targeting Jaw Worm",
      "elapsed_ms": 215,
      "error": null,
      "details": null
    }
  ],
  "settled": true,
  "is_idle": true,
  "state": { "...": "GET /state payload according to return_state, or null if none" }
}
```

---

### 4.5 `POST /debug/console`
Executes a raw STS2 `DevConsole` command on the main thread and returns captured output.

**Request Body:**
```json
{
  "command": "card STRIKE_IRONCLAD",
  "wait_for_idle": true,
  "timeout_ms": 5000
}
```

**Response `data`:**
```json
{
  "command": "card STRIKE_IRONCLAD",
  "success": true,
  "output": "Added Strike to hand.",
  "log_lines": ["Added Strike to hand."],
  "elapsed_ms": 14
}
```
- When `DevConsole` runs the command and returns a `CmdResult`, HTTP status is `200` with `ok: true` and `data.success` reflecting command success/failure.
- When `DevConsole` is unavailable or throws an unexpected exception, returns HTTP `503`/`500` with `ok: false` and `error.code: "NOT_READY"` or `"CONSOLE_ERROR"`.

---

### 4.6 `POST /debug/helper`
High-level mod-testing helpers (backed by direct STS2 API or `DevConsole`).

**Request Body:**
```json
{
  "helper": "spawn_card",
  "params": {
    "card_id": "CARD.SAMPLE_ICE_BOLT",
    "pile": "hand",
    "count": 1,
    "upgraded": false
  },
  "wait_for_idle": true,
  "timeout_ms": 5000
}
```

**Supported Helpers (24):**
| `helper` | `params` Schema | Behavior |
| --- | --- | --- |
| `set_timescale` | `{ "scale": float }` | Sets `Engine.TimeScale` (clamped `0.1..10.0`). |
| `spawn_card` | `{ "card_id": string, "pile"?: "hand"\|"draw"\|"discard"\|"exhaust"\|"deck", "count"?: int, "upgraded"?: bool }` | Adds card(s) to target pile (default `pile: "hand"`, `count: 1`). |
| `spawn_relic` | `{ "relic_id": string }` | Grants a relic to the current player. |
| `spawn_potion` | `{ "potion_id": string, "slot"?: int }` | Grants a potion to the current player. |
| `set_hp` | `{ "hp": int, "max_hp"?: int, "target"?: "player"\|"enemy", "enemy_index"?: int }` | Sets HP (and optionally max HP) on player or target enemy. |
| `set_gold` | `{ "gold"?: int, "delta"?: int }` | Sets absolute gold or adjusts by `delta`. |
| `set_energy` | `{ "energy": int }` | Sets current combat energy. |
| `set_block` | `{ "block": int, "target"?: "player"\|"enemy", "enemy_index"?: int }` | Sets/grants block in combat. |
| `apply_power` | `{ "power_id": string, "amount": int, "target"?: "player"\|"enemy", "enemy_index"?: int }` | Applies a power/buff/debuff in combat. |
| `kill_all_enemies` | `{}` | Kills all living enemies in current combat. |
| `win_combat` | `{}` | Immediately wins the current combat. |
| `start_encounter` | `{ "encounter_id": string }` | Starts/jumps to a specific combat encounter. |
| `open_room` | `{ "room_type": string, "event_id"?: string }` | Enters a room type (`"shop"`, `"rest"`, `"treasure"`, `"event"`, `"boss"`, etc.). |
| `draw_cards` | `{ "count": int }` | Draws `count` cards in combat. |
| `heal_full` | `{}` | Restores player to full HP. |
| `pause_tree` | `{ "paused": bool }` | Sets `SceneTree.Paused` (v1.2). Frame ticking uses Godot's native `SceneTree.ProcessFrame` event subscription (`BridgeRuntimeNode`, rather than a custom `Node` subclass) so the bridge remains responsive while paused. Calling `pause_tree(paused: false)` bypasses the HTTP mutation gate (and clears any pending re-pause) so callers can always recover from a paused state. |
| `step_frames` | `{ "frames"?: int }` | Unpauses `SceneTree` for `frames` (`1..120`, default `1`) `ProcessFrame` ticks, then re-pauses (v1.2) for frame-accurate VFX/Spine inspection. |
| `coop_host` | `{ "port"?: int (33771), "max_players"?: int (4, 2..4), "character_id"?: string, "seed"?: string, "ascension"?: int (0..20), "should_save"?: bool (false) }` | Hosts a local ENet Co-op lobby via `NetHostGameService.StartENetHost` + `StartRunLobby` (v1.3; defaults `should_save: false`). |
| `coop_join` | `{ "host"?: string ("127.0.0.1"), "port"?: int (33771), "net_id"?: ulong (1001), "character_id"?: string, "should_save"?: bool (false) }` | Joins a local ENet Co-op lobby via `ENetClientConnectionInitializer` + `JoinFlow` + `StartRunLobby` (v1.3; defaults `should_save: false`). |
| `coop_ready` | `{ "ready"?: bool (true) }` | Sets local Co-op lobby readiness (`StartRunLobby.SetReady`); when all lobby players are ready, embarks cleanly into a multiplayer run (v1.3). |
| `coop_set_character` | `{ "character_id": string }` | Changes local character inside an active Co-op lobby (v1.3). |
| `coop_disconnect` | `{}` | Disconnects and cleans up the active Co-op lobby/ENet session (v1.3). |
| `coop_status` | `{}` | Read-only snapshot of `CoopLobbyManager` state (`active`, `role`, `players[]`, etc.) (v1.3). |
| `list_helpers` | `{}` | Returns the list of helpers implemented by the running bridge. |

**Response `data`:**
```json
{
  "helper": "spawn_card",
  "message": "Spawned 1x CARD.SAMPLE_ICE_BOLT into hand.",
  "console_command": "card SAMPLE_ICE_BOLT",
  "console_output": "Added Ice Bolt to hand.",
  "details": {
    "card_id": "CARD.SAMPLE_ICE_BOLT",
    "pile": "hand",
    "count": 1
  }
}
```

---

### 4.7 `GET /catalog`
Dynamically queries runtime-registered entities from `ModelDb` (and loaded mods). MUST include modded entities registered at runtime (e.g., custom character mods via third-party library mods).

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `kind` | `string` | *(required)* | `characters`, `cards`, `relics`, `potions`, `powers`, `encounters`, `events`, `monsters`, `acts`, or `mods` |
| `query` | `string` | `""` | Case-insensitive substring match against `id`, `entry`, `name`, `description`, `mod_id`, or `type_name` |
| `mod_only` | `bool` | `false` | Return only non-vanilla / modded entities |
| `character_id` | `string` | `""` | Optional filter by character/pool ID |
| `limit` | `int` | `100` | Max items (`1..1000`) |
| `offset` | `int` | `0` | Pagination offset |

**Response `data`:**
```json
{
  "kind": "cards",
  "total": 482,
  "filtered": 18,
  "offset": 0,
  "limit": 100,
  "items": [
    {
      "id": "CARD.SAMPLEMOD-ICE_SHARD",
      "entry": "SAMPLEMOD-ICE_SHARD",
      "category": "CARD",
      "name": "Ice Shard",
      "description": "Deal 8 damage. Apply 2 Frost.",
      "is_modded": true,
      "mod_id": "SampleMod",
      "type_name": "SampleMod.Cards.IceShard",
      "metadata": {
        "card_type": "attack",
        "rarity": "basic",
        "cost": 1,
        "target_type": "any_enemy",
        "pool": "SampleMod"
      }
    }
  ]
}
```

---

### 4.8 `GET /scene`
Inspects the live Godot `SceneTree` starting at `path`.

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `path` | `string` | `"/root"` | Starting Godot `NodePath` |
| `max_depth` | `int` | `3` | Traversal depth (`0..12`) |
| `filter` | `string` | `""` | Case-insensitive substring filter on node `name`, `godot_class`, or `csharp_type` (retains ancestor chain to matching nodes) |
| `clickable_only` | `bool` | `false` | Filter to interactive UI nodes (`NClickableControl`, `BaseButton`, `NCardHolder`, `LineEdit`, `TextEdit`, `OptionButton`, `Range`) while retaining ancestor chain (v1.2) |
| `type_filter` | `string` | `""` | Case-insensitive substring filter matching node's Godot class, C# type, or base type hierarchy (v1.2) |
| `visible_only` | `bool` | `false` | Skip invisible `CanvasItem`/`Window` subtrees |
| `include_props` | `bool` | `true` | Include transform/control/text/global_rect/is_clickable/enabled/animation properties |
| `max_nodes` | `int` | `300` | Safety cap on total serialized nodes (`1..2000`) |

**Response `data`:**
```json
{
  "root_path": "/root",
  "node_count": 42,
  "truncated": false,
  "tree": {
    "ref": "n0",
    "name": "root",
    "path": "/root",
    "godot_class": "Window",
    "csharp_type": "Godot.Window",
    "visible": true,
    "child_count": 3,
    "props": {
      "position": { "x": 0.0, "y": 0.0 },
      "global_position": { "x": 0.0, "y": 0.0 },
      "size": { "x": 1920.0, "y": 1080.0 },
      "global_rect": { "x": 0.0, "y": 0.0, "width": 1920.0, "height": 1080.0 },
      "scale": { "x": 1.0, "y": 1.0 },
      "rotation_degrees": 0.0,
      "z_index": 0,
      "modulate": "#ffffffff",
      "text": null,
      "is_clickable": false,
      "enabled": true
    },
    "animation": {
      "kind": "SpineSprite",
      "current_animation": "idle_loop",
      "queued_animations": [],
      "is_playing": true,
      "speed_scale": 1.0,
      "skin": "default",
      "animations": ["idle_loop", "attack", "hit", "defend"]
    },
    "children": []
  }
}
```
- `ref` is a short deterministic per-snapshot handle (`"n0"`, `"n1"`, ...) stored in memory until the next `GET /scene` snapshot and accepted by `POST /scene/set`, `POST /scene/action`, and `POST /screenshot` (`highlight_paths`).
- `props.global_rect` is populated on `Control` nodes (`GetGlobalRect()`); `null` on non-Control nodes.
- `props.is_clickable` (`bool`) and `props.enabled` (`bool`) report whether a node is an interactive UI control and currently enabled.
- `animation` is `null` for nodes that are not `AnimationPlayer`, `AnimatedSprite2D`, or Spine visual nodes.
- `animation.animations` lists ALL available animation names (via GC-safe `MegaSprite` / `MegaSkeletonDataResource` for Spine, `GetAnimationList()` for `AnimationPlayer`, `SpriteFrames.GetAnimationNames()` for `AnimatedSprite2D`).

---

### 4.9 `POST /scene/set`
Safely updates a node property on the Godot main thread (for UI/layout/animation debugging). Accepts `path` OR a `ref` from the latest `GET /scene` snapshot.

**Request Body:**
```json
{
  "path": "/root/NGame/SomePanel",
  "ref": null,
  "property": "visible",
  "value": false
}
```

**Supported Value Types:**
- Primitives: `bool`, `int`, `float`, `string`
- `Vector2`: `{ "x": 100.0, "y": 200.0 }` or `[100.0, 200.0]`
- `Color`: `"#rrggbbaa"` / `"#rrggbb"` or `{ "r": 1.0, "g": 1.0, "b": 1.0, "a": 1.0 }`
- Animation helper: setting `"current_animation"` on an `AnimationPlayer`, `AnimatedSprite2D`, or `SpineSprite` plays that animation cleanly on the main thread.

**Response `data`:**
```json
{
  "path": "/root/NGame/SomePanel",
  "ref": "n3",
  "property": "visible",
  "old_value": true,
  "new_value": false
}
```

---

### 4.9b `POST /scene/action` (v1.2)
Performs safe interactive UI actions or bounded method calls on a Godot node on the main thread (enabling interaction with custom mod UI controls). Target is specified by `path` OR `ref` from the latest `GET /scene` snapshot.

**Request Body:**
```json
{
  "path": null,
  "ref": "n4",
  "action": "click",
  "text": null,
  "method": null,
  "args": []
}
```

**Supported Actions:**
| `action` | Extra Fields | Behavior |
| --- | --- | --- |
| `click` | — | Calls `NClickableControl.ForceClick()`, `BaseButton` press signal, or `NCardHolder.Pressed`. |
| `focus` | — | Calls `Control.GrabFocus()`. |
| `hover` | — | Triggers hover/mouse-entered behavior on a `Control` / `NClickableControl`. |
| `set_text` | `text: string` | Sets `LineEdit.Text` or `TextEdit.Text` and emits `text_changed`. |
| `invoke` | `method: string`, `args?: any[]` | Invokes a safe parameterless or primitive-argument method via C# reflection / `GodotObject.Call`. All leading-`_` Godot lifecycle overrides (`_Notification`, `_ExitTree`, `_Ready`, `_Process`, etc.) and dangerous methods (`Free`, `QueueFree`, `Execute`, `ShellOpen`, `Kill`, `Delete`, `System.IO`/`System.Diagnostics.Process` helpers) are rejected with `403 FORBIDDEN`. |

**Response `data`:**
```json
{
  "path": "/root/NGame/ModPanel/ToggleButton",
  "ref": "n4",
  "action": "click",
  "method": null,
  "result": null,
  "message": "Clicked ToggleButton via NClickableControl.ForceClick()."
}
```

---

### 4.10 `POST /screenshot`
Captures the game's Godot `Viewport` directly to a PNG file on the main thread (completely **focusless** — does not require foreground focus or OS screen capture).

**Request Body:**
```json
{
  "path": "<PATH_TO_REPO>/screenshots/combat_01.png",
  "viewport_path": null,
  "max_width": null,
  "crop_node_path": null,
  "crop_rect": null,
  "annotate_clickable": false,
  "highlight_paths": null,
  "include_base64": false
}
```

**Request Fields:**
| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `path` | `string \| null` | `null` | Output PNG path; auto-generated inside `STS2_MCP_SCREENSHOT_DIR` if omitted. Must end in `.png` (if extensionless, `.png` is appended; non-`.png` extensions fail with `400 INVALID_ARGUMENT`). Rejects `..` traversal, NUL bytes, UNC/device paths, and Windows NTFS Alternate Data Streams (`:`); explicit absolute paths are restricted to allowed screenshot directories (`STS2_MCP_SCREENSHOT_DIR`, `<temp>`, or workspace `screenshots/`/`reports/`) and cannot write into system, game, or save directories. |
| `viewport_path` | `string \| null` | `null` | Optional `SubViewport` node path; uses primary root `Viewport` if omitted |
| `max_width` | `int \| null` | `null` | Optional proportional downscale width applied **after cropping and before drawing annotations**, so 2px bounding-box outlines render crisply at final output resolution and `annotations[].rect` coordinates match the output PNG dimensions |
| `crop_node_path` | `string \| null` | `null` | Optional Godot `NodePath` to a `Control` node (or `Node2D` with bounds); crops screenshot to its viewport-clamped `global_rect` |
| `crop_rect` | `object \| null` | `null` | Optional explicit `{ "x": int, "y": int, "width": int, "height": int }` pixel crop rect (mutually exclusive with `crop_node_path`) |
| `annotate_clickable` | `bool` | `false` | Draws high-contrast 2px bounding-box outlines onto the offscreen image copy around visible clickable UI nodes and returns `annotations[]` (v1.2; never modifies live scene) |
| `highlight_paths` | `string[] \| null` | `null` | Optional list of Godot `NodePath`s or scene `ref`s (`"n0"`, ...) to outline onto the offscreen image copy and include in `annotations[]` (v1.2) |
| `include_base64` | `bool` | `false` | Include base64-encoded PNG data in `data.png_base64` |

**Response `data`:**
```json
{
  "path": "<PATH_TO_REPO>/screenshots/combat_01.png",
  "width": 640,
  "height": 480,
  "full_width": 1920,
  "full_height": 1080,
  "cropped": true,
  "crop_rect": { "x": 120, "y": 240, "width": 640, "height": 480 },
  "annotations": [
    {
      "ref": "n4",
      "path": "/root/NGame/CurrentRun/CombatUi/EndTurnButton",
      "name": "EndTurnButton",
      "godot_class": "NEndTurnButton",
      "rect": { "x": 1620, "y": 820, "width": 220, "height": 90 },
      "color": "#ff4444"
    }
  ],
  "bytes": 142890,
  "timestamp_utc": "2026-12-22T23:41:12.450Z",
  "screen": "combat",
  "png_base64": null
}
```

---

### 4.11 Isolated Run Snapshots (v1.1)

Checkpointing endpoints serialize and reload the live `RunState` to an **isolated snapshot directory** (`STS2_MCP_SNAPSHOT_DIR`, default `<temp>/sts2_mcp_snapshots`) so test checkpoints NEVER touch or overwrite the player's real `current_run.save`.

Snapshot `name` MUST match `^[A-Za-z0-9_-]{1,64}$` (otherwise `400 INVALID_ARGUMENT`).

#### `POST /snapshot/save`
Saves the active run state to `<snapshot_dir>/<name>.json`.

**Request Body:**
```json
{
  "name": "before_boss_01",
  "overwrite": true
}
```

**Response `data`:**
```json
{
  "name": "before_boss_01",
  "path": "<temp>/sts2_mcp_snapshots/before_boss_01.json",
  "bytes": 18420,
  "created_utc": "2026-12-23T00:20:01.123Z",
  "character_id": "CHARACTER.IRONCLAD",
  "act_index": 0,
  "floor": 3,
  "hp": 68,
  "max_hp": 72,
  "gold": 145,
  "seed": "MCPSMOKE01",
  "in_combat": false
}
```
- Returns `409 ILLEGAL_ACTION` if no run is currently in progress, or if the active run is a multiplayer run (isolated snapshots are singleplayer-only).
- Returns `409 ALREADY_EXISTS` if `<name>.json` exists and `overwrite` is `false`.
- Preserves `preFinishedRoom` when `RunState.CurrentRoom.IsPreFinished == true` (`RunManager.Instance.ToSave(preFinishedRoom)`), matching STS2's native save semantics so finished combat and event rooms reload accurately.

#### `POST /snapshot/load`
Reloads a previously saved snapshot cleanly in memory (with `shouldSave: false` / isolated from `SaveManager`'s real save slot).

**Request Body:**
```json
{
  "name": "before_boss_01",
  "wait_for_idle": true,
  "timeout_ms": 15000,
  "return_state": "standard"
}
```

**Response `data`:**
```json
{
  "name": "before_boss_01",
  "path": "<temp>/sts2_mcp_snapshots/before_boss_01.json",
  "loaded": true,
  "settled": true,
  "is_idle": true,
  "state": { "...": "GET /state payload according to return_state, or null if none" }
}
```
- Returns `404 NOT_FOUND` if the named snapshot does not exist.
- Returns `409 ILLEGAL_ACTION` if an active multiplayer run is in progress or if the saved snapshot is a multiplayer run (singleplayer-only). Any active local Co-op lobby is disconnected cleanly before loading.
- Caveat: like STS2's own save format (`RunManager.ToSave(preFinishedRoom)`), saving mid-combat captures run/room state at room/encounter entry (while preserving `preFinishedRoom` once a room is pre-finished); reloading restores exact run HP, max HP, gold, deck, relics, potions, floor, seed, and re-enters the room cleanly.

#### `GET /snapshot/list`
Lists all saved snapshots in `STS2_MCP_SNAPSHOT_DIR`.

**Response `data`:**
```json
{
  "directory": "<temp>/sts2_mcp_snapshots",
  "count": 1,
  "snapshots": [
    {
      "name": "before_boss_01",
      "path": "<temp>/sts2_mcp_snapshots/before_boss_01.json",
      "bytes": 18420,
      "modified_utc": "2026-12-23T00:20:01.123Z",
      "character_id": "CHARACTER.IRONCLAD",
      "act_index": 0,
      "floor": 3,
      "hp": 68,
      "max_hp": 72,
      "gold": 145,
      "seed": "MCPSMOKE01"
    }
  ]
}
```

#### `DELETE /snapshot`
Deletes a saved snapshot by name.

**Query Parameters:**
| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `name` | `string` | yes | Snapshot name (`^[A-Za-z0-9_-]{1,64}$`) |

**Response `data`:**
```json
{
  "name": "before_boss_01",
  "deleted": true,
  "path": "<temp>/sts2_mcp_snapshots/before_boss_01.json"
}
```

---

### 4.12 `GET /mod/diagnose` (v1.1 / v1.2 Harmony Audit)
Audits mod load status, reported mod errors, registered entity counts, localization / SmartFormat integrity, live Harmony patches / multi-mod conflicts (v1.2), and the bridge's private-reflection self-check (`bridge_reflection_audit`).

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `mod_id` | `string` | `""` | Optional specific mod ID (case-insensitive); if omitted, audits only mods in `ModLoadState.Loaded` (disabled/unloaded mods are excluded so they do not falsely fail `healthy`) |
| `include_vanilla` | `bool` | `false` | If `true` and `mod_id` is empty, also audits vanilla base-game entities |

**Response `data`:**
```json
{
  "mod_id": "SampleMod",
  "healthy": true,
  "mods": [
    {
      "id": "SampleMod",
      "name": "Sample Character Mod",
      "version": "v0.0.0",
      "loaded": true,
      "assembly_loaded": true,
      "has_dll": true,
      "has_pck": true,
      "load_errors": [],
      "entity_counts": {
        "characters": 1,
        "cards": 40,
        "relics": 5,
        "potions": 2,
        "powers": 8,
        "encounters": 0,
        "events": 0,
        "monsters": 0
      }
    }
  ],
  "localization_issues": [
    {
      "kind": "cards",
      "id": "CARD.SAMPLEMOD-EXAMPLE",
      "mod_id": "SampleMod",
      "field": "description",
      "issue_type": "missing_key",
      "value": "CARD.SAMPLEMOD-EXAMPLE.description",
      "message": "Localization key not found in LocManager."
    }
  ],
  "harmony_patches": [
    {
      "target_type": "MegaCrit.Sts2.Core.Models.CardModel",
      "target_method": "CanPlay",
      "owners": ["com.example.samplemod", "com.example.samplelib"],
      "prefix_count": 1,
      "postfix_count": 1,
      "transpiler_count": 0,
      "finalizer_count": 0,
      "has_multi_mod_conflict": true
    }
  ],
  "harmony_conflict_count": 1,
  "bridge_reflection_audit": {
    "ok": true,
    "checked_count": 55,
    "missing": []
  },
  "issue_count": 0,
  "summary": {
    "total_mods_checked": 1,
    "total_entities_checked": 56,
    "load_error_count": 0,
    "localization_issue_count": 0,
    "harmony_patch_count": 1,
    "harmony_conflict_count": 1
  }
}
```
- Canonical `issue_type` values: `"missing_key"`, `"format_error"`, `"empty_text"`, `"unresolved_placeholder"`, `"exception"`.
- `bridge_reflection_audit` is an additive runtime self-check (`ReflectionAudit.Run()`) verifying all private `BindingFlags.NonPublic` fields, properties (including setters), and methods (including parameter counts) that `Sts2McpBridge` reflects on `sts2.dll`. Each entry in `missing[]` reports `{ "owner", "kind", "type", "member", "reason" }` (plus `expected_params` / `actual_params` for methods) to surface game-patch reflection drift immediately.
- `healthy` is `true` when `load_error_count == 0 && localization_issue_count == 0` and (when `mod_id` is specified) the requested mod was found and loaded. Multi-mod Harmony overlaps (`harmony_conflict_count`) are surfaced as diagnostic warnings and do not fail `healthy`.

---

### 4.13 `GET /events` (v1.2)
Reads the bridge's lock-protected structured combat & run event ring buffer (default capacity `2000`, monotonic `seq >= 1`), populated from `CombatManager.Instance.History` (all 17 typed `CombatHistoryEntry` subclasses), `CombatManager` lifecycle events, and screen transitions, plus optional `RunState.MapPointHistory`. Non-blocking on buffered reads.

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `since_seq` | `int` | `0` | Return entries with `seq > since_seq` |
| `limit` | `int` | `100` | Max entries returned (`1..1000`) |
| `kind` | `string` | `""` | Optional comma-separated event kinds (e.g. `card_play_started,damage_received,power_received`) |
| `round` | `int \| null` | `null` | Optional filter to a specific combat round number |
| `actor` | `string` | `""` | Optional case-insensitive substring match against `actor_id` or `actor_name` |
| `include_run_history` | `bool` | `false` | If `true`, includes `run_history` (`RunState.MapPointHistory` floor-by-floor progression) |

**Canonical `kind` values:**
- CombatHistory (17): `"card_play_started"`, `"card_play_finished"`, `"card_drawn"`, `"card_discarded"`, `"card_exhausted"`, `"card_generated"`, `"card_afflicted"`, `"creature_attacked"`, `"damage_received"`, `"block_gained"`, `"energy_spent"`, `"monster_performed_move"`, `"orb_channeled"`, `"potion_used"`, `"power_received"`, `"stars_modified"`, `"summoned"`
- Lifecycle: `"combat_setup"`, `"combat_started"`, `"turn_started"`, `"turn_ended"`, `"combat_won"`, `"combat_ended"`, `"screen_changed"`

**Response `data`:**
```json
{
  "entries": [
    {
      "seq": 12,
      "timestamp_utc": "2026-12-23T04:30:01.120Z",
      "combat_id": 1,
      "round": 1,
      "side": "player",
      "kind": "damage_received",
      "actor_id": "MONSTER.JAW_WORM",
      "actor_name": "Jaw Worm",
      "summary": "Jaw Worm took 6 damage (blocked 0)",
      "details": {
        "damage": 6,
        "blocked": 0,
        "unblocked": 6,
        "was_killed": false
      }
    }
  ],
  "latest_seq": 12,
  "oldest_seq": 1,
  "dropped_count": 0,
  "total_buffered": 12,
  "has_more": false,
  "run_history": null
}
```

---

### 4.14 `GET /perf` (v1.2)
Returns live Godot 4 `Performance.GetMonitor(...)` metrics, orphan-node counts, and .NET GC/memory telemetry, with optional in-memory baseline reset and delta comparison for leak detection.

**Query Parameters:**
| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `reset_baseline` | `bool` | `false` | Save the current reading as the in-memory baseline for future diffs |
| `diff_baseline` | `bool` | `true` | Include `delta` comparing current metrics against stored baseline (if one exists) |

**Response `data`:**
```json
{
  "timestamp_utc": "2026-12-23T04:31:00.000Z",
  "fps": 60.0,
  "process_ms": 2.4,
  "physics_ms": 0.1,
  "memory_static_bytes": 184549376,
  "memory_static_max_bytes": 210000000,
  "object_count": 14820,
  "node_count": 1942,
  "orphan_node_count": 4,
  "draw_calls": 185,
  "video_mem_bytes": 312475648,
  "gc_heap_bytes": 96468992,
  "gc_gen0": 42,
  "gc_gen1": 12,
  "gc_gen2": 3,
  "working_set_bytes": 845152256,
  "is_paused": false,
  "baseline_set": true,
  "baseline_timestamp_utc": "2026-12-23T04:30:00.000Z",
  "delta": {
    "elapsed_ms": 60000,
    "orphan_node_delta": 0,
    "node_delta": 12,
    "object_delta": 45,
    "memory_static_delta_bytes": 1048576,
    "gc_heap_delta_bytes": 2097152,
    "working_set_delta_bytes": 4194304
  }
}
```

---

## 5. Notes on `state_version` and Settlement

1. `state_version` starts at `0` on bridge boot and increments (`Interlocked.Increment`) whenever:
   - A `POST /act` action mutates game state or finishes settling.
   - A `POST /debug/console`, `POST /debug/helper`, or `POST /snapshot/load` command mutates game state.
   - A screen transition or combat turn/round/hand/HP/overlay digest changes when observed on `GET /state`.
2. `is_idle` is `true` when the game is not running blocking combat actions (`ActionQueue`), scene transitions, or blocking modal transitions. Note: when a card/potion opens a choice overlay (`hand_select`, `card_select`, modal), `ActionQueueSet.IsEmpty` stays `false` (`GatheringPlayerChoice`) while `ActionExecutor.IsRunning` is `false` — this state IS treated as `is_idle: true` so the client can supply the required choice!
3. On `POST /act` or `POST /snapshot/load` with `wait_for_idle: true`, the bridge waits (polling on main thread / engine frame ticks) until `is_idle` becomes `true` for a brief stability window or until `timeout_ms` expires. If `timeout_ms` expires after the action was already dispatched, `data.settled` is `false` (or `504 TIMEOUT` if the action dispatch itself timed out).
