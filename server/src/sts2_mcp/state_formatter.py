"""Token-efficient compact Markdown formatter and incremental state diff engine."""

from __future__ import annotations

from collections import Counter
import re
from typing import Any

_WHITESPACE_RE = re.compile(r"\s+")
_CARD_INSTANCE_HASH_RE = re.compile(r"^card_\d+_(.+)$")
_CARD_INDEX_ONLY_RE = re.compile(r"^card_\d+$")


def _short(text: str | None, max_len: int = 90) -> str:
    if not text:
        return ""
    cleaned = _WHITESPACE_RE.sub(" ", str(text)).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _fmt_powers(powers: list[dict[str, Any]] | None) -> str:
    if not powers:
        return ""
    parts = []
    for p in powers:
        name = p.get("name") or p.get("id") or "?"
        amt = p.get("amount")
        parts.append(f"{name} {amt}" if amt is not None else str(name))
    return ", ".join(parts)


def _fmt_legal_action(act: dict[str, Any]) -> str:
    name = str(act.get("action") or "?")
    params = act.get("params") or {}
    if name == "play_card":
        ci = params.get("card_index")
        ti = params.get("target_index")
        return f"play_card({ci}->{ti})" if ti is not None else f"play_card({ci})"
    if name == "use_potion":
        slot = params.get("slot")
        ti = params.get("target_index")
        return f"use_potion({slot}->{ti})" if ti is not None else f"use_potion({slot})"
    if name == "map_move":
        if params.get("cancel_vote") is True:
            return "map_move(cancel_vote=True)"
        if "col" in params and "row" in params:
            return f"map_move({params['col']},{params['row']})"
        if "index" in params:
            return f"map_move({params.get('index')})"
        kv = ",".join(f"{k}={v}" for k, v in params.items())
        return f"map_move({kv})" if kv else "map_move"
    if name == "choose_option":
        idx = params.get("index")
        label = _short(act.get("label"), 28)
        return f"choose_option({idx}:{label})" if label else f"choose_option({idx})"
    if not params:
        return name
    kv = ",".join(f"{k}={v}" for k, v in params.items())
    return f"{name}({kv})"


def _fmt_votes(votes: Any) -> str:
    if not votes:
        return "none"
    if isinstance(votes, dict):
        parts = []
        for k, v in votes.items():
            if isinstance(v, dict) and "col" in v and "row" in v:
                parts.append(f"{k}->({v['col']},{v['row']})")
            else:
                parts.append(f"{k}->{v}")
        return ", ".join(parts)
    if isinstance(votes, list):
        parts = []
        for item in votes:
            if isinstance(item, dict):
                who = (
                    item.get("player_name")
                    if item.get("player_name") is not None
                    else (
                        f"P{item['player_index']}"
                        if item.get("player_index") is not None
                        else item.get("player_id", item.get("net_id"))
                    )
                )
                if "col" in item and "row" in item:
                    target = f"({item['col']},{item['row']})"
                elif isinstance(item.get("coord"), dict):
                    c = item["coord"]
                    target = f"({c.get('col')},{c.get('row')})"
                elif "relic_index" in item or "vote_received" in item:
                    if item.get("vote_received") is False and item.get("relic_index") is None:
                        target = "pending"
                    else:
                        target = f"relic#{item.get('relic_index')}" if item.get("relic_index") is not None else "skip"
                else:
                    target = item.get("option_index", item.get("vote", item.get("choice", item.get("target"))))
                parts.append(f"{who}->{target}" if who is not None else str(target))
            else:
                parts.append(str(item))
        return ", ".join(parts)
    return str(votes)


def _fmt_coop_lobby(lobby: dict[str, Any]) -> list[str]:
    if lobby.get("active") is False:
        return []
    hdr_bits: list[str] = []
    if lobby.get("role"):
        hdr_bits.append(f"role={lobby['role']}")
    if lobby.get("port") is not None:
        hdr_bits.append(f"port={lobby['port']}")
    if lobby.get("host") or lobby.get("address"):
        hdr_bits.append(f"host={lobby.get('host') or lobby.get('address')}")
    if lobby.get("seed"):
        hdr_bits.append(f"seed={lobby['seed']}")
    if lobby.get("ascension") is not None:
        hdr_bits.append(f"A{lobby['ascension']}")
    players = lobby.get("players") or []
    hdr_bits.append(f"players={len(players)}")
    if lobby.get("is_beginning_run") is True:
        hdr_bits.append("starting=true")
    if lobby.get("all_ready") is True:
        hdr_bits.append("all_ready=true")
    elif lobby.get("can_start") is True:
        hdr_bits.append("can_start=true")
    if lobby.get("last_error"):
        hdr_bits.append(f"last_error={_short(str(lobby['last_error']), 80)}")

    out = ["Co-op Lobby: " + " | ".join(hdr_bits)]
    for i, pl in enumerate(players):
        if not isinstance(pl, dict):
            continue
        idx = pl.get("slot_id") if pl.get("slot_id") is not None else pl.get("index", i)
        tag = "*" if pl.get("is_local") else ""
        host_tag = " [HOST]" if pl.get("is_host") else ""
        name = pl.get("name") or pl.get("player_name") or (f"net:{pl['net_id']}" if pl.get("net_id") is not None else f"P{idx}")
        char = pl.get("character_name") or pl.get("character_id") or "?"
        ready_val = pl.get("is_ready") if "is_ready" in pl else pl.get("ready")
        ready_tag = " [READY]" if ready_val else " [NOT_READY]"
        out.append(f"- [{idx}]{tag}{name} ({char}){host_tag}{ready_tag}")
    return out


def _fmt_multiplayer_section(mp: dict[str, Any]) -> str | None:
    bits: list[str] = []
    if mp.get("net_type"):
        bits.append(f"net={mp['net_type']}")
    elif mp.get("role"):
        bits.append(f"role={mp['role']}")

    connected_ids = mp.get("connected_player_ids")
    if isinstance(connected_ids, list):
        bits.append(f"connected=[{','.join(str(x) for x in connected_ids)}]")

    map_votes = mp.get("map_votes")
    if map_votes:
        bits.append(f"map_votes=[{_fmt_votes(map_votes)}]")

    ev_votes = mp.get("shared_event_votes") if mp.get("shared_event_votes") is not None else mp.get("event_votes")
    if ev_votes:
        shared_prefix = "shared_" if mp.get("event_is_shared") else ""
        bits.append(f"{shared_prefix}event_votes=[{_fmt_votes(ev_votes)}]")
    elif mp.get("event_is_shared"):
        bits.append("shared_event=true")

    tr_votes = mp.get("treasure_votes") if mp.get("treasure_votes") is not None else mp.get("relic_votes")
    if tr_votes:
        bits.append(f"treasure_votes=[{_fmt_votes(tr_votes)}]")

    act_votes = mp.get("next_act_votes") if mp.get("next_act_votes") is not None else mp.get("act_votes")
    if act_votes:
        bits.append(f"next_act_votes=[{_fmt_votes(act_votes)}]")

    ready_end = (
        mp.get("combat_ready_to_end_turn")
        if mp.get("combat_ready_to_end_turn") is not None
        else (
            mp.get("ready_to_end_turn")
            if mp.get("ready_to_end_turn") is not None
            else (
                mp.get("players_ready_end_turn")
                if mp.get("players_ready_end_turn") is not None
                else mp.get("ended_turn_players")
            )
        )
    )
    if ready_end:
        if isinstance(ready_end, list):
            formatted_ready = []
            for entry in ready_end:
                if isinstance(entry, dict):
                    p_lbl = f"P{entry['player_index']}" if entry.get("player_index") is not None else str(entry.get("net_id", "?"))
                    formatted_ready.append(f"{p_lbl}:{'END' if entry.get('ended_turn') else 'PLAY'}")
                else:
                    formatted_ready.append(str(entry))
            bits.append("ready_end_turn=[" + ", ".join(formatted_ready) + "]")
        else:
            bits.append(f"ready_end_turn={ready_end}")

    waiting_parts: list[str] = []
    if isinstance(mp.get("waiting_flags"), dict):
        for k, v in mp["waiting_flags"].items():
            if v:
                waiting_parts.append(str(k))
    elif isinstance(mp.get("waiting_flags"), list):
        waiting_parts.extend(str(x) for x in mp["waiting_flags"] if x)
    for w_key in (
        "waiting_for_teammates_end_turn",
        "act_change_waiting",
        "waiting_for_players",
        "waiting_for_teammates",
        "waiting_for_map_votes",
        "waiting_for_end_turn",
        "waiting_for_event",
        "waiting_for_treasure",
        "is_waiting",
    ):
        val = mp.get(w_key)
        if val is True:
            waiting_parts.append(w_key)
        elif isinstance(val, list) and val:
            waiting_parts.append(f"{w_key}=[{','.join(str(x) for x in val)}]")
    if waiting_parts:
        bits.append("waiting=" + ",".join(waiting_parts))

    if not bits:
        return None
    return "Multiplayer: " + " | ".join(bits)


def render_compact_state(
    state: dict[str, Any] | None,
    *,
    state_version: int = 0,
) -> str:
    """Render an STS2 GET /state `data` object into dense, token-efficient Markdown."""
    if not state:
        return f"# STS2 v{state_version} | state=null"

    screen = state.get("screen", "unknown")
    is_idle = bool(state.get("is_idle"))
    run = state.get("run")
    combat = state.get("combat")
    map_data = state.get("map")
    overlay = state.get("overlay")
    coop_lobby = state.get("coop_lobby")
    legal = state.get("legal_actions") or []

    header_parts = [f"# STS2 v{state_version}", f"screen={screen}", f"idle={str(is_idle).lower()}"]
    if run:
        floor = run.get("floor")
        act_name = run.get("act_name") or f"Act {run.get('act_index', 0)}"
        header_parts.append(f"Floor {floor} ({act_name})")
        if run.get("seed"):
            header_parts.append(f"Seed {run['seed']}")
    if state.get("timescale") not in (None, 1.0):
        header_parts.append(f"x{state['timescale']}")

    lines: list[str] = [" | ".join(header_parts)]

    if isinstance(coop_lobby, dict) and coop_lobby:
        lines.extend(_fmt_coop_lobby(coop_lobby))

    if run:
        char_label = run.get("character_name") or run.get("character_id") or "?"
        if combat:
            player = combat.get("player") or {}
            hp = player.get("hp", run.get("hp"))
            max_hp = player.get("max_hp", run.get("max_hp"))
            block = player.get("block", 0)
            energy = player.get("energy", 0)
            max_energy = player.get("max_energy", 0)
            stars = player.get("stars", 0)
            inc = combat.get("incoming_damage", 0)
            p_line = (
                f"Player ({char_label}): HP {hp}/{max_hp} | Block {block} | "
                f"Energy {energy}/{max_energy}"
            )
            if stars:
                p_line += f" | Stars {stars}"
            p_line += f" | Gold {run.get('gold', 0)} | Round {combat.get('round', 1)} | Incoming: {inc}"
            lines.append(p_line)

            orbs = player.get("orbs")
            if orbs and (orbs.get("capacity") or orbs.get("items")):
                orb_items = orbs.get("items") or []
                cap = orbs.get("capacity", len(orb_items))
                orb_strs = [
                    f"[{o.get('index')}] {o.get('name') or o.get('id')} (P:{o.get('passive_value')}/E:{o.get('evoke_value')})"
                    for o in orb_items
                ]
                lines.append(f"Orbs ({len(orb_items)}/{cap}): " + (", ".join(orb_strs) if orb_strs else "empty"))

            allies = combat.get("allies") or []
            if allies:
                ally_strs = [
                    f"[{a.get('index')}] {a.get('name') or a.get('id')} HP {a.get('hp')}/{a.get('max_hp')} Block {a.get('block', 0)}"
                    + (" (pet)" if a.get("is_pet") else "")
                    for a in allies
                ]
                lines.append("Allies: " + "; ".join(ally_strs))

            p_powers = _fmt_powers(player.get("powers"))
            if p_powers:
                lines.append(f"Powers: {p_powers}")
        else:
            lines.append(
                f"Run ({char_label}): HP {run.get('hp')}/{run.get('max_hp')} | "
                f"Gold {run.get('gold', 0)} | Deck {run.get('deck_count', 0)} | Room {run.get('room_type', '?')}"
            )

        if run.get("is_multiplayer") and run.get("players"):
            co_parts = []
            for pl in run["players"]:
                tag = "*" if pl.get("is_local") else ""
                blk = f" Block {pl['block']}" if pl.get("block") is not None else ""
                dead = " [DEAD]" if pl.get("is_alive") is False else ""
                et = " [END]" if pl.get("ended_turn") else ""
                co_parts.append(
                    f"[{pl.get('index')}]{tag}{pl.get('character_name') or pl.get('character_id')} "
                    f"HP {pl.get('hp')}/{pl.get('max_hp')}{blk} G{pl.get('gold', 0)}{dead}{et}"
                )
            lines.append("Co-op Players: " + "; ".join(co_parts))

        mp_section = run.get("multiplayer")
        if isinstance(mp_section, dict) and mp_section:
            mp_line = _fmt_multiplayer_section(mp_section)
            if mp_line:
                lines.append(mp_line)

        relics = run.get("relics") or []
        if relics:
            r_strs = []
            for r in relics:
                label = r.get("name") or r.get("id") or "?"
                cnt = r.get("counter")
                if cnt is not None:
                    label += f"({cnt})"
                if r.get("is_used_up"):
                    label += "[used]"
                r_strs.append(label)
            lines.append("Relics: " + ", ".join(r_strs))

    if combat:
        hand = combat.get("hand") or []
        if hand:
            lines.append("Hand:")
            for c in hand:
                cost = "X" if c.get("cost_x") else str(c.get("cost", "?"))
                cost_str = f"{cost}E"
                if c.get("star_cost"):
                    cost_str += f"+{c['star_cost']}S"
                play_flag = "PLAYABLE" if c.get("playable") else f"UNPLAYABLE:{c.get('unplayable_reason') or '?'}"
                kws = c.get("keywords") or []
                kw_str = f" {{{','.join(kws)}}}" if kws else ""
                ench = c.get("enchantment")
                ench_str = f" [Ench:{ench.get('name') or ench.get('id')}]" if ench else ""
                aff = c.get("affliction")
                aff_str = f" [Affl:{aff.get('name') or aff.get('id')}]" if aff else ""
                desc = _short(c.get("description"), 64)
                desc_str = f" — {desc}" if desc else ""
                lines.append(
                    f"- [{c.get('index')}] {c.get('name') or c.get('id')} "
                    f"({cost_str}, {c.get('type', '?')}, {c.get('target_type', '?')}) "
                    f"[{play_flag}]{kw_str}{ench_str}{aff_str}{desc_str}"
                )
        else:
            lines.append("Hand: (empty)")

        enemies = combat.get("enemies") or []
        if enemies:
            lines.append("Enemies:")
            for e in enemies:
                alive = "" if e.get("is_alive", True) else " [DEAD]"
                intent = e.get("intent") or {}
                intent_label = intent.get("label") or intent.get("type") or "?"
                ep = _fmt_powers(e.get("powers"))
                ep_str = f" | Powers: {ep}" if ep else ""
                lines.append(
                    f"- [{e.get('index')}] {e.get('name') or e.get('id')} "
                    f"HP {e.get('hp')}/{e.get('max_hp')} Block {e.get('block', 0)}{alive} "
                    f"| Intent: {intent_label}{ep_str}"
                )

        piles = combat.get("piles") or {}
        pile_line = (
            f"Piles: draw={piles.get('draw_count', 0)} "
            f"discard={piles.get('discard_count', 0)} "
            f"exhaust={piles.get('exhaust_count', 0)}"
        )
        potions = (run or {}).get("potions") or []
        if potions:
            pot_strs = [
                f"[{p.get('slot')}] {p.get('name') or p.get('id')} ({p.get('target_type', '?')})"
                for p in potions
            ]
            pile_line += " | Potions: " + ", ".join(pot_strs)
        lines.append(pile_line)
    elif run and run.get("potions"):
        pot_strs = [f"[{p.get('slot')}] {p.get('name') or p.get('id')}" for p in run["potions"]]
        lines.append("Potions: " + ", ".join(pot_strs))

    if map_data:
        cur = map_data.get("current_coord")
        avail = map_data.get("available_nodes") or []
        avail_strs = [
            f"[{n.get('index')}] {n.get('type', '?')}({n.get('col')},{n.get('row')})"
            for n in avail
        ]
        cur_str = f"({cur.get('col')},{cur.get('row')})" if isinstance(cur, dict) else "start"
        lines.append(f"Map: coord={cur_str} open={map_data.get('is_open', screen == 'map')} | Next: " + (", ".join(avail_strs) if avail_strs else "none"))

    if overlay and overlay.get("type") not in (None, "none"):
        ov_hdr = f"Overlay: {overlay.get('type')}"
        if overlay.get("title"):
            ov_hdr += f" — {overlay['title']}"
        if overlay.get("prompt"):
            ov_hdr += f" ({_short(overlay['prompt'], 60)})"
        sel_bits = []
        if overlay.get("min_select") is not None or overlay.get("max_select") is not None:
            sel_bits.append(f"select {overlay.get('min_select')}..{overlay.get('max_select')}")
        if overlay.get("selected_indices"):
            sel_bits.append(f"selected={overlay['selected_indices']}")
        if overlay.get("require_confirmation"):
            sel_bits.append("require_confirmation")
        if overlay.get("can_cancel"):
            sel_bits.append("can_cancel")
        if overlay.get("can_skip"):
            sel_bits.append("can_skip")
        if overlay.get("can_proceed"):
            sel_bits.append("can_proceed")
        if sel_bits:
            ov_hdr += " [" + ", ".join(sel_bits) + "]"
        lines.append(ov_hdr)

        for opt in overlay.get("options") or []:
            cost_part = f" ({opt['cost']}g)" if opt.get("cost") is not None else ""
            dis_part = " [DISABLED]" if opt.get("enabled") is False else ""
            desc_part = f" — {_short(opt.get('description'), 50)}" if opt.get("description") else ""
            lines.append(
                f"- [{opt.get('index')}] {opt.get('label') or opt.get('id')} "
                f"<{opt.get('kind', 'option')}>{cost_part}{dis_part}{desc_part}"
            )

        alts = overlay.get("alternatives") or []
        if alts:
            alt_strs = [f"[{a.get('option_index', a.get('index'))}] {a.get('label') or a.get('id')}" for a in alts]
            lines.append("Alternatives: " + ", ".join(alt_strs))

    if legal:
        shown = [_fmt_legal_action(a) for a in legal[:20]]
        suffix = f" (+{len(legal) - 20} more)" if len(legal) > 20 else ""
        lines.append("Legal Actions: " + ", ".join(shown) + suffix)
    else:
        lines.append("Legal Actions: none")

    return "\n".join(lines)


def _index_powers(powers: list[dict[str, Any]] | None) -> dict[str, tuple[str, Any]]:
    out: dict[str, tuple[str, Any]] = {}
    for p in powers or []:
        pid = str(p.get("id") or p.get("name") or "")
        if pid:
            out[pid] = (str(p.get("name") or pid), p.get("amount"))
    return out


def _diff_powers(
    owner: str,
    prev_powers: list[dict[str, Any]] | None,
    curr_powers: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    prev_map = _index_powers(prev_powers)
    curr_map = _index_powers(curr_powers)
    changed: list[dict[str, Any]] = []
    for pid in sorted(set(prev_map) | set(curr_map)):
        in_prev = pid in prev_map
        in_curr = pid in curr_map
        p_name, p_amt = prev_map.get(pid, ("", None))
        c_name, c_amt = curr_map.get(pid, (p_name, None))
        if in_prev != in_curr or p_amt != c_amt:
            entry: dict[str, Any] = {
                "owner": owner,
                "id": pid,
                "name": c_name or p_name,
                "prev_amount": p_amt,
                "amount": c_amt,
            }
            if not in_prev:
                entry["change"] = "added"
            elif not in_curr:
                entry["change"] = "removed"
            changed.append(entry)
    return changed


def _card_identity_key(card: dict[str, Any]) -> tuple[str, str]:
    """Normalize bridge instance_id `card_<idx>_<hash>` -> `(<hash>, <id>)` so index shifts don't churn diffs."""
    cid = str(card.get("id") or "")
    raw_inst = str(card.get("instance_id") or "")
    m = _CARD_INSTANCE_HASH_RE.match(raw_inst)
    if m:
        return (m.group(1), cid)
    if raw_inst and not _CARD_INDEX_ONLY_RE.match(raw_inst):
        return (raw_inst, cid)
    return ("", cid)


def _overlay_type(state: dict[str, Any]) -> str:
    ov = state.get("overlay")
    if not isinstance(ov, dict):
        return "none"
    t = ov.get("type")
    return str(t) if t not in (None, "") else "none"


def compute_state_diff(
    prev_state: dict[str, Any] | None,
    curr_state: dict[str, Any] | None,
    *,
    from_version: int = 0,
    to_version: int = 0,
) -> dict[str, Any]:
    """Compute a concise incremental delta between two GET /state payloads."""
    if not curr_state:
        return {
            "full_refresh": True,
            "reason": "empty_current_state",
            "from_version": from_version,
            "to_version": to_version,
        }
    if not prev_state:
        return {
            "full_refresh": True,
            "reason": "no_baseline",
            "from_version": from_version,
            "to_version": to_version,
            "screen": curr_state.get("screen"),
        }

    prev_screen = prev_state.get("screen")
    curr_screen = curr_state.get("screen")
    if prev_screen != curr_screen:
        return {
            "full_refresh": True,
            "reason": "screen_changed",
            "from_version": from_version,
            "to_version": to_version,
            "prev_screen": prev_screen,
            "screen": curr_screen,
            "screen_changed": True,
        }

    if bool(prev_state.get("in_combat")) != bool(curr_state.get("in_combat")):
        return {
            "full_refresh": True,
            "reason": "combat_state_changed",
            "from_version": from_version,
            "to_version": to_version,
            "screen": curr_screen,
            "screen_changed": False,
        }

    prev_run = prev_state.get("run") or {}
    curr_run = curr_state.get("run") or {}
    if prev_run.get("floor") != curr_run.get("floor"):
        return {
            "full_refresh": True,
            "reason": "floor_changed",
            "from_version": from_version,
            "to_version": to_version,
            "prev_floor": prev_run.get("floor"),
            "floor": curr_run.get("floor"),
            "screen": curr_screen,
            "screen_changed": False,
        }

    if prev_run.get("act_index") != curr_run.get("act_index"):
        return {
            "full_refresh": True,
            "reason": "act_changed",
            "from_version": from_version,
            "to_version": to_version,
            "prev_act_index": prev_run.get("act_index"),
            "act_index": curr_run.get("act_index"),
            "screen": curr_screen,
            "screen_changed": False,
        }

    prev_ov_type = _overlay_type(prev_state)
    curr_ov_type = _overlay_type(curr_state)
    if prev_ov_type != curr_ov_type:
        return {
            "full_refresh": True,
            "reason": "overlay_type_changed",
            "from_version": from_version,
            "to_version": to_version,
            "prev_overlay_type": prev_ov_type,
            "overlay_type": curr_ov_type,
            "screen": curr_screen,
            "screen_changed": False,
        }

    prev_combat = prev_state.get("combat") or {}
    curr_combat = curr_state.get("combat") or {}
    prev_player = prev_combat.get("player") or {}
    curr_player = curr_combat.get("player") or {}

    def _delta(curr_val: Any, prev_val: Any) -> int:
        if isinstance(curr_val, (int, float)) and isinstance(prev_val, (int, float)):
            return int(curr_val - prev_val)
        return 0

    prev_hp = prev_player.get("hp", prev_run.get("hp"))
    curr_hp = curr_player.get("hp", curr_run.get("hp"))

    diff: dict[str, Any] = {
        "full_refresh": False,
        "from_version": from_version,
        "to_version": to_version,
        "screen": curr_screen,
        "screen_changed": False,
        "is_idle": curr_state.get("is_idle"),
        "hp_delta": _delta(curr_hp, prev_hp),
        "max_hp_delta": _delta(curr_player.get("max_hp", curr_run.get("max_hp")), prev_player.get("max_hp", prev_run.get("max_hp"))),
        "block_delta": _delta(curr_player.get("block"), prev_player.get("block")),
        "energy_delta": _delta(curr_player.get("energy"), prev_player.get("energy")),
        "stars_delta": _delta(curr_player.get("stars"), prev_player.get("stars")),
        "gold_delta": _delta(curr_run.get("gold"), prev_run.get("gold")),
        "incoming_damage_delta": _delta(curr_combat.get("incoming_damage"), prev_combat.get("incoming_damage")),
        "round_delta": _delta(curr_combat.get("round"), prev_combat.get("round")),
    }

    # Hand changes (normalized hash+id multiset so index shifts don't churn hand_added/hand_removed)
    prev_hand = prev_combat.get("hand") or []
    curr_hand = curr_combat.get("hand") or []
    prev_counts = Counter(_card_identity_key(c) for c in prev_hand)
    curr_counts = Counter(_card_identity_key(c) for c in curr_hand)

    remaining_prev = Counter(prev_counts)
    hand_added: list[dict[str, Any]] = []
    for c in curr_hand:
        key = _card_identity_key(c)
        if remaining_prev[key] > 0:
            remaining_prev[key] -= 1
        else:
            hand_added.append(
                {
                    "index": c.get("index"),
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "cost": c.get("cost"),
                    "playable": c.get("playable"),
                }
            )

    remaining_curr = Counter(curr_counts)
    hand_removed: list[dict[str, Any]] = []
    for c in prev_hand:
        key = _card_identity_key(c)
        if remaining_curr[key] > 0:
            remaining_curr[key] -= 1
        else:
            hand_removed.append({"id": c.get("id"), "name": c.get("name")})

    diff["hand_added"] = hand_added
    diff["hand_removed"] = hand_removed

    # Enemy deltas
    prev_enemies = {
        (int(e["index"]) if e.get("index") is not None else i): e
        for i, e in enumerate(prev_combat.get("enemies") or [])
    }
    curr_enemies: dict[int, dict[str, Any]] = {}
    enemy_deltas: list[dict[str, Any]] = []
    for i, e in enumerate(curr_combat.get("enemies") or []):
        idx = int(e["index"]) if e.get("index") is not None else i
        curr_enemies[idx] = e
        pe = prev_enemies.get(idx)
        hp_d = _delta(e.get("hp"), pe.get("hp")) if pe else 0
        blk_d = _delta(e.get("block"), pe.get("block")) if pe else 0
        alive_chg = (pe is None) or (pe.get("is_alive") != e.get("is_alive"))
        intent_chg = (pe is None) or ((pe.get("intent") or {}).get("label") != (e.get("intent") or {}).get("label"))
        if pe is None or hp_d != 0 or blk_d != 0 or alive_chg or intent_chg:
            enemy_deltas.append(
                {
                    "index": idx,
                    "id": e.get("id"),
                    "name": e.get("name"),
                    "hp": e.get("hp"),
                    "max_hp": e.get("max_hp"),
                    "hp_delta": hp_d,
                    "block": e.get("block", 0),
                    "block_delta": blk_d,
                    "is_alive": e.get("is_alive", True),
                    "intent": (e.get("intent") or {}).get("label"),
                }
            )
    diff["enemy_deltas"] = enemy_deltas

    # Powers changes (player + all enemies, including stackless add/remove)
    powers_changed: list[dict[str, Any]] = []
    powers_changed.extend(_diff_powers("player", prev_player.get("powers"), curr_player.get("powers")))
    for idx in sorted(set(prev_enemies) | set(curr_enemies)):
        pe = prev_enemies.get(idx)
        ce = curr_enemies.get(idx)
        powers_changed.extend(
            _diff_powers(
                f"enemy:{idx}",
                pe.get("powers") if pe else None,
                ce.get("powers") if ce else None,
            )
        )
    diff["powers_changed"] = powers_changed

    # Pile count changes in combat
    prev_piles = prev_combat.get("piles") or {}
    curr_piles = curr_combat.get("piles") or {}
    prev_pile_summary = {
        "draw_count": prev_piles.get("draw_count", 0),
        "discard_count": prev_piles.get("discard_count", 0),
        "exhaust_count": prev_piles.get("exhaust_count", 0),
    }
    curr_pile_summary = {
        "draw_count": curr_piles.get("draw_count", 0),
        "discard_count": curr_piles.get("discard_count", 0),
        "exhaust_count": curr_piles.get("exhaust_count", 0),
    }
    if curr_combat and curr_pile_summary != prev_pile_summary:
        diff["piles"] = curr_pile_summary

    # Relics, potions, orbs, allies, overlay
    prev_relics = {str(r.get("id")) for r in (prev_run.get("relics") or [])}
    diff["relics_added"] = [
        {"id": r.get("id"), "name": r.get("name")}
        for r in (curr_run.get("relics") or [])
        if str(r.get("id")) not in prev_relics
    ]
    curr_potions = curr_run.get("potions") or []
    potions_changed = (prev_run.get("potions") or []) != curr_potions
    diff["potions_changed"] = potions_changed
    if potions_changed:
        diff["potions"] = curr_potions

    curr_orbs = curr_player.get("orbs") or None
    orbs_changed = (prev_player.get("orbs") or None) != curr_orbs
    diff["orbs_changed"] = orbs_changed
    if orbs_changed:
        diff["orbs"] = curr_orbs

    curr_allies = curr_combat.get("allies") or []
    allies_changed = (prev_combat.get("allies") or []) != curr_allies
    diff["allies_changed"] = allies_changed
    if allies_changed:
        diff["allies"] = curr_allies
    overlay_changed = (prev_state.get("overlay") or None) != (curr_state.get("overlay") or None)
    diff["overlay_changed"] = overlay_changed
    if overlay_changed:
        curr_ov = curr_state.get("overlay")
        if isinstance(curr_ov, dict):
            diff["overlay"] = {
                "type": curr_ov.get("type"),
                "title": curr_ov.get("title"),
                "selected_indices": curr_ov.get("selected_indices"),
                "can_cancel": curr_ov.get("can_cancel"),
                "can_skip": curr_ov.get("can_skip"),
                "can_proceed": curr_ov.get("can_proceed"),
                "options": [
                    {
                        "index": o.get("index"),
                        "id": o.get("id"),
                        "label": o.get("label"),
                        "cost": o.get("cost"),
                        "enabled": o.get("enabled"),
                    }
                    for o in (curr_ov.get("options") or [])
                ],
            }
        else:
            diff["overlay"] = None
    diff["legal_actions_count"] = len(curr_state.get("legal_actions") or [])

    # Co-op lobby changes (v1.3)
    prev_lobby = prev_state.get("coop_lobby")
    curr_lobby = curr_state.get("coop_lobby")
    if prev_lobby != curr_lobby:
        prev_l_players = {
            str(p.get("net_id") or p.get("id") or p.get("index", i)): p
            for i, p in enumerate((prev_lobby or {}).get("players") or [])
            if isinstance(p, dict)
        }
        curr_l_players = {
            str(p.get("net_id") or p.get("id") or p.get("index", i)): p
            for i, p in enumerate((curr_lobby or {}).get("players") or [])
            if isinstance(p, dict)
        }
        ready_changes: list[dict[str, Any]] = []
        for key, cp in curr_l_players.items():
            pp = prev_l_players.get(key)
            c_ready = bool(cp.get("is_ready") if "is_ready" in cp else cp.get("ready"))
            p_ready = bool(pp.get("is_ready") if "is_ready" in pp else pp.get("ready")) if pp else None
            if pp is None or c_ready != p_ready:
                ready_changes.append(
                    {
                        "player": cp.get("name") or cp.get("player_name") or key,
                        "character": cp.get("character_name") or cp.get("character_id"),
                        "prev_ready": p_ready,
                        "is_ready": c_ready,
                    }
                )
        prev_last_err = (prev_lobby or {}).get("last_error") if isinstance(prev_lobby, dict) else None
        curr_last_err = (curr_lobby or {}).get("last_error") if isinstance(curr_lobby, dict) else None
        lobby_delta: dict[str, Any] = {
            "prev_player_count": len(prev_l_players),
            "player_count": len(curr_l_players),
            "ready_changes": ready_changes,
            "coop_lobby": curr_lobby,
        }
        if prev_last_err != curr_last_err or curr_last_err is not None:
            lobby_delta["prev_last_error"] = prev_last_err
            lobby_delta["last_error"] = curr_last_err
        diff["coop_lobby_changed"] = True
        diff["coop_lobby_delta"] = lobby_delta

    # In-run multiplayer vote / ready / waiting / teammate deltas (v1.3)
    prev_mp = prev_run.get("multiplayer")
    curr_mp = curr_run.get("multiplayer")
    prev_players_by_idx = {
        int(p.get("index", i)): p
        for i, p in enumerate(prev_run.get("players") or [])
        if isinstance(p, dict)
    }
    is_multiplayer = bool(curr_run.get("is_multiplayer")) or len(curr_run.get("players") or []) > 1
    ended_turn_changes: list[dict[str, Any]] = []
    teammate_deltas: list[dict[str, Any]] = []
    for i, cp in enumerate(curr_run.get("players") or []):
        if not isinstance(cp, dict):
            continue
        p_idx = int(cp.get("index", i))
        pp = prev_players_by_idx.get(p_idx)
        if pp is not None and bool(pp.get("ended_turn")) != bool(cp.get("ended_turn")):
            ended_turn_changes.append(
                {
                    "index": p_idx,
                    "character": cp.get("character_name") or cp.get("character_id"),
                    "is_local": bool(cp.get("is_local")),
                    "prev_ended_turn": bool(pp.get("ended_turn")),
                    "ended_turn": bool(cp.get("ended_turn")),
                }
            )
        if is_multiplayer and not bool(cp.get("is_local")):
            hp_d = _delta(cp.get("hp"), pp.get("hp")) if pp is not None else 0
            max_hp_d = _delta(cp.get("max_hp"), pp.get("max_hp")) if pp is not None else 0
            blk_d = _delta(cp.get("block"), pp.get("block")) if pp is not None else 0
            gold_d = _delta(cp.get("gold"), pp.get("gold")) if pp is not None else 0
            alive_chg = (pp is None) or (pp.get("is_alive") != cp.get("is_alive"))
            if pp is None or hp_d != 0 or max_hp_d != 0 or blk_d != 0 or gold_d != 0 or alive_chg:
                teammate_deltas.append(
                    {
                        "index": p_idx,
                        "net_id": cp.get("net_id"),
                        "character": cp.get("character_name") or cp.get("character_id"),
                        "hp": cp.get("hp"),
                        "max_hp": cp.get("max_hp"),
                        "hp_delta": hp_d,
                        "max_hp_delta": max_hp_d,
                        "block": cp.get("block"),
                        "block_delta": blk_d,
                        "gold": cp.get("gold"),
                        "gold_delta": gold_d,
                        "is_alive": cp.get("is_alive", True),
                        "ended_turn": bool(cp.get("ended_turn")),
                    }
                )

    if prev_mp != curr_mp or ended_turn_changes or teammate_deltas:
        p_mp = prev_mp if isinstance(prev_mp, dict) else {}
        c_mp = curr_mp if isinstance(curr_mp, dict) else {}
        mp_delta: dict[str, Any] = {}
        for field_key in (
            "connected_player_ids",
            "map_votes",
            "event_is_shared",
            "shared_event_votes",
            "event_votes",
            "treasure_votes",
            "relic_votes",
            "next_act_votes",
            "act_votes",
            "act_change_waiting",
            "combat_ready_to_end_turn",
            "ready_to_end_turn",
            "players_ready_end_turn",
            "ended_turn_players",
            "waiting_for_teammates_end_turn",
            "waiting_flags",
            "waiting_for_players",
            "waiting_for_teammates",
            "waiting_for_map_votes",
            "waiting_for_end_turn",
            "is_waiting",
        ):
            if p_mp.get(field_key) != c_mp.get(field_key):
                mp_delta[field_key] = c_mp.get(field_key)
        if ended_turn_changes:
            mp_delta["players_ended_turn_changed"] = ended_turn_changes
        if teammate_deltas:
            mp_delta["teammate_deltas"] = teammate_deltas
            diff["teammate_deltas"] = teammate_deltas
        diff["multiplayer_changed"] = True
        diff["multiplayer_delta"] = mp_delta

    return diff


# Backwards/forwards alias
format_compact_state = render_compact_state
