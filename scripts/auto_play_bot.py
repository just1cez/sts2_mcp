r"""Standalone zero-LLM deterministic heuristic player bot for Slay the Spire 2.

Drives the live in-game STS2 C# bridge directly via `sts2_mcp.bridge_client.BridgeClient`
and `sts2_mcp.process_manager.ProcessManager`. Plays real floors end-to-end across all
screens (main_menu, Neow/events, map, combat with smart block/attack/power/potion/
hand_select logic, rewards, card_reward, rest_site heal/smith, shop buy/remove/leave,
treasure open/claim/leave, game_over/victory) with deadlock detection and per-floor
telemetry summaries.

Always uses `should_save: false` for complete save-slot isolation.

Usage (PowerShell, from repository root):
    .\server\.venv\Scripts\python.exe .\scripts\auto_play_bot.py `
        --character IRONCLAD --seed AUTOBOT001 --max-floors 5 --timescale 4.0 --launch --stop-on-exit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SRC = REPO_ROOT / "server" / "src"
if str(SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(SERVER_SRC))

from sts2_mcp.bridge_client import BridgeClient
from sts2_mcp.config import ServerConfig
from sts2_mcp.process_manager import ProcessManager, is_pid_running
from sts2_mcp.state_formatter import render_compact_state

_NUMBER_RE = re.compile(r"\b(\d+)\b")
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
)


def log_bot(tag: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


@dataclass
class FloorTelemetry:
    floor: int
    act_index: int = 0
    room_type: str = "unknown"
    hp_start: int = 0
    max_hp_start: int = 0
    hp_end: int = 0
    max_hp_end: int = 0
    gold_start: int = 0
    gold_end: int = 0
    cards_played: int = 0
    potions_used: int = 0
    turns_taken: int = 0
    actions_taken: int = 0
    events_count: int = 0
    damage_dealt: int = 0
    damage_taken: int = 0
    damage_blocked: int = 0
    block_gained: int = 0
    energy_spent: int = 0
    cards_drawn: int = 0
    powers_applied: int = 0
    kills: int = 0
    started_at: float = field(default_factory=time.monotonic)
    duration_s: float = 0.0
    notes: list[str] = field(default_factory=list)


def accumulate_events(
    entries: list[dict[str, Any]],
    rec: FloorTelemetry,
    player_char_id: str,
) -> None:
    """Aggregate structured GET /events combat telemetry into a FloorTelemetry record."""
    char_l = (player_char_id or "").lower()
    for ev in entries:
        rec.events_count += 1
        kind = str(ev.get("kind") or "").lower()
        actor_id = str(ev.get("actor_id") or "")
        actor_l = actor_id.lower()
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
        elif kind == "card_drawn":
            rec.cards_drawn += 1
        elif kind == "power_received":
            rec.powers_applied += 1


def _extract_first_int(text: str, default: int = 0) -> int:
    m = _NUMBER_RE.search(text or "")
    return int(m.group(1)) if m else default


def compute_incoming_damage(combat: dict[str, Any]) -> int:
    """Return total expected incoming attack damage this turn (prefers v1.1 field)."""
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
    if card.get("type") == "skill" and any(
        kw in txt for kw in ("block", "frost", "weak", "intangible", "buffer", "blur", "armor")
    ):
        return True
    if any(kw in txt for kw in ("gain ", "block")) and "block" in txt:
        return True
    return False


def _is_harmful_or_junk_card(card: dict[str, Any]) -> bool:
    ctype = (card.get("type") or "").lower()
    if ctype in ("curse", "status"):
        txt = _card_text(card)
        # Some statuses (like Slimed) are playable just to exhaust/remove; avoid unless spare energy
        return "draw" not in txt and "energy" not in txt
    return False


def _score_target_enemy(enemy: dict[str, Any], est_dmg: int) -> float:
    """Higher score = better single-target focus."""
    hp = int(enemy.get("hp", 1))
    block = int(enemy.get("block", 0))
    eff_hp = hp + block
    intent = enemy.get("intent") or {}
    inc_dmg = int(intent.get("damage") or 0) * max(1, int(intent.get("hits") or 1))

    score = 0.0
    # Huge bonus for finishing off an enemy this card!
    if est_dmg > 0 and eff_hp <= est_dmg:
        score += 120.0 + inc_dmg * 3.0
    # Focus attacking enemies and low-HP enemies to reduce incoming damage early
    score += inc_dmg * 2.5
    score += max(0.0, 60.0 - eff_hp * 0.4)
    if (intent.get("type") or "").lower() in ("summon", "buff", "debuff_strong"):
        score += 12.0
    return score


def choose_combat_action(
    state: dict[str, Any],
    failed_keys: set[str],
) -> tuple[str, dict[str, Any], str]:
    """Deterministic heuristic combat decision: potion / play_card / end_turn."""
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
    incoming = compute_incoming_damage(combat)
    unblocked = max(0, incoming - block)
    hp_ratio = hp / max_hp

    alive_enemies = [e for e in enemies if e.get("is_alive", True)]
    targetable_enemies = [e for e in alive_enemies if e.get("is_targetable", True)]
    enemies_by_idx = {int(e["index"]): e for e in enemies if "index" in e}
    hand_by_idx = {int(c["index"]): c for c in hand if "index" in c}

    # 1) Emergency / high-value potion usage
    if (unblocked >= hp or (hp_ratio < 0.45 and unblocked > 6)) and legal:
        potions_by_slot = {int(p["slot"]): p for p in (run_obj.get("potions") or []) if "slot" in p}
        potion_actions = [a for a in legal if a.get("action") == "use_potion"]
        best_pot: tuple[float, dict[str, Any], str] | None = None
        for act in potion_actions:
            params = act.get("params") or {}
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
                best_pot = (pscore, params, f"Use potion {pot.get('name')} (unblocked={unblocked}, hp={hp}/{max_hp})")
        if best_pot is not None:
            return "use_potion", best_pot[1], best_pot[2]

    # 2) Score all legal play_card actions
    play_actions = [a for a in legal if a.get("action") == "play_card"]
    best_play: tuple[float, dict[str, Any], str] | None = None

    for act in play_actions:
        params = dict(act.get("params") or {})
        key = f"play_card:{json.dumps(params, sort_keys=True)}"
        if key in failed_keys:
            continue

        cidx = params.get("card_index")
        card = hand_by_idx.get(int(cidx)) if cidx is not None else None
        if card is None:
            continue

        ctype = (card.get("type") or "").lower()
        cost = card.get("cost")
        cost_val = int(cost) if isinstance(cost, int) and cost >= 0 else 1
        cost_x = bool(card.get("cost_x"))
        if cost_x and energy <= 0:
            continue
        if _is_harmful_or_junk_card(card):
            continue

        txt = _card_text(card)
        num = _extract_first_int(card.get("description", ""), default=6)
        score = 0.0

        # Free 0-cost cards are almost always great to play first
        if cost_val == 0 and not cost_x:
            score += 45.0

        # Utility bonuses (energy gain, card draw, orb channeling, buffs)
        if "energy" in txt or "gain [" in txt:
            score += 38.0
        if "draw" in txt:
            score += 22.0
        if "channel" in txt or "frost" in txt or "lightning" in txt or "orb" in txt:
            score += 20.0
        if "vulnerable" in txt or "weak" in txt or "poison" in txt or "strength" in txt:
            score += 18.0
        if card.get("upgraded"):
            score += 6.0

        if ctype == "power":
            # Play powers early unless facing immediate lethal
            if unblocked >= hp:
                score -= 40.0
            else:
                score += 65.0 if round_num <= 3 else 35.0

        elif _is_defensive_card(card):
            if unblocked > 0:
                block_est = max(4, num)
                useful_block = min(block_est, unblocked)
                urgency = 2.6 if unblocked >= hp else (1.9 if hp_ratio < 0.65 else 1.4)
                score += 25.0 + useful_block * urgency
            else:
                # Don't waste energy over-blocking when no damage is incoming
                # unless the card also draws/deals damage/channels orbs
                if any(k in txt for k in ("draw", "damage", "channel", "frost", "energy")):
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
                if all(int(e.get("hp", 999)) + int(e.get("block", 0)) <= est_dmg for e in alive_enemies) and alive_enemies:
                    score += 200.0  # Immediate combat win!
            elif "target_index" in params:
                t_enemy = enemies_by_idx.get(int(params["target_index"]))
                if t_enemy is not None:
                    score += _score_target_enemy(t_enemy, est_dmg) * 0.6
                    if len(alive_enemies) == 1 and int(t_enemy.get("hp", 999)) + int(t_enemy.get("block", 0)) <= est_dmg:
                        score += 200.0  # Lethal!
            elif len(targetable_enemies) == 1:
                t_enemy = targetable_enemies[0]
                if int(t_enemy.get("hp", 999)) + int(t_enemy.get("block", 0)) <= est_dmg:
                    score += 180.0

        elif ctype == "skill":
            score += 18.0
            if "exhaust" in txt and "choose" in txt and len(hand) <= 1:
                score -= 20.0

        # Penalize high cost slightly when tight on defense
        if unblocked > 0 and not _is_defensive_card(card) and cost_val >= energy and unblocked >= hp * 0.35:
            score -= 12.0

        if score > 0 and (best_play is None or score > best_play[0]):
            t_label = ""
            if "target_index" in params and int(params["target_index"]) in enemies_by_idx:
                t_label = f" -> {enemies_by_idx[int(params['target_index'])].get('name')}"
            best_play = (
                score,
                params,
                f"Play {card.get('name')} (cost={cost}, score={score:.1f}){t_label}",
            )

    if best_play is not None:
        return "play_card", best_play[1], best_play[2]

    return "end_turn", {}, f"End turn (round={round_num}, E={energy}, block={block}, inc={incoming})"


def _score_card_option_for_pick(opt: dict[str, Any], *, want_best: bool) -> float:
    """Score a card option (higher = better to pick for upgrade/reward, or lower if removing/discarding)."""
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


def choose_overlay_action(
    state: dict[str, Any],
    failed_keys: set[str],
    shop_purchases_this_floor: int,
    shop_removed_this_floor: bool,
    skipped_card_reward_this_floor: bool = False,
) -> tuple[str, dict[str, Any], str]:
    """Choose deterministic action for non-combat screens and overlays."""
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
    potions = run_obj.get("potions") or []
    has_open_potion_slot = len(potions) < max_potions

    enabled_opts = [o for o in options if o.get("enabled", True)]

    def _is_failed(action: str, params: dict[str, Any]) -> bool:
        return f"{action}:{json.dumps(params, sort_keys=True)}" in failed_keys

    # 1) Game Over / Victory
    if screen in ("game_over", "victory") or ov_type in ("game_over", "victory"):
        if not _is_failed("proceed", {}):
            return "proceed", {}, f"Proceed from {screen}"

    # 2) Dialogue (e.g. Neow intro)
    if ov_type == "dialogue":
        if not _is_failed("proceed", {}):
            return "proceed", {}, "Advance dialogue"

    # 3) Card Reward
    if screen == "card_reward" or ov_type == "card_reward":
        card_opts = [
            o for o in enabled_opts if (o.get("kind") or "") != "card_reward_alternative"
        ]

        if card_opts:
            scored = sorted(
                card_opts,
                key=lambda o: _score_card_option_for_pick(o, want_best=True),
                reverse=True,
            )
            best = scored[0]
            best_score = _score_card_option_for_pick(best, want_best=True)
            should_skip = deck_count >= 24 and best_score < 25.0 and bool(overlay.get("can_skip"))
            if not should_skip:
                params = {"indices": [int(best["index"])], "confirm": True}
                if not _is_failed("choose_cards", params):
                    return "choose_cards", params, f"Pick card reward: {best.get('label')}"
                # Fallback to choose_option if choose_cards failed
                opt_params = {"index": int(best["index"])}
                if not _is_failed("choose_option", opt_params):
                    return "choose_option", opt_params, f"Pick card reward option: {best.get('label')}"

        # Prefer Singing Bowl if skipping, else skip
        alt_from_options = [o for o in enabled_opts if (o.get("kind") or "") == "card_reward_alternative"]
        bowl = next((a for a in alt_from_options if "bowl" in (a.get("label") or "").lower()), None)
        if bowl is None:
            bowl_alt = next(
                (a for a in alternatives if isinstance(a, dict) and a.get("enabled", True) and "bowl" in (a.get("label") or "").lower()),
                None,
            )
            if bowl_alt is not None and bowl_alt.get("option_index") is not None:
                bowl = {"index": bowl_alt["option_index"], "label": bowl_alt.get("label")}
        if bowl is not None and bowl.get("index") is not None:
            b_params = {"index": int(bowl["index"])}
            if not _is_failed("choose_option", b_params):
                return "choose_option", b_params, f"Take alternative: {bowl.get('label')}"
        if overlay.get("can_skip") and not _is_failed("skip", {}):
            return "skip", {}, "Skip card reward"
        if overlay.get("can_proceed") and not _is_failed("proceed", {}):
            return "proceed", {}, "Proceed from card reward"

    # 4) In-combat hand_select or deck/grid card_select
    if ov_type in ("hand_select", "card_select", "card_choice"):
        prompt_l = f"{overlay.get('title', '')} {overlay.get('prompt', '')}".lower()
        want_best = not any(kw in prompt_l for kw in ("discard", "exhaust", "remove", "purge", "curse"))
        min_sel = max(0, int(overlay.get("min_select") or 0))
        max_sel = max(min_sel, int(overlay.get("max_select") or max(1, min_sel)))
        already_selected = set(int(i) for i in (overlay.get("selected_indices") or []))

        if enabled_opts:
            target_count = max(1, min_sel) if (min_sel > 0 or want_best) else 0
            target_count = min(target_count, max_sel, len(enabled_opts))
            if target_count == 0 and overlay.get("can_skip") and not _is_failed("skip", {}):
                return "skip", {}, f"Skip optional {ov_type}"
            if len(already_selected) >= target_count and target_count > 0:
                if not _is_failed("choose_cards", {"indices": [], "confirm": True}):
                    return "choose_cards", {"indices": [], "confirm": True}, f"Confirm existing selection in {ov_type}"
                if overlay.get("can_proceed") and not _is_failed("proceed", {}):
                    return "proceed", {}, f"Confirm/proceed {ov_type}"
            candidates = [o for o in enabled_opts if int(o["index"]) not in already_selected]
            if not candidates:
                candidates = enabled_opts
            scored = sorted(
                candidates,
                key=lambda o: _score_card_option_for_pick(o, want_best=want_best),
                reverse=True,
            )
            need = max(1, target_count - len(already_selected))
            chosen = [int(o["index"]) for o in scored[:need]]
            params = {"indices": chosen, "confirm": True}
            if not _is_failed("choose_cards", params):
                labels = [o.get("label") for o in scored[:need]]
                return "choose_cards", params, f"{ov_type}: choose {labels}"
        if overlay.get("can_proceed") and not _is_failed("proceed", {}):
            return "proceed", {}, f"Confirm/proceed {ov_type}"
        if overlay.get("can_skip") and not _is_failed("skip", {}):
            return "skip", {}, f"Skip {ov_type}"
        if overlay.get("can_cancel") and not _is_failed("choose_cards", {"indices": [], "cancel": True}):
            return "choose_cards", {"indices": [], "cancel": True}, f"Cancel {ov_type}"

    # 5) Rewards Screen
    if screen == "rewards" or ov_type == "rewards":
        for opt in enabled_opts:
            kind = (opt.get("kind") or "").lower()
            label_l = (opt.get("label") or "").lower()
            # Avoid repeatedly trying to claim a potion when belt is full
            if ("potion" in kind or "potion" in label_l) and not has_open_potion_slot:
                continue
            # Avoid re-opening a card reward we already skipped on this floor
            if skipped_card_reward_this_floor and ("card" in kind or "card" in label_l):
                continue
            params = {"index": int(opt["index"])}
            if not _is_failed("choose_option", params):
                return "choose_option", params, f"Claim reward: {opt.get('label')}"
        if overlay.get("can_proceed") and not _is_failed("proceed", {}):
            return "proceed", {}, "Proceed from rewards"

    # 6) Rest Site (Heal vs Smith)
    if screen == "rest_site" or ov_type == "rest_site":
        if enabled_opts:
            rest_opt = next(
                (o for o in enabled_opts if any(k in f"{o.get('id','')} {o.get('label','')}".lower() for k in ("rest", "heal"))),
                None,
            )
            smith_opt = next(
                (o for o in enabled_opts if any(k in f"{o.get('id','')} {o.get('label','')}".lower() for k in ("smith", "upgrade"))),
                None,
            )
            preferred = rest_opt if hp_ratio < 0.72 else (smith_opt or rest_opt)
            ordered = [o for o in [preferred, smith_opt, rest_opt, *enabled_opts] if o is not None]
            seen_idx: set[int] = set()
            for opt in ordered:
                idx = int(opt["index"])
                if idx in seen_idx:
                    continue
                seen_idx.add(idx)
                params = {"index": idx}
                if not _is_failed("choose_option", params):
                    return "choose_option", params, f"Rest site: {opt.get('label')} (hp={hp}/{max_hp})"
        if overlay.get("can_proceed") and not _is_failed("proceed", {}):
            return "proceed", {}, "Leave rest site"

    # 7) Shop (buy card removal / relic / affordable good card, then leave)
    if screen == "shop" or ov_type == "shop":
        if len(enabled_opts) == 1 and enabled_opts[0].get("cost") is None and "open" in (enabled_opts[0].get("label") or "").lower():
            op_params = {"index": int(enabled_opts[0]["index"])}
            if not _is_failed("choose_option", op_params):
                return "choose_option", op_params, f"Shop: open inventory ({enabled_opts[0].get('label')})"
        if shop_purchases_this_floor < 3 and enabled_opts:
            affordable = [
                o
                for o in enabled_opts
                if (o.get("cost") is None or int(o.get("cost", 99999)) <= gold)
                and not _is_failed("choose_option", {"index": int(o["index"])})
            ]
            # Priority 1: Card removal (once per shop)
            if not shop_removed_this_floor:
                removal = next(
                    (
                        o
                        for o in affordable
                        if "removal" in (o.get("kind") or "").lower()
                        or "remove" in (o.get("label") or "").lower()
                    ),
                    None,
                )
                if removal is not None:
                    return (
                        "choose_option",
                        {"index": int(removal["index"])},
                        f"Shop: card removal ({removal.get('cost')}g)",
                    )
            # Priority 2: Affordable relic
            relic_opt = next(
                (o for o in affordable if "relic" in (o.get("kind") or "").lower()),
                None,
            )
            if relic_opt is not None:
                return (
                    "choose_option",
                    {"index": int(relic_opt["index"])},
                    f"Shop: buy relic {relic_opt.get('label')} ({relic_opt.get('cost')}g)",
                )
            # Priority 3: Affordable card if deck is still lean
            if deck_count < 20 and gold >= 90:
                card_shop = [o for o in affordable if "card" in (o.get("kind") or "").lower() and "removal" not in (o.get("kind") or "").lower()]
                if card_shop:
                    card_shop.sort(key=lambda o: _score_card_option_for_pick(o, want_best=True), reverse=True)
                    pick = card_shop[0]
                    return (
                        "choose_option",
                        {"index": int(pick["index"])},
                        f"Shop: buy card {pick.get('label')} ({pick.get('cost')}g)",
                    )
            # Priority 4: Cheap potion if open slot & HP < 75%
            if has_open_potion_slot and hp_ratio < 0.75:
                pot_opt = next(
                    (o for o in affordable if "potion" in (o.get("kind") or "").lower()),
                    None,
                )
                if pot_opt is not None:
                    return (
                        "choose_option",
                        {"index": int(pot_opt["index"])},
                        f"Shop: buy potion {pot_opt.get('label')} ({pot_opt.get('cost')}g)",
                    )
        if not _is_failed("proceed", {}):
            return "proceed", {}, "Leave shop"

    # 8) Treasure Room (open chest, claim relic, proceed)
    if screen == "treasure" or ov_type == "treasure":
        for opt in enabled_opts:
            params = {"index": int(opt["index"])}
            if not _is_failed("choose_option", params):
                return "choose_option", params, f"Treasure: {opt.get('label')}"
        if overlay.get("can_proceed") and not _is_failed("proceed", {}):
            return "proceed", {}, "Leave treasure room"

    # 9) Event Room (Neow & narrative events)
    if screen == "event" or ov_type == "event":
        non_proceed = [o for o in enabled_opts if not (o.get("metadata") or {}).get("is_proceed")]
        if non_proceed:
            def _score_event_opt(o: dict[str, Any]) -> float:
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
                if "leave" in txt or "ignore" in txt:
                    s -= 3.0
                return s

            ranked = sorted(non_proceed, key=_score_event_opt, reverse=True)
            for opt in ranked:
                params = {"index": int(opt["index"])}
                if not _is_failed("choose_option", params):
                    return "choose_option", params, f"Event choice: {opt.get('label')}"
        if overlay.get("can_proceed") and not _is_failed("proceed", {}):
            return "proceed", {}, "Proceed from event"
        for opt in enabled_opts:
            params = {"index": int(opt["index"])}
            if not _is_failed("choose_option", params):
                return "choose_option", params, f"Event proceed option: {opt.get('label')}"

    # 10) Map Screen
    if screen == "map":
        map_info = state.get("map") or {}
        avail = map_info.get("available_nodes") or []
        if avail:
            if hp_ratio < 0.50:
                prio = {"rest": 1, "rest_site": 1, "treasure": 2, "event": 3, "unknown": 3, "shop": 4, "merchant": 4, "monster": 5, "elite": 6, "boss": 7}
            elif hp_ratio >= 0.70 and gold >= 180:
                prio = {"treasure": 1, "shop": 2, "merchant": 2, "monster": 3, "event": 4, "unknown": 4, "rest": 5, "rest_site": 5, "elite": 6, "boss": 7}
            else:
                prio = {"treasure": 1, "monster": 2, "event": 3, "unknown": 3, "rest": 4, "rest_site": 4, "shop": 5, "merchant": 5, "elite": 6, "boss": 7}

            ranked_nodes = sorted(
                avail,
                key=lambda n: (prio.get(str(n.get("type", "")).lower(), 9), int(n.get("index", 0))),
            )
            for node in ranked_nodes:
                params = {"index": int(node["index"])}
                if not _is_failed("map_move", params):
                    return (
                        "map_move",
                        params,
                        f"Map move -> {node.get('type')} ({node.get('col')},{node.get('row')})",
                    )
        elif not _is_failed("close_map", {}):
            return "close_map", {}, "Map has no available nodes -> close_map"

    # 11) Generic fallback across modals / unknown overlays / legal_actions
    if overlay.get("can_proceed") and not _is_failed("proceed", {}):
        return "proceed", {}, f"Fallback proceed on {screen}/{ov_type}"
    if overlay.get("can_skip") and not _is_failed("skip", {}):
        return "skip", {}, f"Fallback skip on {screen}/{ov_type}"
    for opt in enabled_opts:
        params = {"index": int(opt["index"])}
        if not _is_failed("choose_option", params):
            return "choose_option", params, f"Fallback option: {opt.get('label')}"
    for act in legal:
        a_name = str(act.get("action") or "")
        a_params = dict(act.get("params") or {})
        if a_name in ("abandon_run", "discard_potion", "open_map", "close_map"):
            continue
        if not _is_failed(a_name, a_params):
            return a_name, a_params, f"Fallback legal action: {act.get('label') or a_name}"

    return "wait_idle", {"timeout_ms": 5000}, f"Wait idle on {screen}/{ov_type}"


def state_signature(state: dict[str, Any]) -> tuple[Any, ...]:
    """Compact signature for deadlock detection."""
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


async def run_bot(args: argparse.Namespace) -> int:
    cfg = ServerConfig(bridge_url=args.bridge_url or "")
    proc_mgr = ProcessManager(cfg)
    bridge = BridgeClient(cfg.bridge_url, timeout_s=max(cfg.http_timeout_s, 20.0))

    launched_by_bot = False
    launched_pid: int | None = None
    timescale_changed = False
    baseline_seq = 0
    started_run = False

    floors: list[FloorTelemetry] = []
    current_floor_rec: FloorTelemetry | None = None
    total_actions = 0
    total_cards_played = 0
    total_potions_used = 0
    combats_won = 0
    outcome = "in_progress"
    t_start = time.monotonic()

    try:
        # --------------------------------------------------------------
        # 1. Connect to bridge (or launch game if --launch is passed)
        # --------------------------------------------------------------
        health = await bridge.health(timeout_s=2.5)
        if health.get("ok") and (health.get("data") or {}).get("ready"):
            hdata = health["data"]
            log_bot(
                "INIT",
                f"Connected to healthy bridge PID={hdata.get('pid')} | screen={hdata.get('screen')} | "
                f"version={hdata.get('game_version')}",
            )
        else:
            if not args.launch:
                log_bot(
                    "ERROR",
                    f"STS2 bridge not reachable at {cfg.bridge_url}. Pass --launch to start SlayTheSpire2.exe automatically.",
                )
                return 2

            # Backup settings.save & ensure bridge mod is enabled
            settings_path = cfg.resolve_settings_path()
            if settings_path.is_file():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                bak = settings_path.with_name(f"{settings_path.name}.autobot_bak.{stamp}")
                shutil.copy2(settings_path, bak)
                log_bot("SAFETY", f"Backed up settings.save -> {bak}")
                enable_res = proc_mgr.ensure_mod_enabled(
                    mod_id="Sts2McpBridge",
                    source="mods_directory",
                    enabled=True,
                    backup=False,
                )
                if not enable_res.get("ok"):
                    log_bot("ERROR", f"Failed to enable Sts2McpBridge in settings.save: {enable_res}")
                    return 2

            log_bot(
                "LAUNCH",
                f"Launching SlayTheSpire2.exe (renderer={args.renderer}, windowed=True, skip_intro=True, timeout={args.launch_timeout}s)...",
            )
            launch_res = proc_mgr.launch(
                renderer=args.renderer,
                windowed=True,
                skip_intro=True,
                width=1280,
                height=720,
            )
            if not launch_res.get("ok"):
                log_bot("ERROR", f"Launch failed: {launch_res}")
                return 2

            launched_by_bot = not bool(launch_res.get("already_running"))
            launched_pid = int(launch_res["pid"]) if launch_res.get("pid") else None
            health = await bridge.wait_for_health(
                timeout_s=args.launch_timeout,
                require_ready=True,
                is_process_alive=(lambda: is_pid_running(launched_pid)) if launched_pid else None,
            )
            if not health.get("ok"):
                log_bot("ERROR", f"Bridge did not become ready: {health.get('error')}")
                return 2
            hdata = health["data"]
            log_bot(
                "LAUNCH",
                f"Bridge ready! PID={hdata.get('pid')} | screen={hdata.get('screen')} | mods={hdata.get('loaded_mods')}",
            )

        # Capture baseline log & event cursors
        base_logs = await bridge.logs(since_seq=0, limit=1)
        baseline_seq = int(((base_logs.get("data") or {}).get("latest_seq")) or 0)
        base_events = await bridge.events(since_seq=0, limit=1)
        event_seq = int(((base_events.get("data") or {}).get("latest_seq")) or 0) if base_events.get("ok") else 0
        events_available = bool(base_events.get("ok"))
        compact_chars_total = 0
        json_chars_total = 0
        compact_renders = 0
        last_state_version = 0

        # Set timescale if requested
        if args.timescale and abs(args.timescale - 1.0) > 1e-3:
            ts_res = await bridge.debug_helper("set_timescale", params={"scale": float(args.timescale)})
            if ts_res.get("ok"):
                timescale_changed = True
                log_bot("SPEED", f"Set timescale={args.timescale:.2f}x")
            else:
                log_bot("WARN", f"set_timescale({args.timescale}) failed: {ts_res.get('error')}")

        # --------------------------------------------------------------
        # 2. Start Unsaved Seeded Run
        # --------------------------------------------------------------
        log_bot(
            "RUN",
            f"Starting unsaved run: character={args.character} | seed={args.seed} | "
            f"ascension={args.ascension} | max_floors={args.max_floors}",
        )
        start_res = await bridge.act(
            action="start_run",
            params={
                "character_id": args.character,
                "seed": args.seed,
                "ascension": args.ascension,
                "should_save": False,
                "force": True,
            },
            wait_for_idle=True,
            timeout_ms=25000,
            return_state="standard",
        )
        if not start_res.get("ok"):
            log_bot("ERROR", f"start_run failed: {start_res.get('error')}")
            return 1
        started_run = True
        last_state_version = int(start_res.get("state_version", 0))
        state = (start_res.get("data") or {}).get("state")
        if not state:
            state_env = await bridge.state(detail="standard")
            last_state_version = int(state_env.get("state_version", last_state_version))
            state = state_env.get("data")
        if not state or not state.get("in_run"):
            log_bot("ERROR", f"Not in_run after start_run: {state}")
            return 1

        run_obj = state.get("run") or {}
        actual_char = run_obj.get("character_id") or args.character
        log_bot(
            "RUN",
            f"Run active! character={actual_char} ({run_obj.get('character_name')}) | "
            f"floor={run_obj.get('floor')} | hp={run_obj.get('hp')}/{run_obj.get('max_hp')} | "
            f"gold={run_obj.get('gold')}",
        )

        # --------------------------------------------------------------
        # 3. Main Play Loop with Floor Telemetry & Deadlock Guard
        # --------------------------------------------------------------
        last_sig: tuple[Any, ...] | None = None
        unchanged_count = 0
        failed_keys_for_sig: set[str] = set()
        shop_purchases_this_floor = 0
        shop_removed_this_floor = False
        skipped_card_reward_this_floor = False
        was_in_combat = False
        last_combat_round = 0

        async def _drain_floor_events(rec: FloorTelemetry | None) -> None:
            nonlocal event_seq
            if not events_available or rec is None:
                return
            for _ in range(5):
                ev_res = await bridge.events(since_seq=event_seq, limit=500)
                if not ev_res.get("ok"):
                    return
                ev_data = ev_res.get("data") or {}
                entries = ev_data.get("entries") or []
                latest = int(ev_data.get("latest_seq") or event_seq)
                if entries:
                    accumulate_events(entries, rec, actual_char)
                event_seq = max(event_seq, latest)
                if not ev_data.get("has_more"):
                    break

        async def _finalize_floor(cur_run: dict[str, Any]) -> None:
            nonlocal current_floor_rec
            if current_floor_rec is None:
                return
            await _drain_floor_events(current_floor_rec)
            current_floor_rec.hp_end = int(cur_run.get("hp", current_floor_rec.hp_end))
            current_floor_rec.max_hp_end = int(cur_run.get("max_hp", current_floor_rec.max_hp_end))
            current_floor_rec.gold_end = int(cur_run.get("gold", current_floor_rec.gold_end))
            current_floor_rec.duration_s = round(time.monotonic() - current_floor_rec.started_at, 2)
            floors.append(current_floor_rec)
            log_bot(
                "FLOOR",
                f"Completed Floor {current_floor_rec.floor} ({current_floor_rec.room_type}) | "
                f"HP {current_floor_rec.hp_start}->{current_floor_rec.hp_end}/{current_floor_rec.max_hp_end} | "
                f"Gold {current_floor_rec.gold_start}->{current_floor_rec.gold_end} | "
                f"turns={current_floor_rec.turns_taken} cards={current_floor_rec.cards_played} "
                f"dmg_dealt={current_floor_rec.damage_dealt} dmg_taken={current_floor_rec.damage_taken} "
                f"blk={current_floor_rec.block_gained} ev={current_floor_rec.events_count} ({current_floor_rec.duration_s:.1f}s)",
            )
            current_floor_rec = None

        for step in range(1, args.max_steps + 1):
            if not state:
                st_env = await bridge.state(detail="standard")
                if not st_env.get("ok"):
                    log_bot("ERROR", f"GET /state failed at step {step}: {st_env.get('error')}")
                    outcome = "error"
                    return 1
                state = st_env["data"]

            screen = state.get("screen") or "unknown"
            in_run = bool(state.get("in_run"))
            in_combat = bool(state.get("in_combat"))
            run_obj = state.get("run") or {}
            overlay = state.get("overlay") or {}
            ov_type = overlay.get("type")

            # Track combat completions
            if was_in_combat and not in_combat and screen in ("rewards", "card_reward", "map", "victory"):
                combats_won += 1
                was_in_combat = False
                last_combat_round = 0
            elif in_combat:
                was_in_combat = True
                cur_round = int((state.get("combat") or {}).get("round", 1))
                if cur_round > last_combat_round:
                    if current_floor_rec is not None:
                        current_floor_rec.turns_taken += 1
                    last_combat_round = cur_round

            # Track floor transitions
            if in_run and run_obj:
                cur_floor = int(run_obj.get("floor", 0))
                cur_room = str(run_obj.get("room_type") or screen)
                if current_floor_rec is None or cur_floor != current_floor_rec.floor:
                    if current_floor_rec is not None:
                        await _finalize_floor(run_obj)
                    current_floor_rec = FloorTelemetry(
                        floor=cur_floor,
                        act_index=int(run_obj.get("act_index", 0)),
                        room_type=cur_room,
                        hp_start=int(run_obj.get("hp", 0)),
                        max_hp_start=int(run_obj.get("max_hp", 0)),
                        hp_end=int(run_obj.get("hp", 0)),
                        max_hp_end=int(run_obj.get("max_hp", 0)),
                        gold_start=int(run_obj.get("gold", 0)),
                        gold_end=int(run_obj.get("gold", 0)),
                    )
                    shop_purchases_this_floor = 0
                    shop_removed_this_floor = False
                    skipped_card_reward_this_floor = False
                elif current_floor_rec.room_type in ("unknown", "unassigned", "map") and cur_room not in ("unknown", "unassigned", "map"):
                    current_floor_rec.room_type = cur_room

            # Check terminal outcomes
            if screen in ("victory", "game_over"):
                await _finalize_floor(run_obj)
                outcome = "victory" if screen == "victory" else "defeat"
                log_bot("DONE", f"Run ended ({outcome}) on floor {run_obj.get('floor')}.")
                for _ in range(3):
                    pr = await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=12000, return_state="summary")
                    st_after = (pr.get("data") or {}).get("state") or {}
                    if st_after.get("screen") == "main_menu" or not st_after.get("in_run"):
                        break
                break

            if not in_run and screen == "main_menu":
                await _finalize_floor(run_obj)
                outcome = "returned_to_menu"
                log_bot("DONE", "Returned cleanly to main_menu.")
                break

            # Target floor goal reached: stop cleanly once on map at floor >= max_floors
            if screen == "map" and in_run and int(run_obj.get("floor", 0)) >= args.max_floors:
                await _finalize_floor(run_obj)
                outcome = "target_floors_reached"
                log_bot(
                    "GOAL",
                    f"Target floor {args.max_floors} completed cleanly (current floor={run_obj.get('floor')}, "
                    f"HP={run_obj.get('hp')}/{run_obj.get('max_hp')}, Gold={run_obj.get('gold')})!",
                )
                break

            # Deadlock detection
            sig = state_signature(state)
            if sig == last_sig:
                unchanged_count += 1
            else:
                last_sig = sig
                unchanged_count = 0
                failed_keys_for_sig.clear()

            if unchanged_count >= 10:
                log_bot(
                    "DEADLOCK",
                    f"State unchanged for {unchanged_count} consecutive steps at screen={screen} ov={ov_type} "
                    f"floor={run_obj.get('floor')}! Aborting cleanly.",
                )
                if args.verbose:
                    log_bot("DEADLOCK", json.dumps(state, ensure_ascii=False, indent=2)[:2000])
                outcome = "deadlock"
                return 3

            # Decide next action
            if not state.get("is_idle", True):
                action_name, action_params, reason = "wait_idle", {"timeout_ms": 8000}, "Waiting for game to settle"
            elif unchanged_count >= 5:
                # Deadlock recovery heuristics
                recovery_candidates: list[tuple[str, dict[str, Any], str]] = []
                if screen == "map" and not (state.get("map") or {}).get("available_nodes"):
                    recovery_candidates.append(("close_map", {}, "Recovery: close_map (no available nodes)"))
                if overlay.get("can_proceed"):
                    recovery_candidates.append(("proceed", {}, "Recovery: proceed"))
                if overlay.get("can_skip"):
                    recovery_candidates.append(("skip", {}, "Recovery: skip"))
                if in_combat and not overlay:
                    recovery_candidates.append(("end_turn", {}, "Recovery: end_turn"))
                if in_run and not in_combat and screen not in ("map", "combat") and not overlay:
                    recovery_candidates.append(("open_map", {}, "Recovery: open_map"))
                for la in state.get("legal_actions") or []:
                    an = str(la.get("action") or "")
                    if an not in ("abandon_run", "discard_potion", "open_map", "close_map"):
                        recovery_candidates.append((an, dict(la.get("params") or {}), f"Recovery legal: {an}"))
                chosen_rec = next(
                    (
                        c
                        for c in recovery_candidates
                        if f"{c[0]}:{json.dumps(c[1], sort_keys=True)}" not in failed_keys_for_sig
                    ),
                    ("wait_idle", {"timeout_ms": 5000}, "Recovery: wait_idle"),
                )
                action_name, action_params, reason = chosen_rec
            elif screen == "combat" and in_combat and not ov_type:
                action_name, action_params, reason = choose_combat_action(state, failed_keys_for_sig)
            else:
                action_name, action_params, reason = choose_overlay_action(
                    state,
                    failed_keys_for_sig,
                    shop_purchases_this_floor,
                    shop_removed_this_floor,
                    skipped_card_reward_this_floor,
                )

            if args.use_compact and action_name != "wait_idle":
                compact_md = render_compact_state(state, state_version=last_state_version)
                compact_chars_total += len(compact_md)
                json_chars_total += len(json.dumps(state, ensure_ascii=False))
                compact_renders += 1
                if args.verbose:
                    print(compact_md + "\n", flush=True)

            if args.verbose or action_name not in ("play_card", "wait_idle"):
                log_bot(
                    f"STEP {step}",
                    f"F{run_obj.get('floor', '?')} [{screen}{('/' + ov_type) if ov_type else ''}] -> {action_name}({action_params}) | {reason}",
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
                last_state_version = int(res.get("state_version", last_state_version))
            total_actions += 1
            if current_floor_rec is not None:
                current_floor_rec.actions_taken += 1

            act_ok = bool(res.get("ok")) and (
                not (res.get("data") or {}).get("results")
                or bool((res["data"]["results"][0]).get("ok", True))
            )

            if not act_ok:
                err = res.get("error") or ((res.get("data") or {}).get("results") or [{}])[0].get("error")
                log_bot("WARN", f"Action {action_name}({action_params}) failed: {err}")
                failed_keys_for_sig.add(act_key)
                # Refresh state cleanly after failure
                st_env = await bridge.state(detail="standard")
                state = st_env.get("data") if st_env.get("ok") else None
                continue

            # Track stats on success
            if action_name == "play_card":
                total_cards_played += 1
                if current_floor_rec is not None:
                    current_floor_rec.cards_played += 1
            elif action_name == "use_potion":
                total_potions_used += 1
                if current_floor_rec is not None:
                    current_floor_rec.potions_used += 1
            elif screen == "shop" and action_name == "choose_option":
                if "open" not in reason.lower():
                    shop_purchases_this_floor += 1
                if "removal" in reason.lower():
                    shop_removed_this_floor = True
            elif (screen == "card_reward" or ov_type == "card_reward") and action_name == "skip":
                skipped_card_reward_this_floor = True

            # Use returned state or refetch
            next_state = (res.get("data") or {}).get("state")
            if next_state is not None:
                # If the action succeeded without changing state at all, record key to prevent loops
                if state_signature(next_state) == sig:
                    if action_name == "wait_idle":
                        await asyncio.sleep(0.25)
                        st_poll = await bridge.state(detail="standard")
                        if st_poll.get("ok") and st_poll.get("data") is not None:
                            next_state = st_poll["data"]
                    else:
                        failed_keys_for_sig.add(act_key)
                state = next_state
            else:
                st_env = await bridge.state(detail="standard")
                state = st_env.get("data") if st_env.get("ok") else None

        else:
            await _finalize_floor((state or {}).get("run") or {})
            outcome = "max_steps_reached"
            log_bot("DONE", f"Reached --max-steps ({args.max_steps}).")

        # --------------------------------------------------------------
        # 4. Log Audit & Telemetry Summary
        # --------------------------------------------------------------
        logs_res = await bridge.logs(since_seq=baseline_seq, limit=300, level="error,exception")
        if not logs_res.get("ok"):
            new_errors = [
                {
                    "category": "Sts2McpBridge.LogAudit",
                    "level": "error",
                    "message": f"GET /logs audit failed: {logs_res.get('error') or 'unknown error'}",
                }
            ]
        else:
            raw_entries = (logs_res.get("data") or {}).get("entries")
            if isinstance(raw_entries, list):
                new_errors = raw_entries
            else:
                new_errors = [
                    {
                        "category": "Sts2McpBridge.LogAudit",
                        "level": "error",
                        "message": "GET /logs returned malformed response (missing entries list).",
                    }
                ]
        bridge_errors = [
            e
            for e in new_errors
            if any(
                tok in f"{e.get('category', '')} {e.get('message', '')} {e.get('stack_trace', '')}".lower()
                for tok in _BRIDGE_ERROR_TOKENS
            )
        ]

        elapsed_s = round(time.monotonic() - t_start, 2)
        total_events = sum(f.events_count for f in floors)
        total_dmg_dealt = sum(f.damage_dealt for f in floors)
        total_dmg_taken = sum(f.damage_taken for f in floors)
        total_dmg_blocked = sum(f.damage_blocked for f in floors)
        total_block_gained = sum(f.block_gained for f in floors)
        total_energy_spent = sum(f.energy_spent for f in floors)
        total_kills = sum(f.kills for f in floors)
        compact_savings_pct = (
            round((1.0 - (compact_chars_total / json_chars_total)) * 100.0, 1)
            if json_chars_total > 0
            else None
        )
        summary = {
            "character": actual_char,
            "seed": args.seed,
            "ascension": args.ascension,
            "max_floors": args.max_floors,
            "timescale": args.timescale,
            "use_compact": args.use_compact,
            "compact_renders": compact_renders,
            "compact_char_savings_pct": compact_savings_pct,
            "outcome": outcome,
            "elapsed_s": elapsed_s,
            "floors_completed": len(floors),
            "highest_floor": max((f.floor for f in floors), default=0),
            "combats_won": combats_won,
            "total_actions": total_actions,
            "total_cards_played": total_cards_played,
            "total_potions_used": total_potions_used,
            "combat_events": {
                "events_available": events_available,
                "total_events": total_events,
                "damage_dealt": total_dmg_dealt,
                "damage_taken": total_dmg_taken,
                "damage_blocked": total_dmg_blocked,
                "block_gained": total_block_gained,
                "energy_spent": total_energy_spent,
                "kills": total_kills,
            },
            "new_error_count": len(new_errors),
            "bridge_error_count": len(bridge_errors),
            "floors": [asdict(f) for f in floors],
        }

        print("\n=== AUTO-PLAY BOT SUMMARY ===", flush=True)
        print(
            f"Character: {summary['character']} | Seed: {summary['seed']} | Outcome: {outcome} | "
            f"Elapsed: {elapsed_s:.1f}s",
            flush=True,
        )
        print(
            f"Floors: {summary['floors_completed']} (max floor {summary['highest_floor']}) | "
            f"Combats won: {combats_won} | Actions: {total_actions} | Cards played: {total_cards_played} | "
            f"Potions used: {total_potions_used} | Errors: {len(new_errors)} (bridge={len(bridge_errors)})",
            flush=True,
        )
        print(
            f"Combat Telemetry (/events): events={total_events} | dmg_dealt={total_dmg_dealt} | "
            f"dmg_taken={total_dmg_taken} | dmg_blocked={total_dmg_blocked} | "
            f"block_gained={total_block_gained} | energy_spent={total_energy_spent} | kills={total_kills}",
            flush=True,
        )
        if args.use_compact and compact_savings_pct is not None:
            print(
                f"Compact State Telemetry: renders={compact_renders} | "
                f"compact_chars={compact_chars_total} vs json_chars={json_chars_total} "
                f"({compact_savings_pct:.1f}% smaller)",
                flush=True,
            )
        for f in floors:
            print(
                f"  - Floor {f.floor:2d} [{f.room_type:10s}] HP {f.hp_start:3d}->{f.hp_end:3d}/{f.max_hp_end:<3d} "
                f"Gold {f.gold_start:4d}->{f.gold_end:<4d} turns={f.turns_taken} cards={f.cards_played} "
                f"dealt={f.damage_dealt} taken={f.damage_taken} blk={f.block_gained} ev={f.events_count} ({f.duration_s:.1f}s)",
                flush=True,
            )

        if args.report_json:
            out_path = Path(args.report_json).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            log_bot("REPORT", f"Saved telemetry JSON -> {out_path}")

        print("SUMMARY_JSON=" + json.dumps(summary, ensure_ascii=False), flush=True)

        if bridge_errors:
            log_bot("FAIL", f"Bridge logged {len(bridge_errors)} error(s): {bridge_errors[:3]}")
            return 1
        if outcome in ("deadlock", "error"):
            return 1
        return 0

    except Exception as exc:
        log_bot("FAIL", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1

    finally:
        # Cleanly restore timescale and abandon unsaved run if keeping game alive
        try:
            if timescale_changed and not args.stop_on_exit:
                await bridge.debug_helper("set_timescale", params={"scale": 1.0})
        except Exception:
            pass

        try:
            if started_run and not args.keep_run and not args.stop_on_exit:
                st = await bridge.state(detail="summary")
                if st.get("ok") and (st.get("data") or {}).get("in_run"):
                    await bridge.act(action="abandon_run", wait_for_idle=True, timeout_ms=12000, return_state="none")
                    log_bot("CLEANUP", "Abandoned unsaved run -> main_menu")
        except Exception:
            pass

        await bridge.aclose()

        if args.stop_on_exit:
            log_bot("CLEANUP", f"Stopping SlayTheSpire2.exe (pid={launched_pid})...")
            try:
                stop_res = await proc_mgr.stop(pid=launched_pid if launched_by_bot else None, timeout_s=10.0)
                log_bot("CLEANUP", f"Stop result: {stop_res}")
            except Exception as stop_exc:
                log_bot("CLEANUP", f"Failed to stop game: {stop_exc}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Standalone zero-LLM deterministic heuristic player bot for Slay the Spire 2."
    )
    parser.add_argument(
        "--character",
        default="IRONCLAD",
        help="Character ID or name (e.g., IRONCLAD, SILENT, DEFECT, NECROBINDER, REGENT, or a custom CHARACTER.* ID).",
    )
    parser.add_argument(
        "--seed",
        default="AUTOBOT001",
        help="Deterministic run seed (default: AUTOBOT001).",
    )
    parser.add_argument(
        "--max-floors",
        type=int,
        default=5,
        help="Stop cleanly once this floor number is completed and map is reached (default: 5).",
    )
    parser.add_argument(
        "--timescale",
        type=float,
        default=4.0,
        help="Engine timescale during bot play (0.1..10.0, default: 4.0).",
    )
    parser.add_argument(
        "--ascension",
        type=int,
        default=0,
        help="Ascension level (default: 0).",
    )
    parser.add_argument(
        "--launch",
        action="store_true",
        help="Launch SlayTheSpire2.exe automatically if the bridge is not already running.",
    )
    parser.add_argument(
        "--stop-on-exit",
        action="store_true",
        help="Stop SlayTheSpire2.exe cleanly when the bot exits.",
    )
    parser.add_argument(
        "--renderer",
        choices=["vulkan", "d3d12", "opengl3"],
        default="vulkan",
        help="Godot renderer when --launch is used (default: vulkan).",
    )
    parser.add_argument(
        "--launch-timeout",
        type=float,
        default=90.0,
        help="Seconds to wait for bridge readiness after launch (default: 90).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=400,
        help="Safety maximum number of bot action steps (default: 400).",
    )
    parser.add_argument(
        "--bridge-url",
        default=None,
        help="Optional bridge URL override (default: from ServerConfig / http://127.0.0.1:15526).",
    )
    parser.add_argument(
        "--keep-run",
        action="store_true",
        help="Keep the unsaved run active on exit instead of abandoning back to main_menu.",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        help="Optional output file path for structured JSON telemetry.",
    )
    parser.add_argument(
        "--use-compact",
        action="store_true",
        help="Render token-efficient compact Markdown state view per step and record compact vs JSON size savings.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log every individual card play and wait step (and print compact Markdown state when --use-compact is set).",
    )
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    sys.exit(asyncio.run(run_bot(args)))


if __name__ == "__main__":
    main()
