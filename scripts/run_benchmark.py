r"""Pluggable-policy multi-seed Spire-climbing Benchmark Harness for Slay the Spire 2.

Benchmarks built-in or custom player policies across multiple characters and deterministic
seeds against a live STS2 instance via `Sts2McpBridge`. Always starts runs with
`should_save: false` for strict save-slot isolation.

Built-in policies (`--policy`):
- `heuristic`       : Deterministic tactical STS2 heuristic (lethal check, block-to-incoming-
                      damage, power/debuff/orb priority, emergency potions, smart rewards/
                      shop/rest/event/map selection).
- `random`          : Seeded deterministic random policy over safe `legal_actions`.
- `llm`             : OpenAI-compatible HTTP chat-completions policy using `httpx` and
                      environment variables `STS2_BENCH_LLM_URL`, `STS2_BENCH_LLM_MODEL`,
                      `STS2_BENCH_LLM_API_KEY` (optional for local servers).
- `module:Class`    : Dynamic Python plugin loader (`pkg.mod:MyPolicy` or `path/to/bot.py:MyPolicy`).

Measures per-seed & aggregate gameplay metrics, `/events` combat telemetry, runtime/bridge
errors, and exact JSON vs `compact` Markdown vs `compact+diff` character & ~token savings (%).

Usage (PowerShell, from repository root):
    .\server\.venv\Scripts\python.exe .\scripts\run_benchmark.py `
        --policy heuristic --characters IRONCLAD --seeds BENCH01,BENCH02 `
        --max-floors 17 --timescale 4.0 --use-compact --use-diff --launch --stop-on-exit
"""

from __future__ import annotations

import abc
import argparse
import asyncio
import importlib
import importlib.util
import inspect
import json
import os
import random
import re
import shutil
import statistics
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SRC = REPO_ROOT / "server" / "src"
if str(SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(SERVER_SRC))

from sts2_mcp.bridge_client import BridgeClient as Sts2BridgeClient
from sts2_mcp.config import ServerConfig
from sts2_mcp.process_manager import ProcessManager, is_pid_running
from sts2_mcp.state_formatter import compute_state_diff, render_compact_state as format_compact_state

DEFAULT_OUTPUT_DIR = REPO_ROOT / "reports" / "benchmark"

_NUMBER_RE = re.compile(r"\b(\d+)\b")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_BRIDGE_ERROR_TOKENS = (
    "sts2mcpbridge",
    "httpbridgeserver",
    "actionexecutor",
    "devconsolebridge",
    "sceneinspector",
    "statereader",
    "snapshotmanager",
    "moddiagnostics",
    "eventrecorder",
    "perfmonitor",
    "bridgeruntimenode",
    "cooplobbymanager",
)
_UNSAFE_RANDOM_ACTIONS = frozenset({"abandon_run", "discard_potion", "undo_end_turn"})


def load_config(*, bridge_url: str | None = None, game_dir: str | None = None) -> ServerConfig:
    """Create a `ServerConfig` with optional CLI overrides."""
    kwargs: dict[str, Any] = {}
    if bridge_url:
        kwargs["bridge_url"] = bridge_url
    if game_dir:
        kwargs["game_dir"] = Path(game_dir)
    return ServerConfig(**kwargs)


def log_bench(tag: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


def _approx_tokens(char_count: int) -> int:
    return (char_count + 3) // 4 if char_count > 0 else 0


def _build_incremental_diff_payload(diff_obj: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Attach concise current legal_actions to an incremental diff so agents can act without full state."""
    payload = dict(diff_obj)
    payload["legal_actions"] = [
        {
            "action": a.get("action"),
            "params": a.get("params") or {},
        }
        for a in (state.get("legal_actions") or [])
    ]
    return payload


# ---------------------------------------------------------------------------
# Policy Abstraction & Built-in Implementations
# ---------------------------------------------------------------------------


class BasePolicy(abc.ABC):
    """Pluggable policy interface for STS2 multi-seed benchmarking."""

    name: str = "base"

    def on_run_start(self, *, character: str, seed: str, ascension: int) -> None:
        """Optional hook called before each (character, seed) run starts."""

    async def aclose(self) -> None:
        """Optional async cleanup hook called when benchmarking finishes."""

    @abc.abstractmethod
    def select_action(
        self,
        state: dict[str, Any],
        compact_text: str,
        diff_obj: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return `{"action": str, "params": dict, "reason": str}` (may also be async)."""


def _extract_first_int(text: str, default: int = 0) -> int:
    m = _NUMBER_RE.search(text or "")
    return int(m.group(1)) if m else default


def _compute_incoming_damage(combat: dict[str, Any]) -> int:
    direct = combat.get("incoming_damage")
    if isinstance(direct, (int, float)) and direct >= 0:
        return int(direct)
    total = 0
    for enemy in combat.get("enemies") or []:
        if not enemy.get("is_alive", True):
            continue
        intent = enemy.get("intent") or {}
        dmg = intent.get("damage")
        hits = intent.get("hits") or 1
        if isinstance(dmg, (int, float)) and dmg > 0:
            total += int(dmg) * max(1, int(hits))
    return total


def _card_text(card: dict[str, Any]) -> str:
    return f"{card.get('name', '')} {card.get('description', '')}".lower()


def _is_defensive_card(card: dict[str, Any]) -> bool:
    txt = _card_text(card)
    if (card.get("type") or "").lower() == "skill" and any(
        kw in txt for kw in ("block", "frost", "weak", "intangible", "buffer", "blur", "armor")
    ):
        return True
    return "gain " in txt and "block" in txt


def _is_junk_card(card: dict[str, Any]) -> bool:
    if (card.get("type") or "").lower() in ("curse", "status"):
        txt = _card_text(card)
        return "draw" not in txt and "energy" not in txt
    return False


def _score_target_enemy(enemy: dict[str, Any], est_dmg: int) -> float:
    hp = int(enemy.get("hp", 1))
    block = int(enemy.get("block", 0))
    eff_hp = hp + block
    intent = enemy.get("intent") or {}
    inc_dmg = int(intent.get("damage") or 0) * max(1, int(intent.get("hits") or 1))

    score = 0.0
    if est_dmg > 0 and eff_hp <= est_dmg:
        score += 130.0 + inc_dmg * 3.0
    score += inc_dmg * 2.5
    score += max(0.0, 60.0 - eff_hp * 0.4)
    if (intent.get("type") or "").lower() in ("summon", "buff", "debuff_strong"):
        score += 12.0
    return score


def _score_card_option(opt: dict[str, Any], *, want_best: bool) -> float:
    label = (opt.get("label") or "").lower()
    desc = (opt.get("description") or "").lower()
    meta = opt.get("metadata") or {}
    rarity = str(meta.get("rarity") or "").lower()
    ctype = str(meta.get("card_type") or meta.get("type") or "").lower()
    upgraded = bool(meta.get("upgraded")) or ("+" in label)

    val = 10.0
    if ctype in ("curse", "status"):
        val = -50.0
    elif rarity == "rare":
        val += 30.0
    elif rarity == "uncommon":
        val += 18.0
    elif rarity == "common":
        val += 8.0
    elif rarity == "basic" or "strike" in label or "defend" in label:
        val -= 8.0

    if ctype == "power":
        val += 10.0
    elif ctype == "attack":
        val += 6.0
    elif ctype == "skill":
        val += 4.0

    if upgraded:
        val += 12.0
    if any(k in desc for k in ("draw", "energy", "frost", "vulnerable", "strength", "block")):
        val += 5.0
    return val if want_best else -val


class HeuristicPolicy(BasePolicy):
    """Deterministic tactical heuristic policy covering all STS2 screens."""

    name = "heuristic"

    def select_action(
        self,
        state: dict[str, Any],
        compact_text: str,
        diff_obj: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        del compact_text, diff_obj
        failed_keys: set[str] = context.get("failed_keys") or set()
        screen = state.get("screen") or "unknown"
        overlay = state.get("overlay") or {}
        ov_type = overlay.get("type")

        if screen == "combat" and state.get("in_combat") and not ov_type:
            action, params, reason = self._choose_combat(state, failed_keys)
        else:
            action, params, reason = self._choose_non_combat(state, failed_keys, context)

        return {"action": action, "params": params, "reason": reason}

    def _choose_combat(
        self,
        state: dict[str, Any],
        failed_keys: set[str],
    ) -> tuple[str, dict[str, Any], str]:
        combat = state.get("combat") or {}
        run_obj = state.get("run") or {}
        player = combat.get("player") or {}
        hand = combat.get("hand") or []
        enemies = combat.get("enemies") or []
        legal = state.get("legal_actions") or []

        hp = int(player.get("hp", 1))
        max_hp = max(1, int(player.get("max_hp", hp)))
        block = int(player.get("block", 0))
        energy = int(player.get("energy", 0))
        round_num = int(combat.get("round", 1))
        incoming = _compute_incoming_damage(combat)
        unblocked = max(0, incoming - block)
        hp_ratio = hp / max_hp

        alive_enemies = [e for e in enemies if e.get("is_alive", True)]
        targetable_enemies = [e for e in alive_enemies if e.get("is_targetable", True)]
        enemies_by_idx = {int(e["index"]): e for e in enemies if "index" in e}
        hand_by_idx = {int(c["index"]): c for c in hand if "index" in c}

        # 1. Emergency potion save
        if (unblocked >= hp or (hp_ratio < 0.45 and unblocked > 6)) and legal:
            potions_by_slot = {int(p["slot"]): p for p in (run_obj.get("potions") or []) if "slot" in p}
            best_pot: tuple[float, dict[str, Any], str] | None = None
            for act in legal:
                if act.get("action") != "use_potion":
                    continue
                params = dict(act.get("params") or {})
                key = f"use_potion:{json.dumps(params, sort_keys=True)}"
                if key in failed_keys:
                    continue
                slot = params.get("slot")
                pot = potions_by_slot.get(int(slot)) if slot is not None else None
                if not pot:
                    continue
                ptxt = f"{pot.get('name', '')} {pot.get('description', '')}".lower()
                pscore = 10.0
                if any(k in ptxt for k in ("heal", "regen", "fairy", "blood", "fruit")):
                    pscore += 60.0 if hp_ratio < 0.55 else 5.0
                if any(k in ptxt for k in ("block", "dexterity", "weak", "intangible", "armor")):
                    pscore += 50.0 if unblocked > 0 else 0.0
                if any(k in ptxt for k in ("damage", "fire", "explosive", "poison", "fear")):
                    pscore += 40.0 if unblocked >= hp else 15.0
                if pscore >= 40.0 and (best_pot is None or pscore > best_pot[0]):
                    best_pot = (pscore, params, f"Emergency potion {pot.get('name')}")
            if best_pot is not None:
                return "use_potion", best_pot[1], best_pot[2]

        # 2. Evaluate all legal play_card actions (lethal -> powers/debuffs/block -> attacks)
        best_play: tuple[float, dict[str, Any], str] | None = None
        for act in legal:
            if act.get("action") != "play_card":
                continue
            params = dict(act.get("params") or {})
            key = f"play_card:{json.dumps(params, sort_keys=True)}"
            if key in failed_keys:
                continue

            cidx = params.get("card_index")
            card = hand_by_idx.get(int(cidx)) if cidx is not None else None
            if card is None or _is_junk_card(card):
                continue

            ctype = (card.get("type") or "").lower()
            cost = card.get("cost")
            cost_val = int(cost) if isinstance(cost, int) and cost >= 0 else 1
            cost_x = bool(card.get("cost_x"))
            if cost_x and energy <= 0:
                continue

            txt = _card_text(card)
            num = _extract_first_int(card.get("description", ""), default=6)
            score = 0.0

            if cost_val == 0 and not cost_x:
                score += 45.0
            if "energy" in txt or "gain [" in txt:
                score += 38.0
            if "draw" in txt:
                score += 22.0
            if any(k in txt for k in ("channel", "frost", "lightning", "orb")):
                score += 20.0
            if any(k in txt for k in ("vulnerable", "weak", "poison", "strength")):
                score += 18.0
            if card.get("upgraded"):
                score += 6.0

            if ctype == "power":
                score += -40.0 if unblocked >= hp else (65.0 if round_num <= 3 else 35.0)
            elif _is_defensive_card(card):
                if unblocked > 0:
                    useful = min(max(4, num), unblocked)
                    urgency = 2.6 if unblocked >= hp else (1.9 if hp_ratio < 0.65 else 1.4)
                    score += 25.0 + useful * urgency
                elif any(k in txt for k in ("draw", "damage", "channel", "frost", "energy")):
                    score += 12.0
                else:
                    score -= 15.0
            elif ctype == "attack":
                est_dmg = max(5, num)
                eff_cost = max(1, energy if cost_x else cost_val)
                score += 24.0 + (est_dmg / eff_cost) * 2.4

                target_type = (card.get("target_type") or "").lower()
                if target_type == "all_enemies":
                    score += 14.0 * len(alive_enemies)
                    if alive_enemies and all(
                        int(e.get("hp", 999)) + int(e.get("block", 0)) <= est_dmg for e in alive_enemies
                    ):
                        score += 220.0  # Immediate AoE lethal!
                elif "target_index" in params:
                    t_enemy = enemies_by_idx.get(int(params["target_index"]))
                    if t_enemy is not None:
                        score += _score_target_enemy(t_enemy, est_dmg) * 0.6
                        if len(alive_enemies) == 1 and int(t_enemy.get("hp", 999)) + int(t_enemy.get("block", 0)) <= est_dmg:
                            score += 220.0  # Single-target lethal!
                elif len(targetable_enemies) == 1:
                    t_enemy = targetable_enemies[0]
                    if int(t_enemy.get("hp", 999)) + int(t_enemy.get("block", 0)) <= est_dmg:
                        score += 200.0
            elif ctype == "skill":
                score += 18.0
                if "exhaust" in txt and "choose" in txt and len(hand) <= 1:
                    score -= 20.0

            if unblocked > 0 and not _is_defensive_card(card) and cost_val >= energy and unblocked >= hp * 0.35:
                score -= 12.0

            if score > 0 and (best_play is None or score > best_play[0]):
                best_play = (score, params, f"Play {card.get('name')} (score={score:.1f})")

        if best_play is not None:
            return "play_card", best_play[1], best_play[2]
        return "end_turn", {}, f"End turn (R{round_num}, E={energy}, blk={block}, inc={incoming})"

    def _choose_non_combat(
        self,
        state: dict[str, Any],
        failed_keys: set[str],
        context: dict[str, Any],
    ) -> tuple[str, dict[str, Any], str]:
        screen = state.get("screen") or "unknown"
        overlay = state.get("overlay") or {}
        ov_type = overlay.get("type") or screen
        options = overlay.get("options") or []
        alternatives = overlay.get("alternatives") or []
        legal = state.get("legal_actions") or []
        run_obj = state.get("run") or {}

        hp = int(run_obj.get("hp", 50))
        max_hp = max(1, int(run_obj.get("max_hp", 50)))
        hp_ratio = hp / max_hp
        gold = int(run_obj.get("gold", 0))
        deck_count = int(run_obj.get("deck_count", 10))
        max_potions = int(run_obj.get("max_potion_slots", 3))
        has_open_potion_slot = len(run_obj.get("potions") or []) < max_potions

        shop_purchases = int(context.get("shop_purchases_this_floor", 0))
        shop_removed = bool(context.get("shop_removed_this_floor", False))
        skipped_card_reward = bool(context.get("skipped_card_reward_this_floor", False))
        enabled_opts = [o for o in options if o.get("enabled", True)]

        def _failed(action: str, params: dict[str, Any]) -> bool:
            return f"{action}:{json.dumps(params, sort_keys=True)}" in failed_keys

        if screen in ("game_over", "victory") or ov_type in ("game_over", "victory"):
            if not _failed("proceed", {}):
                return "proceed", {}, f"Proceed from {screen}"

        if ov_type == "dialogue" and not _failed("proceed", {}):
            return "proceed", {}, "Advance dialogue"

        if screen == "card_reward" or ov_type == "card_reward":
            card_opts = [o for o in enabled_opts if (o.get("kind") or "") != "card_reward_alternative"]
            if card_opts:
                scored = sorted(card_opts, key=lambda o: _score_card_option(o, want_best=True), reverse=True)
                best = scored[0]
                best_score = _score_card_option(best, want_best=True)
                should_skip = deck_count >= 24 and best_score < 25.0 and bool(overlay.get("can_skip"))
                if not should_skip:
                    params = {"indices": [int(best["index"])], "confirm": True}
                    if not _failed("choose_cards", params):
                        return "choose_cards", params, f"Pick card reward: {best.get('label')}"
                    opt_params = {"index": int(best["index"])}
                    if not _failed("choose_option", opt_params):
                        return "choose_option", opt_params, f"Pick card reward: {best.get('label')}"

            alt_opts = [o for o in enabled_opts if (o.get("kind") or "") == "card_reward_alternative"]
            bowl = next((a for a in alt_opts if "bowl" in (a.get("label") or "").lower()), None)
            if bowl is None:
                bowl_alt = next(
                    (a for a in alternatives if isinstance(a, dict) and a.get("enabled", True) and "bowl" in (a.get("label") or "").lower()),
                    None,
                )
                if bowl_alt is not None and bowl_alt.get("option_index") is not None:
                    bowl = {"index": bowl_alt["option_index"], "label": bowl_alt.get("label")}
            if bowl is not None and bowl.get("index") is not None:
                bp = {"index": int(bowl["index"])}
                if not _failed("choose_option", bp):
                    return "choose_option", bp, f"Take alternative: {bowl.get('label')}"
            if overlay.get("can_skip") and not _failed("skip", {}):
                return "skip", {}, "Skip card reward"
            if overlay.get("can_proceed") and not _failed("proceed", {}):
                return "proceed", {}, "Proceed from card reward"

        if ov_type in ("hand_select", "card_select", "card_choice"):
            prompt_l = f"{overlay.get('title', '')} {overlay.get('prompt', '')}".lower()
            want_best = not any(kw in prompt_l for kw in ("discard", "exhaust", "remove", "purge", "curse"))
            min_sel = max(0, int(overlay.get("min_select") or 0))
            max_sel = max(min_sel, int(overlay.get("max_select") or max(1, min_sel)))
            selected = set(int(i) for i in (overlay.get("selected_indices") or []))
            if enabled_opts:
                target_n = min(max(1, min_sel) if (min_sel > 0 or want_best) else 0, max_sel, len(enabled_opts))
                if target_n == 0 and overlay.get("can_skip") and not _failed("skip", {}):
                    return "skip", {}, f"Skip optional {ov_type}"
                if len(selected) >= target_n and target_n > 0:
                    if not _failed("choose_cards", {"indices": [], "confirm": True}):
                        return "choose_cards", {"indices": [], "confirm": True}, f"Confirm {ov_type}"
                    if overlay.get("can_proceed") and not _failed("proceed", {}):
                        return "proceed", {}, f"Proceed {ov_type}"
                cands = [o for o in enabled_opts if int(o["index"]) not in selected] or enabled_opts
                scored = sorted(cands, key=lambda o: _score_card_option(o, want_best=want_best), reverse=True)
                need = max(1, target_n - len(selected))
                params = {"indices": [int(o["index"]) for o in scored[:need]], "confirm": True}
                if not _failed("choose_cards", params):
                    return "choose_cards", params, f"{ov_type}: choose {[o.get('label') for o in scored[:need]]}"
            if overlay.get("can_proceed") and not _failed("proceed", {}):
                return "proceed", {}, f"Proceed {ov_type}"
            if overlay.get("can_skip") and not _failed("skip", {}):
                return "skip", {}, f"Skip {ov_type}"
            if overlay.get("can_cancel") and not _failed("choose_cards", {"indices": [], "cancel": True}):
                return "choose_cards", {"indices": [], "cancel": True}, f"Cancel {ov_type}"

        if screen == "rewards" or ov_type == "rewards":
            for opt in enabled_opts:
                kind = (opt.get("kind") or "").lower()
                label_l = (opt.get("label") or "").lower()
                if ("potion" in kind or "potion" in label_l) and not has_open_potion_slot:
                    continue
                if skipped_card_reward and ("card" in kind or "card" in label_l):
                    continue
                params = {"index": int(opt["index"])}
                if not _failed("choose_option", params):
                    return "choose_option", params, f"Claim reward: {opt.get('label')}"
            if overlay.get("can_proceed") and not _failed("proceed", {}):
                return "proceed", {}, "Proceed from rewards"

        if screen == "rest_site" or ov_type == "rest_site":
            if enabled_opts:
                rest_opt = next((o for o in enabled_opts if any(k in f"{o.get('id','')} {o.get('label','')}".lower() for k in ("rest", "heal"))), None)
                smith_opt = next((o for o in enabled_opts if any(k in f"{o.get('id','')} {o.get('label','')}".lower() for k in ("smith", "upgrade"))), None)
                preferred = rest_opt if hp_ratio < 0.72 else (smith_opt or rest_opt)
                seen: set[int] = set()
                for opt in [o for o in (preferred, smith_opt, rest_opt, *enabled_opts) if o is not None]:
                    idx = int(opt["index"])
                    if idx in seen:
                        continue
                    seen.add(idx)
                    if not _failed("choose_option", {"index": idx}):
                        return "choose_option", {"index": idx}, f"Rest site: {opt.get('label')}"
            if overlay.get("can_proceed") and not _failed("proceed", {}):
                return "proceed", {}, "Leave rest site"

        if screen == "shop" or ov_type == "shop":
            if len(enabled_opts) == 1 and enabled_opts[0].get("cost") is None and "open" in (enabled_opts[0].get("label") or "").lower():
                op = {"index": int(enabled_opts[0]["index"])}
                if not _failed("choose_option", op):
                    return "choose_option", op, "Open shop inventory"
            if shop_purchases < 3 and enabled_opts:
                affordable = [
                    o
                    for o in enabled_opts
                    if (o.get("cost") is None or int(o.get("cost", 99999)) <= gold)
                    and not _failed("choose_option", {"index": int(o["index"])})
                ]
                if not shop_removed:
                    rem = next((o for o in affordable if "removal" in (o.get("kind") or "").lower() or "remove" in (o.get("label") or "").lower()), None)
                    if rem is not None:
                        return "choose_option", {"index": int(rem["index"])}, f"Shop removal ({rem.get('cost')}g)"
                relic_opt = next((o for o in affordable if "relic" in (o.get("kind") or "").lower()), None)
                if relic_opt is not None:
                    return "choose_option", {"index": int(relic_opt["index"])}, f"Shop relic {relic_opt.get('label')}"
                if deck_count < 20 and gold >= 90:
                    card_shop = [o for o in affordable if "card" in (o.get("kind") or "").lower() and "removal" not in (o.get("kind") or "").lower()]
                    if card_shop:
                        card_shop.sort(key=lambda o: _score_card_option(o, want_best=True), reverse=True)
                        pick = card_shop[0]
                        return "choose_option", {"index": int(pick["index"])}, f"Shop card {pick.get('label')}"
                if has_open_potion_slot and hp_ratio < 0.75:
                    pot_opt = next((o for o in affordable if "potion" in (o.get("kind") or "").lower()), None)
                    if pot_opt is not None:
                        return "choose_option", {"index": int(pot_opt["index"])}, f"Shop potion {pot_opt.get('label')}"
            if not _failed("proceed", {}):
                return "proceed", {}, "Leave shop"

        if screen == "treasure" or ov_type == "treasure":
            for opt in enabled_opts:
                if not _failed("choose_option", {"index": int(opt["index"])}):
                    return "choose_option", {"index": int(opt["index"])}, f"Treasure: {opt.get('label')}"
            if overlay.get("can_proceed") and not _failed("proceed", {}):
                return "proceed", {}, "Leave treasure"

        if screen == "event" or ov_type == "event":
            non_proc = [o for o in enabled_opts if not (o.get("metadata") or {}).get("is_proceed")]
            if non_proc:
                def _score_ev(o: dict[str, Any]) -> float:
                    txt = f"{o.get('label', '')} {o.get('description', '')}".lower()
                    s = 10.0
                    if any(k in txt for k in ("max hp", "heal", "relic", "gold", "upgrade", "remove", "transform")):
                        s += 25.0
                    if "card" in txt and "curse" not in txt:
                        s += 12.0
                    if "curse" in txt:
                        s -= 40.0
                    if ("lose" in txt and "hp" in txt) or "damage" in txt:
                        s -= 35.0 if hp_ratio < 0.55 else 8.0
                    return s

                for opt in sorted(non_proc, key=_score_ev, reverse=True):
                    if not _failed("choose_option", {"index": int(opt["index"])}):
                        return "choose_option", {"index": int(opt["index"])}, f"Event: {opt.get('label')}"
            if overlay.get("can_proceed") and not _failed("proceed", {}):
                return "proceed", {}, "Proceed event"
            for opt in enabled_opts:
                if not _failed("choose_option", {"index": int(opt["index"])}):
                    return "choose_option", {"index": int(opt["index"])}, f"Event option: {opt.get('label')}"

        if screen == "map":
            avail = (state.get("map") or {}).get("available_nodes") or []
            if avail:
                if hp_ratio < 0.50:
                    prio = {"rest": 1, "rest_site": 1, "treasure": 2, "event": 3, "unknown": 3, "shop": 4, "merchant": 4, "monster": 5, "elite": 6, "boss": 7}
                elif hp_ratio >= 0.70 and gold >= 180:
                    prio = {"treasure": 1, "shop": 2, "merchant": 2, "monster": 3, "event": 4, "unknown": 4, "rest": 5, "rest_site": 5, "elite": 6, "boss": 7}
                else:
                    prio = {"treasure": 1, "monster": 2, "event": 3, "unknown": 3, "rest": 4, "rest_site": 4, "shop": 5, "merchant": 5, "elite": 6, "boss": 7}
                ranked = sorted(avail, key=lambda n: (prio.get(str(n.get("type", "")).lower(), 9), int(n.get("index", 0))))
                for node in ranked:
                    params = {"index": int(node["index"])}
                    if not _failed("map_move", params):
                        return "map_move", params, f"Map -> {node.get('type')} ({node.get('col')},{node.get('row')})"
            elif not _failed("close_map", {}):
                return "close_map", {}, "Close empty map"

        if overlay.get("can_proceed") and not _failed("proceed", {}):
            return "proceed", {}, f"Fallback proceed ({screen})"
        if overlay.get("can_skip") and not _failed("skip", {}):
            return "skip", {}, f"Fallback skip ({screen})"
        for opt in enabled_opts:
            if not _failed("choose_option", {"index": int(opt["index"])}):
                return "choose_option", {"index": int(opt["index"])}, f"Fallback option: {opt.get('label')}"
        for act in legal:
            an = str(act.get("action") or "")
            ap = dict(act.get("params") or {})
            if an in ("abandon_run", "discard_potion", "open_map", "close_map"):
                continue
            if not _failed(an, ap):
                return an, ap, f"Fallback legal: {an}"
        return "wait_idle", {"timeout_ms": 5000}, f"Wait idle ({screen})"


class RandomLegalPolicy(BasePolicy):
    """Deterministic seeded random policy over safe `legal_actions`."""

    name = "random"

    def __init__(self, base_seed: int = 42) -> None:
        self.base_seed = base_seed
        self._rng = random.Random(base_seed)

    def on_run_start(self, *, character: str, seed: str, ascension: int) -> None:
        self._rng = random.Random(f"{self.base_seed}:{character}:{seed}:{ascension}")

    def select_action(
        self,
        state: dict[str, Any],
        compact_text: str,
        diff_obj: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        del compact_text, diff_obj
        failed_keys: set[str] = context.get("failed_keys") or set()
        legal = state.get("legal_actions") or []
        candidates: list[dict[str, Any]] = []
        for act in legal:
            an = str(act.get("action") or "")
            ap = dict(act.get("params") or {})
            if an in _UNSAFE_RANDOM_ACTIONS:
                continue
            if f"{an}:{json.dumps(ap, sort_keys=True)}" in failed_keys:
                continue
            candidates.append({"action": an, "params": ap, "label": act.get("label") or an})

        # Avoid aimless map toggling if other choices exist
        non_toggle = [c for c in candidates if c["action"] not in ("open_map", "close_map")]
        pool = non_toggle or candidates
        if pool:
            pick = self._rng.choice(pool)
            return {
                "action": pick["action"],
                "params": pick["params"],
                "reason": f"Random legal pick: {pick['label']}",
            }

        overlay = state.get("overlay") or {}
        if overlay.get("can_proceed"):
            return {"action": "proceed", "params": {}, "reason": "Random fallback proceed"}
        if overlay.get("can_skip"):
            return {"action": "skip", "params": {}, "reason": "Random fallback skip"}
        if state.get("in_combat"):
            return {"action": "end_turn", "params": {}, "reason": "Random fallback end_turn"}
        return {"action": "wait_idle", "params": {"timeout_ms": 5000}, "reason": "Random fallback wait_idle"}


class OpenAICompatiblePolicy(BasePolicy):
    """HTTP LLM policy targeting any OpenAI-compatible `/chat/completions` endpoint.

    Configured strictly via environment variables (no hardcoded credentials):
    - `STS2_BENCH_LLM_URL`     : Full chat completions URL or OpenAI base URL (required).
    - `STS2_BENCH_LLM_MODEL`   : Model name (required).
    - `STS2_BENCH_LLM_API_KEY` : Optional Bearer token (omit for unauthenticated local endpoints).
    - `STS2_BENCH_LLM_TIMEOUT_S`: Optional request timeout in seconds (default: 30).
    """

    name = "llm"

    _SYSTEM_PROMPT = (
        "You are an expert Slay the Spire 2 player agent. Given the current game state "
        "(and legal actions), reply with ONLY a single JSON object matching:\n"
        '{"action": "<legal_action_name>", "params": { ... }, "reason": "<brief reason>"}\n'
        "Never choose `abandon_run` or `discard_potion`. Pick valid indices from the state."
    )

    def __init__(self) -> None:
        raw_url = os.environ.get("STS2_BENCH_LLM_URL", "").strip()
        model = os.environ.get("STS2_BENCH_LLM_MODEL", "").strip()
        api_key = os.environ.get("STS2_BENCH_LLM_API_KEY", "").strip()
        timeout_raw = os.environ.get("STS2_BENCH_LLM_TIMEOUT_S", "30").strip()

        if not raw_url:
            raise RuntimeError(
                "OpenAICompatiblePolicy requires STS2_BENCH_LLM_URL "
                "(e.g. https://api.openai.com/v1/chat/completions or http://127.0.0.1:11434/v1/chat/completions)."
            )
        if not model:
            raise RuntimeError("OpenAICompatiblePolicy requires STS2_BENCH_LLM_MODEL.")

        if raw_url.rstrip("/").endswith("/v1"):
            self.endpoint = raw_url.rstrip("/") + "/chat/completions"
        else:
            self.endpoint = raw_url

        self.model = model
        self.api_key = api_key
        try:
            self.timeout_s = max(5.0, float(timeout_raw))
        except ValueError:
            self.timeout_s = 30.0

        self._client = httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_s, connect=10.0))
        self._fallback = RandomLegalPolicy(base_seed=1337)
        self.calls = 0
        self.parse_fallbacks = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    def _parse_json_action(self, content: str) -> dict[str, Any] | None:
        text = (content or "").strip()
        if not text:
            return None
        candidates = [text]
        m = _JSON_FENCE_RE.search(text)
        if m:
            candidates.insert(0, m.group(1).strip())
        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            candidates.append(text[first_brace : last_brace + 1])

        for cand in candidates:
            try:
                obj = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("action"), str) and obj["action"].strip():
                action = obj["action"].strip()
                if action in _UNSAFE_RANDOM_ACTIONS:
                    continue
                params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
                reason = str(obj.get("reason") or "LLM action")
                return {"action": action, "params": params, "reason": reason}
        return None

    async def select_action(
        self,
        state: dict[str, Any],
        compact_text: str,
        diff_obj: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        use_compact = bool(context.get("use_compact", True))
        use_diff = bool(context.get("use_diff", False))

        if use_diff and diff_obj is not None and not diff_obj.get("full_refresh", True):
            diff_payload = (
                diff_obj
                if "legal_actions" in diff_obj
                else _build_incremental_diff_payload(diff_obj, state)
            )
            obs = "Incremental state diff since last turn:\n" + json.dumps(diff_payload, ensure_ascii=False)
        elif use_compact:
            obs = compact_text
        else:
            obs = json.dumps(state, ensure_ascii=False)

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": self._SYSTEM_PROMPT},
                {"role": "user", "content": obs},
            ],
        }

        self.calls += 1
        try:
            resp = await self._client.post(self.endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()
            usage = body.get("usage") or {}
            self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
            self.completion_tokens += int(usage.get("completion_tokens") or 0)
            content = (((body.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
            parsed = self._parse_json_action(content)
            if parsed is not None:
                return parsed
        except Exception as exc:
            log_bench("LLM_WARN", f"LLM call failed ({type(exc).__name__}: {exc}); falling back to legal action.")

        self.parse_fallbacks += 1
        return self._fallback.select_action(state, compact_text, diff_obj, context)


def load_policy(spec: str) -> BasePolicy:
    """Resolve a built-in policy name or dynamic `module_or_file:ClassName` plugin."""
    cleaned = (spec or "heuristic").strip()
    lower = cleaned.lower()
    if lower == "heuristic":
        return HeuristicPolicy()
    if lower == "random":
        return RandomLegalPolicy()
    if lower == "llm":
        return OpenAICompatiblePolicy()

    if ":" not in cleaned:
        raise ValueError(
            f"Unknown policy '{spec}'. Use 'heuristic', 'random', 'llm', or '<module_or_file>:<ClassName>'."
        )

    target, class_name = cleaned.rsplit(":", 1)
    target = target.strip()
    class_name = class_name.strip()
    if not target or not class_name:
        raise ValueError(f"Invalid dynamic policy spec '{spec}'. Expected '<module_or_file>:<ClassName>'.")

    target_path = Path(target)
    if target.endswith(".py") or target_path.is_file():
        if not target_path.is_file():
            raise FileNotFoundError(f"Policy file not found: {target_path}")
        resolved_target = target_path.resolve()
        module_name = f"_sts2_bench_plugin_{abs(hash(str(resolved_target)))}"
        mod_spec = importlib.util.spec_from_file_location(module_name, resolved_target)
        if mod_spec is None or mod_spec.loader is None:
            raise RuntimeError(f"Unable to load Python module from {resolved_target}")
        module = importlib.util.module_from_spec(mod_spec)
        sys.modules[module_name] = module
        try:
            mod_spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
    else:
        module = importlib.import_module(target)

    cls = getattr(module, class_name, None)
    if cls is None:
        raise AttributeError(f"Policy class '{class_name}' not found in '{target}'.")
    instance = cls() if callable(cls) else cls
    if not hasattr(instance, "select_action"):
        raise TypeError(f"Policy '{spec}' must implement select_action(state, compact_text, diff_obj, context).")
    if not getattr(instance, "name", None):
        instance.name = class_name
    return instance  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Telemetry & Run Execution
# ---------------------------------------------------------------------------


@dataclass
class SeedBenchmarkResult:
    character: str
    seed: str
    ascension: int
    policy: str
    outcome: str = "in_progress"
    floors_reached: int = 0
    combats_won: int = 0
    actions_taken: int = 0
    cards_played: int = 0
    potions_used: int = 0
    turns_taken: int = 0
    events_count: int = 0
    damage_dealt: int = 0
    damage_taken: int = 0
    damage_blocked: int = 0
    block_gained: int = 0
    energy_spent: int = 0
    kills: int = 0
    runtime_errors: int = 0
    bridge_errors: int = 0
    elapsed_s: float = 0.0
    steps_measured: int = 0
    json_chars_total: int = 0
    compact_chars_total: int = 0
    compact_diff_chars_total: int = 0
    diff_incremental_steps: int = 0
    diff_full_refresh_steps: int = 0
    compact_savings_pct: float = 0.0
    compact_diff_savings_pct: float = 0.0
    notes: list[str] = field(default_factory=list)


def _state_signature(state: dict[str, Any]) -> tuple[Any, ...]:
    run_obj = state.get("run") or {}
    combat = state.get("combat") or {}
    player = combat.get("player") or {}
    overlay = state.get("overlay") or {}
    map_obj = state.get("map") or {}
    return (
        state.get("screen"),
        overlay.get("type"),
        run_obj.get("floor"),
        run_obj.get("hp"),
        run_obj.get("gold"),
        combat.get("round"),
        player.get("energy"),
        player.get("block"),
        len(combat.get("hand") or []),
        tuple((e.get("hp"), e.get("block")) for e in (combat.get("enemies") or [])),
        len(overlay.get("options") or []),
        overlay.get("can_proceed"),
        overlay.get("can_skip"),
        tuple(overlay.get("selected_indices") or []),
        len(map_obj.get("available_nodes") or []),
    )


def _accumulate_combat_events(
    entries: list[dict[str, Any]],
    rec: SeedBenchmarkResult,
    player_char_id: str,
) -> None:
    char_l = (player_char_id or "").lower()
    for ev in entries:
        rec.events_count += 1
        kind = str(ev.get("kind") or "").lower()
        actor_l = str(ev.get("actor_id") or "").lower()
        is_player = actor_l.startswith("character.") or (bool(char_l) and actor_l == char_l)
        details = ev.get("details") or {}
        if kind == "damage_received":
            total_dmg = int(details.get("damage") or 0)
            blocked = int(details.get("blocked") or 0)
            unblocked = int(details.get("unblocked") or 0)
            if is_player:
                rec.damage_taken += unblocked
                rec.damage_blocked += blocked
            else:
                rec.damage_dealt += total_dmg if total_dmg > 0 else (unblocked + blocked)
                if details.get("was_killed"):
                    rec.kills += 1
        elif kind == "block_gained" and is_player:
            rec.block_gained += int(details.get("amount") or 0)
        elif kind == "energy_spent":
            rec.energy_spent += int(details.get("amount") or 0)


async def run_single_seed(
    bridge: Sts2BridgeClient,
    policy: BasePolicy,
    *,
    character: str,
    seed: str,
    ascension: int,
    max_floors: int,
    max_steps: int,
    use_compact: bool,
    use_diff: bool,
    verbose: bool,
) -> SeedBenchmarkResult:
    rec = SeedBenchmarkResult(
        character=character,
        seed=seed,
        ascension=ascension,
        policy=getattr(policy, "name", policy.__class__.__name__),
    )
    t0 = time.monotonic()

    if hasattr(policy, "on_run_start"):
        policy.on_run_start(character=character, seed=seed, ascension=ascension)

    base_logs = await bridge.logs(since_seq=0, limit=1)
    baseline_log_seq = int(((base_logs.get("data") or {}).get("latest_seq")) or 0)
    base_events = await bridge.events(since_seq=0, limit=1)
    event_seq = int(((base_events.get("data") or {}).get("latest_seq")) or 0) if base_events.get("ok") else 0
    events_available = bool(base_events.get("ok"))

    start_res = await bridge.act(
        action="start_run",
        params={
            "character_id": character,
            "seed": seed,
            "ascension": ascension,
            "should_save": False,
            "force": True,
        },
        wait_for_idle=True,
        timeout_ms=25000,
        return_state="standard",
    )
    if not start_res.get("ok"):
        rec.outcome = "error"
        rec.notes.append(f"start_run failed: {start_res.get('error')}")
        rec.elapsed_s = round(time.monotonic() - t0, 2)
        return rec

    state_ver = int(start_res.get("state_version", 0))
    state = (start_res.get("data") or {}).get("state")
    if not state:
        st_env = await bridge.state(detail="standard")
        state_ver = int(st_env.get("state_version", state_ver))
        state = st_env.get("data")

    actual_char = str(((state or {}).get("run") or {}).get("character_id") or character)
    rec.character = actual_char

    prev_state: dict[str, Any] | None = None
    prev_state_ver = 0
    last_sig: tuple[Any, ...] | None = None
    unchanged_count = 0
    failed_keys: set[str] = set()
    was_in_combat = False
    last_round = 0
    last_floor = -1
    shop_purchases = 0
    shop_removed = False
    skipped_card_reward = False

    async def _drain_events() -> None:
        nonlocal event_seq
        if not events_available:
            return
        for _ in range(5):
            ev_res = await bridge.events(since_seq=event_seq, limit=500)
            if not ev_res.get("ok"):
                return
            ev_data = ev_res.get("data") or {}
            entries = ev_data.get("entries") or []
            latest = int(ev_data.get("latest_seq") or event_seq)
            if entries:
                _accumulate_combat_events(entries, rec, actual_char)
            event_seq = max(event_seq, latest)
            if not ev_data.get("has_more"):
                break

    try:
        for step in range(1, max_steps + 1):
            if not state:
                st_env = await bridge.state(detail="standard")
                if not st_env.get("ok"):
                    rec.outcome = "error"
                    rec.notes.append(f"GET /state failed at step {step}: {st_env.get('error')}")
                    break
                state_ver = int(st_env.get("state_version", state_ver))
                state = st_env.get("data")

            screen = state.get("screen") or "unknown"
            in_run = bool(state.get("in_run"))
            in_combat = bool(state.get("in_combat"))
            run_obj = state.get("run") or {}
            overlay = state.get("overlay") or {}
            ov_type = overlay.get("type")

            if in_run and run_obj:
                cur_floor = int(run_obj.get("floor", 0))
                rec.floors_reached = max(rec.floors_reached, cur_floor)
                if cur_floor != last_floor:
                    last_floor = cur_floor
                    shop_purchases = 0
                    shop_removed = False
                    skipped_card_reward = False
                    await _drain_events()

            if was_in_combat and not in_combat and screen in ("rewards", "card_reward", "map", "victory"):
                rec.combats_won += 1
                was_in_combat = False
                last_round = 0
                await _drain_events()
            elif in_combat:
                was_in_combat = True
                cur_round = int((state.get("combat") or {}).get("round", 1))
                if cur_round > last_round:
                    rec.turns_taken += 1
                    last_round = cur_round

            if screen in ("victory", "game_over"):
                await _drain_events()
                rec.outcome = "victory" if screen == "victory" else "defeat"
                for _ in range(3):
                    pr = await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="summary")
                    st_after = (pr.get("data") or {}).get("state") or {}
                    if st_after.get("screen") == "main_menu" or not st_after.get("in_run"):
                        break
                break

            if not in_run and screen == "main_menu":
                await _drain_events()
                rec.outcome = "returned_to_menu"
                break

            if screen == "map" and in_run and int(run_obj.get("floor", 0)) >= max_floors:
                await _drain_events()
                rec.outcome = "target_floors_reached"
                break

            sig = _state_signature(state)
            if sig == last_sig:
                unchanged_count += 1
            else:
                last_sig = sig
                unchanged_count = 0
                failed_keys.clear()

            if unchanged_count >= 10:
                rec.outcome = "deadlock"
                rec.notes.append(f"Deadlock at step {step} (screen={screen}, ov={ov_type}, floor={run_obj.get('floor')})")
                break

            # Always measure JSON vs compact vs compact+diff payload size (including legal_actions on incremental diffs)
            json_payload = json.dumps(state, ensure_ascii=False)
            compact_md = format_compact_state(state, state_version=state_ver)
            raw_diff_obj = compute_state_diff(
                prev_state,
                state,
                from_version=prev_state_ver,
                to_version=state_ver,
            )
            is_full_refresh = bool(raw_diff_obj.get("full_refresh", True))
            diff_obj = (
                raw_diff_obj
                if is_full_refresh
                else _build_incremental_diff_payload(raw_diff_obj, state)
            )
            diff_json = json.dumps(diff_obj, ensure_ascii=False)

            rec.steps_measured += 1
            rec.json_chars_total += len(json_payload)
            rec.compact_chars_total += len(compact_md)
            if is_full_refresh:
                rec.compact_diff_chars_total += len(compact_md)
                rec.diff_full_refresh_steps += 1
            else:
                rec.compact_diff_chars_total += len(diff_json)
                rec.diff_incremental_steps += 1

            prev_state = state
            prev_state_ver = state_ver

            if not state.get("is_idle", True):
                action_name, action_params, reason = "wait_idle", {"timeout_ms": 8000}, "Waiting for idle"
            else:
                ctx = {
                    "step": step,
                    "failed_keys": failed_keys,
                    "unchanged_count": unchanged_count,
                    "shop_purchases_this_floor": shop_purchases,
                    "shop_removed_this_floor": shop_removed,
                    "skipped_card_reward_this_floor": skipped_card_reward,
                    "use_compact": use_compact,
                    "use_diff": use_diff,
                }
                decision = policy.select_action(state, compact_md, diff_obj if use_diff else None, ctx)
                if inspect.isawaitable(decision):
                    decision = await decision
                if not isinstance(decision, dict) or not decision.get("action"):
                    action_name, action_params, reason = "wait_idle", {"timeout_ms": 5000}, "Policy returned None"
                else:
                    action_name = str(decision["action"])
                    action_params = dict(decision.get("params") or {})
                    reason = str(decision.get("reason") or "")

            if verbose:
                log_bench(
                    f"{seed} S{step}",
                    f"F{run_obj.get('floor', '?')} [{screen}{('/' + str(ov_type)) if ov_type else ''}] -> {action_name}({action_params}) | {reason}",
                )

            act_key = f"{action_name}:{json.dumps(action_params, sort_keys=True)}"
            res = await bridge.act(
                action=action_name,
                params=action_params,
                wait_for_idle=True,
                timeout_ms=15000,
                return_state="standard",
            )
            if res.get("state_version") is not None:
                state_ver = int(res.get("state_version", state_ver))
            rec.actions_taken += 1

            act_ok = bool(res.get("ok")) and (
                not (res.get("data") or {}).get("results")
                or bool((res["data"]["results"][0]).get("ok", True))
            )
            if not act_ok:
                failed_keys.add(act_key)
                st_env = await bridge.state(detail="standard")
                state = st_env.get("data") if st_env.get("ok") else None
                continue

            if action_name == "play_card":
                rec.cards_played += 1
            elif action_name == "use_potion":
                rec.potions_used += 1
            elif screen == "shop" and action_name == "choose_option":
                if "open" not in reason.lower():
                    shop_purchases += 1
                if "removal" in reason.lower():
                    shop_removed = True
            elif (screen == "card_reward" or ov_type == "card_reward") and action_name == "skip":
                skipped_card_reward = True

            next_state = (res.get("data") or {}).get("state")
            if next_state is not None:
                if _state_signature(next_state) == sig:
                    if action_name == "wait_idle":
                        await asyncio.sleep(0.2)
                        poll = await bridge.state(detail="standard")
                        if poll.get("ok") and poll.get("data") is not None:
                            next_state = poll["data"]
                    else:
                        failed_keys.add(act_key)
                state = next_state
            else:
                st_env = await bridge.state(detail="standard")
                state = st_env.get("data") if st_env.get("ok") else None
        else:
            await _drain_events()
            rec.outcome = "max_steps_reached"
    finally:
        # Always abandon unsaved run cleanly before next seed
        try:
            st = await bridge.state(detail="summary")
            if st.get("ok") and (st.get("data") or {}).get("in_run"):
                await bridge.act(action="abandon_run", wait_for_idle=True, timeout_ms=12000, return_state="none")
        except Exception:
            pass

    await _drain_events()
    logs_res = await bridge.logs(since_seq=baseline_log_seq, limit=300, level="error,exception")
    if not logs_res.get("ok"):
        err_msg = f"GET /logs audit failed: {logs_res.get('error') or 'unknown error'}"
        rec.notes.append(err_msg)
        new_errors = [
            {
                "category": "Sts2McpBridge.LogAudit",
                "level": "error",
                "message": err_msg,
            }
        ]
    else:
        raw_entries = (logs_res.get("data") or {}).get("entries")
        if isinstance(raw_entries, list):
            new_errors = raw_entries
        else:
            err_msg = "GET /logs returned malformed response (missing entries list)."
            rec.notes.append(err_msg)
            new_errors = [
                {
                    "category": "Sts2McpBridge.LogAudit",
                    "level": "error",
                    "message": err_msg,
                }
            ]
    bridge_errs = [
        e
        for e in new_errors
        if any(
            tok in f"{e.get('category', '')} {e.get('message', '')} {e.get('stack_trace', '')}".lower()
            for tok in _BRIDGE_ERROR_TOKENS
        )
    ]
    rec.runtime_errors = len(new_errors)
    rec.bridge_errors = len(bridge_errs)
    rec.elapsed_s = round(time.monotonic() - t0, 2)

    if rec.json_chars_total > 0:
        rec.compact_savings_pct = round((1.0 - rec.compact_chars_total / rec.json_chars_total) * 100.0, 2)
        rec.compact_diff_savings_pct = round((1.0 - rec.compact_diff_chars_total / rec.json_chars_total) * 100.0, 2)

    return rec


def build_aggregate_report(
    results: list[SeedBenchmarkResult],
    *,
    policy_name: str,
    args: argparse.Namespace,
    game_version: str | None,
) -> dict[str, Any]:
    total_runs = len(results)
    floors_list = [r.floors_reached for r in results]
    json_chars = sum(r.json_chars_total for r in results)
    compact_chars = sum(r.compact_chars_total for r in results)
    diff_chars = sum(r.compact_diff_chars_total for r in results)
    compact_pct = round((1.0 - compact_chars / json_chars) * 100.0, 2) if json_chars > 0 else 0.0
    diff_pct = round((1.0 - diff_chars / json_chars) * 100.0, 2) if json_chars > 0 else 0.0

    outcomes: dict[str, int] = {}
    for r in results:
        outcomes[r.outcome] = outcomes.get(r.outcome, 0) + 1

    agg = {
        "total_runs": total_runs,
        "outcomes": outcomes,
        "goal_or_victory_count": sum(1 for r in results if r.outcome in ("target_floors_reached", "victory")),
        "mean_floors_reached": round(statistics.mean(floors_list), 2) if floors_list else 0.0,
        "median_floors_reached": round(statistics.median(floors_list), 2) if floors_list else 0.0,
        "max_floors_reached": max(floors_list, default=0),
        "total_combats_won": sum(r.combats_won for r in results),
        "total_actions": sum(r.actions_taken for r in results),
        "total_cards_played": sum(r.cards_played for r in results),
        "total_potions_used": sum(r.potions_used for r in results),
        "combat_telemetry": {
            "events_count": sum(r.events_count for r in results),
            "damage_dealt": sum(r.damage_dealt for r in results),
            "damage_taken": sum(r.damage_taken for r in results),
            "damage_blocked": sum(r.damage_blocked for r in results),
            "block_gained": sum(r.block_gained for r in results),
            "energy_spent": sum(r.energy_spent for r in results),
            "kills": sum(r.kills for r in results),
        },
        "token_efficiency": {
            "steps_measured": sum(r.steps_measured for r in results),
            "json_chars": json_chars,
            "json_tokens_est": _approx_tokens(json_chars),
            "compact_chars": compact_chars,
            "compact_tokens_est": _approx_tokens(compact_chars),
            "compact_savings_pct": compact_pct,
            "compact_diff_chars": diff_chars,
            "compact_diff_tokens_est": _approx_tokens(diff_chars),
            "compact_diff_savings_pct": diff_pct,
            "diff_incremental_steps": sum(r.diff_incremental_steps for r in results),
            "diff_full_refresh_steps": sum(r.diff_full_refresh_steps for r in results),
        },
        "total_runtime_errors": sum(r.runtime_errors for r in results),
        "total_bridge_errors": sum(r.bridge_errors for r in results),
        "total_elapsed_s": round(sum(r.elapsed_s for r in results), 2),
    }

    passed = (
        total_runs > 0
        and agg["total_bridge_errors"] == 0
        and all(r.outcome not in ("error", "deadlock") for r in results)
    )

    return {
        "passed": passed,
        "meta": {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "game_version": game_version,
            "policy": policy_name,
            "policy_spec": args.policy,
            "ascension": args.ascension,
            "max_floors": args.max_floors,
            "max_steps": args.max_steps,
            "timescale": args.timescale,
            "use_compact": args.use_compact,
            "use_diff": args.use_diff,
        },
        "aggregate": agg,
        "runs": [asdict(r) for r in results],
    }


def render_benchmark_markdown(report: dict[str, Any]) -> str:
    meta = report["meta"]
    agg = report["aggregate"]
    te = agg["token_efficiency"]
    ct = agg["combat_telemetry"]

    lines = [
        f"# STS2 Multi-Seed Benchmark Report — `{meta['policy']}`",
        "",
        f"- **Generated (UTC):** `{meta['generated_utc']}`",
        f"- **Game Version:** `{meta.get('game_version')}`",
        f"- **Policy:** `{meta['policy']}` (`{meta['policy_spec']}`)",
        f"- **Settings:** Ascension `{meta['ascension']}` | Max Floors `{meta['max_floors']}` | Max Steps `{meta['max_steps']}` | Timescale `{meta['timescale']}x`",
        f"- **Overall Status:** `{'PASS' if report['passed'] else 'FAIL'}`",
        "",
        "## Aggregate Summary",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Total Runs | {agg['total_runs']} |",
        f"| Goal / Victory Runs | {agg['goal_or_victory_count']} |",
        f"| Mean / Median / Max Floors | {agg['mean_floors_reached']} / {agg['median_floors_reached']} / {agg['max_floors_reached']} |",
        f"| Total Combats Won | {agg['total_combats_won']} |",
        f"| Total Actions / Cards Played | {agg['total_actions']} / {agg['total_cards_played']} |",
        f"| Damage Dealt / Taken / Blocked | {ct['damage_dealt']} / {ct['damage_taken']} / {ct['damage_blocked']} |",
        f"| Energy Spent / Kills | {ct['energy_spent']} / {ct['kills']} |",
        f"| Runtime Errors (Bridge) | {agg['total_runtime_errors']} ({agg['total_bridge_errors']}) |",
        f"| Total Elapsed | {agg['total_elapsed_s']:.2f}s |",
        "",
        "## Observation Payload & Token Savings (JSON vs `compact` vs `compact+diff`)",
        "",
        "| Representation | Total Chars | Est. Tokens (~chars/4) | Savings vs Raw JSON |",
        "| --- | ---: | ---: | ---: |",
        f"| Raw `GET /state` JSON | {te['json_chars']:,} | {te['json_tokens_est']:,} | 0.00% |",
        f"| `format=\"compact\"` Markdown | {te['compact_chars']:,} | {te['compact_tokens_est']:,} | **{te['compact_savings_pct']:.2f}%** |",
        f"| `compact + diff` (incremental={te['diff_incremental_steps']}, full={te['diff_full_refresh_steps']}) | {te['compact_diff_chars']:,} | {te['compact_diff_tokens_est']:,} | **{te['compact_diff_savings_pct']:.2f}%** |",
        "",
        "## Per-Seed Results",
        "",
        "| Character | Seed | Outcome | Floors | Combats | Actions | Cards | Dmg Dealt/Taken/Blk | Compact Save | Diff Save | Errors | Time |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: |",
    ]
    for r in report["runs"]:
        dmg_str = f"{r['damage_dealt']}/{r['damage_taken']}/{r['damage_blocked']}"
        err_str = f"{r['runtime_errors']}({r['bridge_errors']})"
        lines.append(
            f"| `{r['character']}` | `{r['seed']}` | `{r['outcome']}` | {r['floors_reached']} | "
            f"{r['combats_won']} | {r['actions_taken']} | {r['cards_played']} | {dmg_str} | "
            f"{r['compact_savings_pct']:.1f}% | {r['compact_diff_savings_pct']:.1f}% | {err_str} | {r['elapsed_s']:.1f}s |"
        )
    return "\n".join(lines) + "\n"


async def run_benchmark(args: argparse.Namespace) -> int:
    cfg = load_config(bridge_url=args.bridge_url)
    proc_mgr = ProcessManager(cfg)
    bridge = Sts2BridgeClient(cfg.bridge_url, timeout_s=max(cfg.http_timeout_s, 25.0))
    policy = load_policy(args.policy)

    characters = [c.strip() for c in args.characters.split(",") if c.strip()]
    if args.seeds:
        seeds = [s.strip() for s in args.seeds.split(",") if s.strip()]
    else:
        seeds = [f"BENCH{i:02d}" for i in range(1, max(1, args.seed_count) + 1)]

    launched_by_script = False
    launched_pid: int | None = None
    timescale_changed = False

    try:
        health = await bridge.health(timeout_s=2.5)
        if not (health.get("ok") and (health.get("data") or {}).get("ready")):
            if not args.launch:
                log_bench(
                    "ERROR",
                    f"Bridge not reachable at {cfg.bridge_url}. Pass --launch to start SlayTheSpire2.exe automatically.",
                )
                return 2

            settings_path = cfg.resolve_settings_path()
            if settings_path.is_file():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                shutil.copy2(settings_path, settings_path.with_name(f"{settings_path.name}.bench_bak.{stamp}"))
                proc_mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", source="mods_directory", enabled=True, backup=False)

            log_bench("LAUNCH", f"Launching SlayTheSpire2.exe (renderer={args.renderer})...")
            launch_res = proc_mgr.launch(renderer=args.renderer, windowed=True, skip_intro=True, width=1280, height=720)
            if not launch_res.get("ok"):
                log_bench("ERROR", f"Launch failed: {launch_res}")
                return 2
            launched_by_script = not bool(launch_res.get("already_running"))
            launched_pid = int(launch_res["pid"]) if launch_res.get("pid") else None
            health = await bridge.wait_for_health(
                timeout_s=args.launch_timeout,
                require_ready=True,
                is_process_alive=(lambda: is_pid_running(launched_pid)) if launched_pid else None,
            )
            if not health.get("ok"):
                log_bench("ERROR", f"Bridge did not become ready: {health.get('error')}")
                return 2

        hdata = health["data"] or {}
        game_version = hdata.get("game_version")
        log_bench(
            "INIT",
            f"Connected PID={hdata.get('pid')} | version={game_version} | policy={policy.name} | "
            f"matrix={len(characters)} char(s) x {len(seeds)} seed(s)",
        )

        if args.timescale and abs(args.timescale - 1.0) > 1e-3:
            ts_res = await bridge.debug_helper("set_timescale", params={"scale": float(args.timescale)})
            if ts_res.get("ok"):
                timescale_changed = True

        results: list[SeedBenchmarkResult] = []
        for ch in characters:
            for sd in seeds:
                log_bench("RUN", f"Starting {ch} | seed={sd} | max_floors={args.max_floors} | policy={policy.name}")
                res = await run_single_seed(
                    bridge,
                    policy,
                    character=ch,
                    seed=sd,
                    ascension=args.ascension,
                    max_floors=args.max_floors,
                    max_steps=args.max_steps,
                    use_compact=args.use_compact,
                    use_diff=args.use_diff,
                    verbose=args.verbose,
                )
                results.append(res)
                log_bench(
                    "RESULT",
                    f"{res.character} {res.seed} -> {res.outcome} | floor={res.floors_reached} | "
                    f"combats={res.combats_won} | cards={res.cards_played} | "
                    f"compact_save={res.compact_savings_pct:.1f}% diff_save={res.compact_diff_savings_pct:.1f}% | "
                    f"errs={res.runtime_errors}({res.bridge_errors}) | {res.elapsed_s:.1f}s",
                )

        report = build_aggregate_report(results, policy_name=policy.name, args=args, game_version=game_version)
        md_text = render_benchmark_markdown(report)

        out_dir = Path(args.output_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_pol = re.sub(r"[^A-Za-z0-9_-]+", "_", policy.name).lower()
        json_path = out_dir / f"benchmark_{safe_pol}_{stamp}.json"
        md_path = out_dir / f"benchmark_{safe_pol}_{stamp}.md"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(md_text, encoding="utf-8")

        print("\n" + md_text, flush=True)
        log_bench("REPORT", f"Wrote JSON -> {json_path}")
        log_bench("REPORT", f"Wrote Markdown -> {md_path}")
        return 0 if report["passed"] else 1

    except Exception as exc:
        log_bench("FAIL", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1

    finally:
        try:
            await policy.aclose()
        except Exception:
            pass
        try:
            if timescale_changed and not args.stop_on_exit:
                await bridge.debug_helper("set_timescale", params={"scale": 1.0})
        except Exception:
            pass
        await bridge.aclose()
        if args.stop_on_exit:
            try:
                await proc_mgr.stop(pid=launched_pid if launched_by_script else None, timeout_s=10.0)
            except Exception:
                pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pluggable-policy multi-seed Spire-climbing Benchmark Harness for Slay the Spire 2."
    )
    parser.add_argument(
        "--policy",
        default="heuristic",
        help="Policy to evaluate: heuristic | random | llm | <module_or_file>:<ClassName> (default: heuristic).",
    )
    parser.add_argument(
        "--characters",
        default="IRONCLAD",
        help="Comma-separated character IDs (default: IRONCLAD).",
    )
    parser.add_argument(
        "--seeds",
        default=None,
        help="Comma-separated run seeds (e.g. BENCH01,BENCH02). Overrides --seed-count.",
    )
    parser.add_argument(
        "--seed-count",
        type=int,
        default=3,
        help="Number of deterministic seeds (BENCH01..BENCHNN) when --seeds is omitted (default: 3).",
    )
    parser.add_argument("--ascension", type=int, default=0, help="Ascension level (default: 0).")
    parser.add_argument("--max-floors", type=int, default=17, help="Target max floor per seed (default: 17).")
    parser.add_argument("--max-steps", type=int, default=400, help="Safety step cap per seed (default: 400).")
    parser.add_argument("--timescale", type=float, default=4.0, help="Engine timescale during benchmark (default: 4.0).")
    parser.add_argument(
        "--use-compact",
        action="store_true",
        help="Pass compact Markdown state to policy (token savings are always measured across all modes).",
    )
    parser.add_argument(
        "--use-diff",
        action="store_true",
        help="Pass incremental `compute_state_diff` object to policy alongside compact state.",
    )
    parser.add_argument("--bridge-url", default=None, help="Optional STS2 bridge URL override.")
    parser.add_argument("--launch", action="store_true", help="Auto-launch SlayTheSpire2.exe if bridge is unreachable.")
    parser.add_argument("--stop-on-exit", action="store_true", help="Stop SlayTheSpire2.exe when benchmark finishes.")
    parser.add_argument(
        "--renderer",
        choices=["vulkan", "d3d12", "opengl3"],
        default="vulkan",
        help="Godot renderer when --launch is set (default: vulkan).",
    )
    parser.add_argument("--launch-timeout", type=float, default=90.0, help="Launch readiness timeout in seconds.")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Directory for JSON and Markdown benchmark reports (default: reports/benchmark).",
    )
    parser.add_argument("--verbose", action="store_true", help="Print per-step actions during runs.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return asyncio.run(run_benchmark(args))


if __name__ == "__main__":
    sys.exit(main())
