"""Declarative Mod/Card Behavior Assertion Engine for Slay the Spire 2 (v0.4.0 / Protocol v1.3).

Loads JSON (natively) or YAML (when optional `pyyaml` is installed) scenario suites,
sets up isolated unsaved runs/encounters (`should_save=False`), executes action steps
with smart `card_id` / `potion_id` resolution, captures before/after `/state`, `/events`,
`/logs`, and `/perf` telemetry, and evaluates rich declarative assertions.
"""

from __future__ import annotations

import copy
import inspect
import json
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .bridge_client import BridgeClient

ProgressCallback = Callable[[int, int, str], Awaitable[None] | None]

_CAMEL_BOUNDARY_1 = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")


def _numeric_assertion_keys(fields: tuple[str, ...]) -> frozenset[str]:
    out: set[str] = set()
    for field in fields:
        out.update(
            {
                field,
                f"{field}_gte",
                f"{field}_lte",
                f"{field}_delta",
                f"{field}_delta_gte",
                f"{field}_delta_lte",
            }
        )
    return frozenset(out)


_VALID_ASSERT_TOP_KEYS = frozenset(
    {
        "screen",
        "player",
        "enemies",
        "combat",
        "events_contain",
        "events_order",
        "zero_errors",
        "max_orphan_delta",
    }
)
_VALID_PLAYER_ASSERT_KEYS = _numeric_assertion_keys(
    (
        "hp",
        "block",
        "energy",
        "gold",
        "stars",
        "hand_count",
        "draw_pile_count",
        "discard_pile_count",
        "exhaust_pile_count",
        "orbs_count",
    )
) | frozenset({"hand_contains", "hand_not_contains", "orbs_contains", "has_power", "lacks_power"})
_VALID_ENEMY_ASSERT_KEYS = _numeric_assertion_keys(("hp", "block")) | frozenset(
    {"index", "id", "alive", "has_power", "lacks_power"}
)
_VALID_COMBAT_ASSERT_KEYS = _numeric_assertion_keys(("round", "incoming_damage")) | frozenset({"over", "side"})
_VALID_EVENT_RULE_KEYS = frozenset(
    {"kind", "min_count", "max_count", "details_contains", "summary_contains", "actor_contains"}
)
_VALID_HAS_POWER_KEYS = frozenset({"id", "power_id", "amount", "min_amount", "max_amount"})
_VALID_LACKS_POWER_KEYS = frozenset({"id", "power_id"})


def _validate_power_rule_list(items: Any, *, valid_keys: frozenset[str], context: str) -> None:
    if items is None:
        return
    if not isinstance(items, list):
        raise ValueError(f"{context} must be a list.")
    for idx, item in enumerate(items):
        if isinstance(item, dict):
            unknown = sorted(set(item.keys()) - valid_keys)
            if unknown:
                raise ValueError(
                    f"Unknown assertion key(s) in {context}[{idx}]: {', '.join(unknown)}. "
                    f"Allowed keys: {', '.join(sorted(valid_keys))}."
                )


def validate_assertion_spec(spec: dict[str, Any] | None, *, context: str = "assert") -> None:
    """Validate that a declarative assertion specification contains only supported keys."""
    if spec is None:
        return
    if not isinstance(spec, dict):
        raise ValueError(f"{context} must be a JSON/YAML object.")

    unknown_top = sorted(set(spec.keys()) - _VALID_ASSERT_TOP_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unknown assertion key(s) in {context}: {', '.join(unknown_top)}. "
            f"Allowed keys: {', '.join(sorted(_VALID_ASSERT_TOP_KEYS))}."
        )

    p_spec = spec.get("player")
    if p_spec is not None:
        if not isinstance(p_spec, dict):
            raise ValueError(f"{context}.player must be an object.")
        unknown_p = sorted(set(p_spec.keys()) - _VALID_PLAYER_ASSERT_KEYS)
        if unknown_p:
            raise ValueError(
                f"Unknown assertion key(s) in {context}.player: {', '.join(unknown_p)}. "
                f"Allowed keys: {', '.join(sorted(_VALID_PLAYER_ASSERT_KEYS))}."
            )
        _validate_power_rule_list(
            p_spec.get("has_power"), valid_keys=_VALID_HAS_POWER_KEYS, context=f"{context}.player.has_power"
        )
        _validate_power_rule_list(
            p_spec.get("lacks_power"), valid_keys=_VALID_LACKS_POWER_KEYS, context=f"{context}.player.lacks_power"
        )

    e_list = spec.get("enemies")
    if e_list is not None:
        if not isinstance(e_list, list):
            raise ValueError(f"{context}.enemies must be a list.")
        for idx, e_spec in enumerate(e_list):
            if not isinstance(e_spec, dict):
                raise ValueError(f"{context}.enemies[{idx}] must be an object.")
            unknown_e = sorted(set(e_spec.keys()) - _VALID_ENEMY_ASSERT_KEYS)
            if unknown_e:
                raise ValueError(
                    f"Unknown assertion key(s) in {context}.enemies[{idx}]: {', '.join(unknown_e)}. "
                    f"Allowed keys: {', '.join(sorted(_VALID_ENEMY_ASSERT_KEYS))}."
                )
            _validate_power_rule_list(
                e_spec.get("has_power"), valid_keys=_VALID_HAS_POWER_KEYS, context=f"{context}.enemies[{idx}].has_power"
            )
            _validate_power_rule_list(
                e_spec.get("lacks_power"),
                valid_keys=_VALID_LACKS_POWER_KEYS,
                context=f"{context}.enemies[{idx}].lacks_power",
            )

    c_spec = spec.get("combat")
    if c_spec is not None:
        if not isinstance(c_spec, dict):
            raise ValueError(f"{context}.combat must be an object.")
        unknown_c = sorted(set(c_spec.keys()) - _VALID_COMBAT_ASSERT_KEYS)
        if unknown_c:
            raise ValueError(
                f"Unknown assertion key(s) in {context}.combat: {', '.join(unknown_c)}. "
                f"Allowed keys: {', '.join(sorted(_VALID_COMBAT_ASSERT_KEYS))}."
            )

    ev_list = spec.get("events_contain")
    if ev_list is not None:
        if not isinstance(ev_list, list):
            raise ValueError(f"{context}.events_contain must be a list.")
        for idx, ev_rule in enumerate(ev_list):
            if isinstance(ev_rule, dict):
                unknown_ev = sorted(set(ev_rule.keys()) - _VALID_EVENT_RULE_KEYS)
                if unknown_ev:
                    raise ValueError(
                        f"Unknown assertion key(s) in {context}.events_contain[{idx}]: {', '.join(unknown_ev)}. "
                        f"Allowed keys: {', '.join(sorted(_VALID_EVENT_RULE_KEYS))}."
                    )


def normalize_event_kind(kind: str | None) -> str:
    """Normalize event kind names so both `DamageReceivedEntry` and `damage_received` match."""
    raw = str(kind or "").strip()
    if not raw:
        return ""
    if raw.lower().endswith("entry") and len(raw) > 5 and not raw.lower().endswith("_entry"):
        raw = raw[:-5]
    step1 = _CAMEL_BOUNDARY_1.sub("_", raw)
    step2 = _CAMEL_BOUNDARY_2.sub("_", step1)
    return step2.lower().replace("-", "_").replace(" ", "_")


def id_matches(candidate: str | None, expected: str | None) -> bool:
    """Case-insensitive exact, namespace-boundary (`.`/`-`), or STS2 `_power`/`_orb` suffix match."""
    cand = str(candidate or "").strip().lower()
    targ = str(expected or "").strip().lower()
    if not cand or not targ:
        return False

    def _variants(val: str) -> set[str]:
        out = {val}
        for suffix in ("_power", "_orb"):
            if val.endswith(suffix) and len(val) > len(suffix):
                out.add(val[: -len(suffix)])
        return out

    for c in _variants(cand):
        for t in _variants(targ):
            if c == t or c.endswith("." + t) or c.endswith("-" + t) or t.endswith("." + c) or t.endswith("-" + c):
                return True
    return False


def load_scenario_suite(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    """Load and validate a declarative scenario suite from a JSON/YAML file or inline dict."""
    if isinstance(source, dict):
        data = copy.deepcopy(source)
    else:
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(f"Scenario file not found: {path}")

        suffix = path.suffix.lower()
        raw_text = path.read_text(encoding="utf-8-sig")

        if suffix in {".yaml", ".yml"}:
            try:
                import yaml  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "YAML scenario files require PyYAML. Install it with: "
                    "`pip install pyyaml` or `pip install 'sts2-mcp[yaml]'`."
                ) from exc
            try:
                data = yaml.safe_load(raw_text)
            except Exception as exc:
                raise ValueError(f"Invalid YAML in scenario file {path}: {exc}") from exc
        else:
            try:
                data = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in scenario file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Scenario suite must be a JSON/YAML object at top level.")

    cases = data.get("cases")
    if not isinstance(cases, list) or len(cases) == 0:
        raise ValueError("Scenario suite must define a non-empty 'cases' array.")

    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"Scenario case at index {idx} must be an object.")
        case_name = str(case.get("name") or "").strip()
        if not case_name:
            raise ValueError(f"Scenario case at index {idx} is missing a non-empty 'name'.")
        if "assert" in case and case["assert"] is not None:
            validate_assertion_spec(case["assert"], context=f"case '{case_name}'.assert")

    return data


def find_hand_card_index(state: dict[str, Any] | None, card_ref: str) -> int | None:
    """Locate a card's hand index by `id` (with/without `CARD.` prefix) or `name`/`title`."""
    hand = ((state or {}).get("combat") or {}).get("hand") or []
    if not hand or not str(card_ref or "").strip():
        return None

    target = str(card_ref).strip()
    target_lower = target.lower()

    def _entry_index(pos: int, card: dict[str, Any]) -> int:
        raw_idx = card.get("index")
        return int(raw_idx) if raw_idx is not None else pos

    # Reverse search prefers most recently spawned cards (spawn_card appends to hand)
    indexed = list(enumerate(hand))

    # 1. Playable card matching id
    for pos, card in reversed(indexed):
        if card.get("playable", True) and id_matches(card.get("id"), target):
            return _entry_index(pos, card)

    # 2. Any card matching id
    for pos, card in reversed(indexed):
        if id_matches(card.get("id"), target):
            return _entry_index(pos, card)

    # 3. Playable card matching title/name
    for pos, card in reversed(indexed):
        label = str(card.get("title") or card.get("name") or "").strip().lower()
        if card.get("playable", True) and label and label == target_lower:
            return _entry_index(pos, card)

    # 4. Any card matching title/name
    for pos, card in reversed(indexed):
        label = str(card.get("title") or card.get("name") or "").strip().lower()
        if label and label == target_lower:
            return _entry_index(pos, card)

    return None


def find_potion_slot(state: dict[str, Any] | None, potion_ref: str) -> int | None:
    """Locate a potion's 0-based belt slot by `id` (with/without `POTION.` prefix) or `name`/`title`."""
    potions = ((state or {}).get("run") or {}).get("potions") or []
    if not potions or not str(potion_ref or "").strip():
        return None

    target = str(potion_ref).strip()
    target_lower = target.lower()

    for idx, pot in enumerate(potions):
        if id_matches(pot.get("id"), target):
            return int(pot["slot"]) if pot.get("slot") is not None else idx

    for idx, pot in enumerate(potions):
        label = str(pot.get("title") or pot.get("name") or "").strip().lower()
        if label and label == target_lower:
            return int(pot["slot"]) if pot.get("slot") is not None else idx

    return None


def _record(path: str, passed: bool, expected: Any, actual: Any, message: str) -> dict[str, Any]:
    return {
        "path": path,
        "passed": bool(passed),
        "expected": expected,
        "actual": actual,
        "message": message,
    }


def _to_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _eval_numeric_checks(
    out: list[dict[str, Any]],
    prefix: str,
    spec: dict[str, Any],
    field: str,
    before_val: Any,
    after_val: Any,
) -> None:
    b_num = _to_number(before_val)
    a_num = _to_number(after_val)
    delta = (a_num - b_num) if (a_num is not None and b_num is not None) else None

    exact = spec.get(field)
    if exact is not None:
        ok = a_num is not None and a_num == exact
        out.append(
            _record(
                f"{prefix}.{field}",
                ok,
                exact,
                a_num,
                f"{prefix}.{field}: expected {exact}, got {a_num}",
            )
        )

    gte = spec.get(f"{field}_gte")
    if gte is not None:
        ok = a_num is not None and a_num >= gte
        out.append(
            _record(
                f"{prefix}.{field}_gte",
                ok,
                f">= {gte}",
                a_num,
                f"{prefix}.{field}: expected >= {gte}, got {a_num}",
            )
        )

    lte = spec.get(f"{field}_lte")
    if lte is not None:
        ok = a_num is not None and a_num <= lte
        out.append(
            _record(
                f"{prefix}.{field}_lte",
                ok,
                f"<= {lte}",
                a_num,
                f"{prefix}.{field}: expected <= {lte}, got {a_num}",
            )
        )

    d_exact = spec.get(f"{field}_delta")
    if d_exact is not None:
        ok = delta is not None and delta == d_exact
        out.append(
            _record(
                f"{prefix}.{field}_delta",
                ok,
                d_exact,
                delta,
                f"{prefix}.{field}_delta: expected {d_exact}, got {delta} (before={b_num}, after={a_num})",
            )
        )

    d_gte = spec.get(f"{field}_delta_gte")
    if d_gte is not None:
        ok = delta is not None and delta >= d_gte
        out.append(
            _record(
                f"{prefix}.{field}_delta_gte",
                ok,
                f">= {d_gte}",
                delta,
                f"{prefix}.{field}_delta: expected >= {d_gte}, got {delta} (before={b_num}, after={a_num})",
            )
        )

    d_lte = spec.get(f"{field}_delta_lte")
    if d_lte is not None:
        ok = delta is not None and delta <= d_lte
        out.append(
            _record(
                f"{prefix}.{field}_delta_lte",
                ok,
                f"<= {d_lte}",
                delta,
                f"{prefix}.{field}_delta: expected <= {d_lte}, got {delta} (before={b_num}, after={a_num})",
            )
        )


def _find_power(powers: list[dict[str, Any]] | None, power_ref: str) -> dict[str, Any] | None:
    target = str(power_ref or "").strip()
    target_lower = target.lower()
    for p in powers or []:
        if id_matches(p.get("id"), target):
            return p
        pname = str(p.get("name") or p.get("title") or "").strip().lower()
        if pname and pname == target_lower:
            return p
    return None


def _eval_power_checks(
    out: list[dict[str, Any]],
    prefix: str,
    powers: list[dict[str, Any]] | None,
    has_power: list[Any] | None,
    lacks_power: list[Any] | None = None,
) -> None:
    for item in has_power or []:
        if isinstance(item, str):
            pid = item
            min_amt = None
            max_amt = None
            exact_amt = None
        elif isinstance(item, dict):
            pid = str(item.get("id") or item.get("power_id") or "").strip()
            min_amt = item.get("min_amount")
            max_amt = item.get("max_amount")
            exact_amt = item.get("amount")
        else:
            continue
        if not pid:
            continue

        found = _find_power(powers, pid)
        actual_amt = found.get("amount") if found is not None else None
        if found is None:
            out.append(
                _record(
                    f"{prefix}.has_power[{pid}]",
                    False,
                    item,
                    None,
                    f"{prefix} missing expected power '{pid}'",
                )
            )
            continue

        ok = True
        reasons: list[str] = []
        amt_num = _to_number(actual_amt)
        if exact_amt is not None and (amt_num is None or amt_num != exact_amt):
            ok = False
            reasons.append(f"amount == {exact_amt}")
        if min_amt is not None and (amt_num is None or amt_num < min_amt):
            ok = False
            reasons.append(f"amount >= {min_amt}")
        if max_amt is not None and (amt_num is None or amt_num > max_amt):
            ok = False
            reasons.append(f"amount <= {max_amt}")

        if ok:
            msg = f"{prefix} has power '{pid}' (amount={actual_amt})"
        else:
            msg = f"{prefix} power '{pid}' failed ({', '.join(reasons)}); actual amount={actual_amt}"
        out.append(_record(f"{prefix}.has_power[{pid}]", ok, item, {"id": found.get("id"), "amount": actual_amt}, msg))

    for item in lacks_power or []:
        pid = str(item.get("id") if isinstance(item, dict) else item).strip()
        if not pid:
            continue
        found = _find_power(powers, pid)
        ok = found is None
        out.append(
            _record(
                f"{prefix}.lacks_power[{pid}]",
                ok,
                "absent",
                found,
                f"{prefix} lacks power '{pid}'" if ok else f"{prefix} unexpectedly has power '{pid}' (amount={found.get('amount')})",
            )
        )


def evaluate_assertions(
    spec: dict[str, Any] | None,
    *,
    before_state: dict[str, Any] | None,
    after_state: dict[str, Any] | None,
    events: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
    before_perf: dict[str, Any] | None = None,
    after_perf: dict[str, Any] | None = None,
    logs_ok: bool = True,
    logs_error: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Pure assertion evaluator decoupled from HTTP/bridge I/O for thorough unit testing."""
    if spec is None:
        return []
    validate_assertion_spec(spec)
    if not spec:
        return []

    results: list[dict[str, Any]] = []
    before = before_state or {}
    after = after_state or {}
    ev_list = list(events or [])
    err_list = list(errors or [])

    # 1. Screen assertion
    expected_screen = spec.get("screen")
    if expected_screen is not None:
        actual_screen = after.get("screen")
        ok = str(actual_screen or "").strip().lower() == str(expected_screen).strip().lower()
        results.append(
            _record(
                "screen",
                ok,
                expected_screen,
                actual_screen,
                f"screen: expected '{expected_screen}', got '{actual_screen}'",
            )
        )

    before_run = before.get("run") or {}
    after_run = after.get("run") or {}
    before_combat = before.get("combat") or {}
    after_combat = after.get("combat") or {}
    before_player = before_combat.get("player") or {}
    after_player = after_combat.get("player") or {}

    # 2. Player assertions
    p_spec = spec.get("player")
    if isinstance(p_spec, dict):
        _eval_numeric_checks(
            results,
            "player",
            p_spec,
            "hp",
            before_player.get("hp", before_run.get("hp")),
            after_player.get("hp", after_run.get("hp")),
        )
        _eval_numeric_checks(results, "player", p_spec, "block", before_player.get("block", 0), after_player.get("block", 0))
        _eval_numeric_checks(results, "player", p_spec, "energy", before_player.get("energy"), after_player.get("energy"))
        _eval_numeric_checks(results, "player", p_spec, "gold", before_run.get("gold"), after_run.get("gold"))
        _eval_numeric_checks(results, "player", p_spec, "stars", before_player.get("stars", 0), after_player.get("stars", 0))

        before_hand = before_combat.get("hand") or []
        after_hand = after_combat.get("hand") or []
        _eval_numeric_checks(results, "player", p_spec, "hand_count", len(before_hand), len(after_hand))

        for card_ref in p_spec.get("hand_contains") or []:
            matched = any(
                id_matches(c.get("id"), str(card_ref))
                or str(c.get("title") or c.get("name") or "").strip().lower() == str(card_ref).strip().lower()
                for c in after_hand
            )
            results.append(
                _record(
                    f"player.hand_contains[{card_ref}]",
                    matched,
                    card_ref,
                    [c.get("id") for c in after_hand],
                    f"player.hand contains '{card_ref}'" if matched else f"player.hand missing '{card_ref}'",
                )
            )

        for card_ref in p_spec.get("hand_not_contains") or []:
            matched = any(
                id_matches(c.get("id"), str(card_ref))
                or str(c.get("title") or c.get("name") or "").strip().lower() == str(card_ref).strip().lower()
                for c in after_hand
            )
            results.append(
                _record(
                    f"player.hand_not_contains[{card_ref}]",
                    not matched,
                    f"not {card_ref}",
                    [c.get("id") for c in after_hand],
                    f"player.hand does not contain '{card_ref}'" if not matched else f"player.hand unexpectedly contains '{card_ref}'",
                )
            )

        before_piles = before_combat.get("piles") or {}
        after_piles = after_combat.get("piles") or {}
        _eval_numeric_checks(results, "player", p_spec, "draw_pile_count", before_piles.get("draw_count"), after_piles.get("draw_count"))
        _eval_numeric_checks(results, "player", p_spec, "discard_pile_count", before_piles.get("discard_count"), after_piles.get("discard_count"))
        _eval_numeric_checks(results, "player", p_spec, "exhaust_pile_count", before_piles.get("exhaust_count"), after_piles.get("exhaust_count"))

        before_orbs = ((before_player.get("orbs") or {}).get("items")) or []
        after_orbs = ((after_player.get("orbs") or {}).get("items")) or []
        _eval_numeric_checks(results, "player", p_spec, "orbs_count", len(before_orbs), len(after_orbs))

        for orb_ref in p_spec.get("orbs_contains") or []:
            matched = any(
                id_matches(o.get("id"), str(orb_ref))
                or str(o.get("name") or o.get("title") or "").strip().lower() == str(orb_ref).strip().lower()
                for o in after_orbs
            )
            results.append(
                _record(
                    f"player.orbs_contains[{orb_ref}]",
                    matched,
                    orb_ref,
                    [o.get("id") or o.get("name") for o in after_orbs],
                    f"player.orbs contains '{orb_ref}'" if matched else f"player.orbs missing '{orb_ref}'",
                )
            )

        _eval_power_checks(
            results,
            "player",
            after_player.get("powers"),
            p_spec.get("has_power"),
            p_spec.get("lacks_power"),
        )

    # 3. Enemies assertions
    before_enemies_list = before_combat.get("enemies") or []
    after_enemies_list = after_combat.get("enemies") or []
    before_enemies_by_idx = {
        int(e["index"]) if e.get("index") is not None else i: e for i, e in enumerate(before_enemies_list)
    }
    after_enemies_by_idx = {
        int(e["index"]) if e.get("index") is not None else i: e for i, e in enumerate(after_enemies_list)
    }

    for pos, e_spec in enumerate(spec.get("enemies") or []):
        if not isinstance(e_spec, dict):
            continue
        if "index" in e_spec and e_spec["index"] is not None:
            e_idx = int(e_spec["index"])
            b_enemy = before_enemies_by_idx.get(e_idx)
            a_enemy = after_enemies_by_idx.get(e_idx)
            prefix = f"enemies[{e_idx}]"
        elif e_spec.get("id"):
            eid = str(e_spec["id"])
            b_enemy = next((e for e in before_enemies_list if id_matches(e.get("id"), eid)), None)
            a_enemy = next((e for e in after_enemies_list if id_matches(e.get("id"), eid)), None)
            prefix = f"enemies[{eid}]"
        else:
            e_idx = pos
            b_enemy = before_enemies_by_idx.get(e_idx)
            a_enemy = after_enemies_by_idx.get(e_idx)
            prefix = f"enemies[{e_idx}]"

        if a_enemy is None:
            results.append(
                _record(
                    prefix,
                    False,
                    "enemy present",
                    None,
                    f"{prefix} not found in after_state enemies",
                )
            )
            continue

        _eval_numeric_checks(results, prefix, e_spec, "hp", b_enemy.get("hp") if b_enemy else None, a_enemy.get("hp"))
        _eval_numeric_checks(
            results,
            prefix,
            e_spec,
            "block",
            b_enemy.get("block", 0) if b_enemy else None,
            a_enemy.get("block", 0),
        )

        if e_spec.get("alive") is not None:
            expected_alive = bool(e_spec["alive"])
            actual_alive = bool(a_enemy.get("is_alive", (_to_number(a_enemy.get("hp")) or 0) > 0))
            results.append(
                _record(
                    f"{prefix}.alive",
                    actual_alive == expected_alive,
                    expected_alive,
                    actual_alive,
                    f"{prefix}.alive: expected {expected_alive}, got {actual_alive}",
                )
            )

        _eval_power_checks(
            results,
            prefix,
            a_enemy.get("powers"),
            e_spec.get("has_power"),
            e_spec.get("lacks_power"),
        )

    # 4. Combat assertions
    c_spec = spec.get("combat")
    if isinstance(c_spec, dict):
        _eval_numeric_checks(results, "combat", c_spec, "round", before_combat.get("round"), after_combat.get("round"))
        _eval_numeric_checks(
            results,
            "combat",
            c_spec,
            "incoming_damage",
            before_combat.get("incoming_damage"),
            after_combat.get("incoming_damage"),
        )
        if c_spec.get("over") is not None:
            expected_over = bool(c_spec["over"])
            actual_over = not bool(after.get("in_combat"))
            results.append(
                _record(
                    "combat.over",
                    actual_over == expected_over,
                    expected_over,
                    actual_over,
                    f"combat.over: expected {expected_over}, got {actual_over}",
                )
            )
        if c_spec.get("side") is not None:
            expected_side = str(c_spec["side"]).strip().lower()
            actual_side = str(after_combat.get("side") or "").strip().lower()
            results.append(
                _record(
                    "combat.side",
                    actual_side == expected_side,
                    expected_side,
                    actual_side,
                    f"combat.side: expected '{expected_side}', got '{actual_side}'",
                )
            )

    # 5. events_contain assertions
    for idx, ev_rule in enumerate(spec.get("events_contain") or []):
        if isinstance(ev_rule, str):
            ev_rule = {"kind": ev_rule, "min_count": 1}
        if not isinstance(ev_rule, dict):
            continue
        target_kind_raw = str(ev_rule.get("kind") or "").strip()
        target_kind = normalize_event_kind(target_kind_raw)
        min_count = int(ev_rule.get("min_count", 1))
        max_count = ev_rule.get("max_count")
        details_needle = str(ev_rule.get("details_contains") or "").strip().lower()
        summary_needle = str(ev_rule.get("summary_contains") or "").strip().lower()
        actor_needle = str(ev_rule.get("actor_contains") or "").strip().lower()

        matched_events: list[dict[str, Any]] = []
        for ev in ev_list:
            if target_kind and normalize_event_kind(ev.get("kind")) != target_kind:
                continue
            if details_needle:
                det_blob = json.dumps(ev.get("details") or {}, ensure_ascii=False).lower()
                if details_needle not in det_blob:
                    continue
            if summary_needle:
                if summary_needle not in str(ev.get("summary") or "").lower():
                    continue
            if actor_needle:
                actor_blob = f"{ev.get('actor_id') or ''} {ev.get('actor_name') or ''}".lower()
                if actor_needle not in actor_blob:
                    continue
            matched_events.append(ev)

        cnt = len(matched_events)
        ok = cnt >= min_count and (max_count is None or cnt <= int(max_count))
        expected_desc = f"count >= {min_count}" + (f" and <= {max_count}" if max_count is not None else "")
        label = target_kind_raw or f"rule_{idx}"
        results.append(
            _record(
                f"events_contain[{label}]",
                ok,
                ev_rule,
                cnt,
                f"events_contain({label}): expected {expected_desc}, matched {cnt}",
            )
        )

    # 6. events_order assertion (ordered subsequence of normalized event kinds)
    expected_order = spec.get("events_order")
    if isinstance(expected_order, list) and len(expected_order) > 0:
        actual_kinds = [normalize_event_kind(ev.get("kind")) for ev in ev_list]
        cursor = 0
        matched_positions: list[int] = []
        failed_item: str | None = None
        for wanted in expected_order:
            norm_wanted = normalize_event_kind(str(wanted))
            found_at = None
            for pos in range(cursor, len(actual_kinds)):
                if actual_kinds[pos] == norm_wanted:
                    found_at = pos
                    break
            if found_at is None:
                failed_item = str(wanted)
                break
            matched_positions.append(found_at)
            cursor = found_at + 1

        ok = failed_item is None
        msg = (
            f"events_order matched subsequence {expected_order} at indices {matched_positions}"
            if ok
            else f"events_order failed: '{failed_item}' not found after index {cursor - 1} in {actual_kinds}"
        )
        results.append(_record("events_order", ok, expected_order, actual_kinds, msg))

    # 7. zero_errors assertion
    if spec.get("zero_errors") is True:
        if not logs_ok:
            err_code = (logs_error or {}).get("code") or "LOGS_UNREACHABLE"
            err_msg = (logs_error or {}).get("message") or "bridge /logs request failed"
            results.append(
                _record(
                    "zero_errors",
                    False,
                    0,
                    logs_error or "logs_unreachable",
                    f"zero_errors failed: could not query bridge /logs ({err_code}: {err_msg})",
                )
            )
        else:
            err_cnt = len(err_list)
            results.append(
                _record(
                    "zero_errors",
                    err_cnt == 0,
                    0,
                    err_cnt,
                    "zero runtime errors/exceptions" if err_cnt == 0 else f"captured {err_cnt} runtime error/exception log(s)",
                )
            )

    # 8. max_orphan_delta assertion
    max_orphan = spec.get("max_orphan_delta")
    if max_orphan is not None:
        b_orph = _to_number((before_perf or {}).get("orphan_node_count"))
        a_orph = _to_number((after_perf or {}).get("orphan_node_count"))
        if b_orph is None or a_orph is None:
            results.append(
                _record(
                    "max_orphan_delta",
                    False,
                    f"<= {max_orphan}",
                    None,
                    "max_orphan_delta failed: /perf orphan_node_count telemetry unavailable",
                )
            )
        else:
            orph_delta = int(a_orph - b_orph)
            ok = orph_delta <= int(max_orphan)
            results.append(
                _record(
                    "max_orphan_delta",
                    ok,
                    f"<= {max_orphan}",
                    orph_delta,
                    f"orphan_node_delta: expected <= {max_orphan}, got {orph_delta} (before={int(b_orph)}, after={int(a_orph)})",
                )
            )

    return results


async def _emit_progress(cb: ProgressCallback | None, index: int, total: int, message: str) -> None:
    if cb is None:
        return
    try:
        res = cb(index, total, message)
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass


async def _execute_setup(
    bridge: BridgeClient,
    setup: dict[str, Any],
    *,
    suite_snapshot: str | None,
    suite_character: str | None,
    suite_seed: str,
    suite_ascension: int,
    run_started: bool,
    active_run_key: tuple[str, str, int] | None = None,
    run_dirty: bool = False,
) -> tuple[bool, bool, tuple[str, str, int] | None, list[dict[str, Any]]]:
    """Execute per-case setup against the live bridge. Returns (ok, run_started_now, active_run_key, setup_errors)."""
    errors: list[dict[str, Any]] = []

    case_snapshot = setup.get("snapshot") or suite_snapshot
    encounter = setup.get("encounter") or setup.get("encounter_id")
    case_char = setup.get("character") or suite_character
    case_seed = str(setup.get("seed") or suite_seed)
    case_asc = int(setup.get("ascension", suite_ascension))
    desired_run_key: tuple[str, str, int] | None = (
        (str(case_char).strip().lower(), case_seed, case_asc) if case_char else None
    )

    # 1. Restore snapshot OR start/reuse isolated unsaved run
    if case_snapshot:
        snap_res = await bridge.snapshot_load(str(case_snapshot), wait_for_idle=True, timeout_ms=15000, return_state="standard")
        if not snap_res.get("ok"):
            errors.append({"step": f"snapshot_load:{case_snapshot}", "error": snap_res.get("error")})
            return False, run_started, active_run_key, errors
        run_started = True
        active_run_key = None
    else:
        reuse_explicit = bool(setup.get("reuse_run", False))
        need_start = (
            not run_started
            or active_run_key is None
            or desired_run_key != active_run_key
            or (run_dirty and not reuse_explicit)
            or (not encounter and not reuse_explicit)
        )
        if not need_start:
            st_res = await bridge.state(detail="summary")
            st_data = st_res.get("data") if st_res.get("ok") else {}
            if not st_res.get("ok") or not (st_data or {}).get("in_run"):
                need_start = True

        if need_start:
            if not case_char:
                errors.append({"step": "start_run", "error": {"code": "INVALID_SCENARIO", "message": "Suite or case must specify 'character' or 'snapshot'."}})
                return False, run_started, active_run_key, errors
            start_res = await bridge.act(
                action="start_run",
                params={
                    "character_id": str(case_char),
                    "seed": case_seed,
                    "ascension": case_asc,
                    "should_save": False,
                    "force": True,
                },
                wait_for_idle=True,
                timeout_ms=20000,
                return_state="standard",
            )
            if not start_res.get("ok"):
                errors.append({"step": "start_run", "error": start_res.get("error")})
                return False, run_started, active_run_key, errors
            run_started = True
            active_run_key = desired_run_key

    # 2. Start clean encounter if specified
    if encounter:
        enc_res = await bridge.debug_helper(
            "start_encounter",
            params={"encounter_id": str(encounter)},
            wait_for_idle=True,
            timeout_ms=15000,
        )
        if not enc_res.get("ok"):
            errors.append({"step": f"start_encounter:{encounter}", "error": enc_res.get("error")})
            return False, run_started, active_run_key, errors
        await bridge.act(action="wait_idle", params={"timeout_ms": 10000}, wait_for_idle=True, timeout_ms=10000, return_state="none")

    # 3. Numeric stat overrides
    if setup.get("heal_full") is True:
        r = await bridge.debug_helper("heal_full", wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": "heal_full", "error": r.get("error")})

    if setup.get("hp") is not None:
        hp_val = setup["hp"]
        hp_params = dict(hp_val) if isinstance(hp_val, dict) else {"hp": int(hp_val), "target": "player"}
        r = await bridge.debug_helper("set_hp", params=hp_params, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": "set_hp", "error": r.get("error")})

    if setup.get("gold") is not None:
        r = await bridge.debug_helper("set_gold", params={"gold": int(setup["gold"])}, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": "set_gold", "error": r.get("error")})

    if setup.get("energy") is not None:
        r = await bridge.debug_helper("set_energy", params={"energy": int(setup["energy"])}, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": "set_energy", "error": r.get("error")})

    if setup.get("block") is not None:
        blk = int(setup["block"])
        r = await bridge.debug_helper("set_block", params={"block": blk, "target": "player"}, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": "set_block", "error": r.get("error")})

    # 4. Relics, potions, cards, powers
    for item in setup.get("spawn_relics") or []:
        rid = item if isinstance(item, str) else str(item.get("id") or item.get("relic_id") or "")
        if not rid:
            continue
        r = await bridge.debug_helper("spawn_relic", params={"relic_id": rid}, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": f"spawn_relic:{rid}", "error": r.get("error")})

    for item in setup.get("spawn_potions") or []:
        if isinstance(item, str):
            p_params: dict[str, Any] = {"potion_id": item}
        else:
            p_params = {"potion_id": str(item.get("id") or item.get("potion_id") or "")}
            if item.get("slot") is not None:
                p_params["slot"] = int(item["slot"])
        if not p_params.get("potion_id"):
            continue
        r = await bridge.debug_helper("spawn_potion", params=p_params, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": f"spawn_potion:{p_params['potion_id']}", "error": r.get("error")})

    for item in setup.get("spawn_cards") or []:
        if isinstance(item, str):
            c_params: dict[str, Any] = {"card_id": item, "pile": "hand", "count": 1, "upgraded": False}
        else:
            c_params = {
                "card_id": str(item.get("id") or item.get("card_id") or ""),
                "pile": str(item.get("pile") or "hand"),
                "count": int(item.get("count", 1)),
                "upgraded": bool(item.get("upgraded", False)),
            }
        if not c_params["card_id"]:
            continue
        r = await bridge.debug_helper("spawn_card", params=c_params, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": f"spawn_card:{c_params['card_id']}", "error": r.get("error")})

    for item in setup.get("apply_powers") or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or item.get("power_id") or "")
        if not pid:
            continue
        pw_params: dict[str, Any] = {
            "power_id": pid,
            "amount": int(item.get("amount", 1)),
            "target": str(item.get("target") or "player"),
        }
        if item.get("enemy_index") is not None:
            pw_params["enemy_index"] = int(item["enemy_index"])
        r = await bridge.debug_helper("apply_power", params=pw_params, wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": f"apply_power:{pid}", "error": r.get("error")})

    for item in setup.get("debug_helpers") or []:
        if not isinstance(item, dict) or not item.get("helper"):
            continue
        r = await bridge.debug_helper(str(item["helper"]), params=item.get("params"), wait_for_idle=True)
        if not r.get("ok"):
            errors.append({"step": f"debug_helper:{item['helper']}", "error": r.get("error")})

    for cmd in setup.get("console_commands") or []:
        if not str(cmd or "").strip():
            continue
        r = await bridge.debug_console(str(cmd).strip(), wait_for_idle=True)
        r_data = r.get("data") if isinstance(r.get("data"), dict) else {}
        if not r.get("ok"):
            errors.append({"step": f"console:{cmd}", "error": r.get("error")})
        elif r_data.get("success") is False:
            errors.append(
                {
                    "step": f"console:{cmd}",
                    "error": {
                        "code": "CONSOLE_COMMAND_FAILED",
                        "message": r_data.get("output") or f"Console command returned success=false: {cmd}",
                        "details": r_data,
                    },
                }
            )

    return len(errors) == 0, run_started, active_run_key, errors


async def _execute_step(
    bridge: BridgeClient,
    step: dict[str, Any],
    step_index: int,
) -> dict[str, Any]:
    """Execute a single scenario step with smart card_id / potion_id resolution."""
    action = str(step.get("action") or "").strip().lower()
    raw_params = dict(step.get("params") or {}) if isinstance(step.get("params"), dict) else {}
    # Allow inline keys on step alongside optional nested `params`
    merged = {k: v for k, v in step.items() if k not in {"action", "params", "wait_for_idle", "timeout_ms", "continue_on_error"}}
    merged.update(raw_params)

    wait_idle = bool(step.get("wait_for_idle", True))
    timeout_ms = int(step.get("timeout_ms", 10000))

    if action == "play_card":
        play_params: dict[str, Any] = {}
        hand_idx = merged.get("hand_index")
        if hand_idx is None:
            hand_idx = merged.get("card_index")
        if hand_idx is not None:
            play_params["card_index"] = int(hand_idx)
        elif merged.get("card_id"):
            st_res = await bridge.state(detail="standard")
            if not st_res.get("ok"):
                return {
                    "index": step_index,
                    "action": action,
                    "ok": False,
                    "error": st_res.get("error"),
                    "message": f"Failed to read state before resolving card_id '{merged['card_id']}'",
                }
            resolved_idx = find_hand_card_index(st_res.get("data"), str(merged["card_id"]))
            if resolved_idx is None:
                hand_ids = [c.get("id") for c in (((st_res.get("data") or {}).get("combat") or {}).get("hand") or [])]
                return {
                    "index": step_index,
                    "action": action,
                    "ok": False,
                    "error": {"code": "CARD_NOT_IN_HAND", "message": f"Card '{merged['card_id']}' not found in hand: {hand_ids}"},
                    "message": f"Card '{merged['card_id']}' not found in hand",
                }
            play_params["card_index"] = resolved_idx
        else:
            return {
                "index": step_index,
                "action": action,
                "ok": False,
                "error": {"code": "INVALID_ARGUMENT", "message": "play_card step requires 'hand_index'/'card_index' or 'card_id'."},
                "message": "Missing card_index/card_id",
            }

        if merged.get("target_index") is not None:
            play_params["target_index"] = int(merged["target_index"])

        res = await bridge.act(
            action="play_card",
            params=play_params,
            wait_for_idle=wait_idle,
            timeout_ms=timeout_ms,
            return_state="standard",
        )
        return {
            "index": step_index,
            "action": action,
            "ok": bool(res.get("ok")),
            "resolved_params": play_params,
            "error": res.get("error"),
            "message": "ok" if res.get("ok") else ((res.get("error") or {}).get("message") or "play_card failed"),
        }

    if action in {"use_potion", "discard_potion"}:
        pot_params: dict[str, Any] = {}
        slot = merged.get("slot")
        if slot is not None:
            pot_params["slot"] = int(slot)
        elif merged.get("potion_id"):
            st_res = await bridge.state(detail="standard")
            if not st_res.get("ok"):
                return {
                    "index": step_index,
                    "action": action,
                    "ok": False,
                    "error": st_res.get("error"),
                    "message": f"Failed to read state before resolving potion_id '{merged['potion_id']}'",
                }
            resolved_slot = find_potion_slot(st_res.get("data"), str(merged["potion_id"]))
            if resolved_slot is None:
                return {
                    "index": step_index,
                    "action": action,
                    "ok": False,
                    "error": {"code": "POTION_NOT_FOUND", "message": f"Potion '{merged['potion_id']}' not found in belt."},
                    "message": f"Potion '{merged['potion_id']}' not found",
                }
            pot_params["slot"] = resolved_slot
        else:
            return {
                "index": step_index,
                "action": action,
                "ok": False,
                "error": {"code": "INVALID_ARGUMENT", "message": f"{action} step requires 'slot' or 'potion_id'."},
                "message": "Missing slot/potion_id",
            }
        if action == "use_potion" and merged.get("target_index") is not None:
            pot_params["target_index"] = int(merged["target_index"])
        res = await bridge.act(
            action=action,
            params=pot_params,
            wait_for_idle=wait_idle,
            timeout_ms=timeout_ms,
            return_state="standard",
        )
        return {
            "index": step_index,
            "action": action,
            "ok": bool(res.get("ok")),
            "resolved_params": pot_params,
            "error": res.get("error"),
            "message": "ok" if res.get("ok") else ((res.get("error") or {}).get("message") or f"{action} failed"),
        }

    if action in {"end_turn", "undo_end_turn", "proceed", "skip", "choose_cards", "choose_option", "wait_idle", "wait_for"}:
        act_params = dict(merged)
        if action == "wait_idle" and "timeout_ms" not in act_params:
            act_params["timeout_ms"] = timeout_ms
        res = await bridge.act(
            action=action,
            params=act_params,
            wait_for_idle=wait_idle,
            timeout_ms=timeout_ms,
            return_state="standard",
        )
        return {
            "index": step_index,
            "action": action,
            "ok": bool(res.get("ok")),
            "resolved_params": act_params,
            "error": res.get("error"),
            "message": "ok" if res.get("ok") else ((res.get("error") or {}).get("message") or f"{action} failed"),
        }

    if action == "debug_helper":
        helper_name = str(step.get("helper") or merged.get("helper") or "").strip()
        if not helper_name:
            return {
                "index": step_index,
                "action": action,
                "ok": False,
                "error": {"code": "INVALID_ARGUMENT", "message": "debug_helper step requires 'helper'."},
                "message": "Missing helper name",
            }
        helper_params = dict(step.get("params") or {}) if isinstance(step.get("params"), dict) else {
            k: v for k, v in merged.items() if k != "helper"
        }
        res = await bridge.debug_helper(helper_name, params=helper_params, wait_for_idle=wait_idle, timeout_ms=timeout_ms)
        return {
            "index": step_index,
            "action": action,
            "ok": bool(res.get("ok")),
            "resolved_params": {"helper": helper_name, "params": helper_params},
            "error": res.get("error"),
            "message": "ok" if res.get("ok") else ((res.get("error") or {}).get("message") or "debug_helper failed"),
        }

    if action == "console":
        cmd = str(step.get("command") or merged.get("command") or "").strip()
        if not cmd:
            return {
                "index": step_index,
                "action": action,
                "ok": False,
                "error": {"code": "INVALID_ARGUMENT", "message": "console step requires 'command'."},
                "message": "Missing console command",
            }
        res = await bridge.debug_console(cmd, wait_for_idle=wait_idle, timeout_ms=timeout_ms)
        res_data = res.get("data") if isinstance(res.get("data"), dict) else {}
        cmd_ok = bool(res.get("ok")) and (res_data.get("success") is not False)
        err_obj = res.get("error")
        if res.get("ok") and res_data.get("success") is False:
            err_obj = {
                "code": "CONSOLE_COMMAND_FAILED",
                "message": res_data.get("output") or f"Console command returned success=false: {cmd}",
                "details": res_data,
            }
        return {
            "index": step_index,
            "action": action,
            "ok": cmd_ok,
            "resolved_params": {"command": cmd},
            "error": err_obj,
            "message": "ok" if cmd_ok else ((err_obj or {}).get("message") or "console failed"),
        }

    if action == "scene_action":
        sub_action = str(
            step.get("scene_action")
            or step.get("sub_action")
            or step.get("mode")
            or merged.get("scene_action")
            or merged.get("mode")
            or ""
        ).strip()
        if not sub_action:
            return {
                "index": step_index,
                "action": action,
                "ok": False,
                "error": {"code": "INVALID_ARGUMENT", "message": "scene_action step requires 'scene_action'/'mode' (click|focus|hover|set_text|invoke)."},
                "message": "Missing scene_action mode",
            }
        res = await bridge.scene_action(
            action=sub_action,
            path=merged.get("path"),
            ref=merged.get("ref"),
            text=merged.get("text"),
            method=merged.get("method"),
            args=merged.get("args"),
        )
        return {
            "index": step_index,
            "action": action,
            "ok": bool(res.get("ok")),
            "resolved_params": {"scene_action": sub_action, "path": merged.get("path"), "ref": merged.get("ref")},
            "error": res.get("error"),
            "message": "ok" if res.get("ok") else ((res.get("error") or {}).get("message") or "scene_action failed"),
        }

    return {
        "index": step_index,
        "action": action,
        "ok": False,
        "error": {"code": "INVALID_ARGUMENT", "message": f"Unsupported scenario step action: '{action}'"},
        "message": f"Unsupported step action '{action}'",
    }


def _case_dirtied_run(
    *,
    setup: dict[str, Any],
    steps: list[dict[str, Any]],
    before_state: dict[str, Any] | None,
    after_state: dict[str, Any] | None,
    case_passed: bool,
    used_snapshot: bool,
) -> bool:
    """Return True if a case mutated run-persistent state (requiring a fresh run before the next case)."""
    if used_snapshot or not case_passed:
        return True
    if (
        setup.get("spawn_relics")
        or setup.get("spawn_potions")
        or setup.get("gold") is not None
        or setup.get("hp") is not None
        or setup.get("console_commands")
        or setup.get("debug_helpers")
    ):
        return True
    for card_item in setup.get("spawn_cards") or []:
        if isinstance(card_item, dict) and str(card_item.get("pile") or "hand").strip().lower() == "deck":
            return True
    for step in steps:
        if not isinstance(step, dict):
            continue
        act = str(step.get("action") or "").strip().lower()
        if act in {
            "use_potion",
            "discard_potion",
            "console",
            "debug_helper",
            "choose_option",
            "proceed",
            "map_move",
            "scene_action",
        }:
            return True
    if not isinstance(after_state, dict) or not after_state.get("in_run"):
        return True
    ov = after_state.get("overlay")
    if isinstance(ov, dict) and ov.get("type") not in (None, "none"):
        return True
    if isinstance(before_state, dict):
        b_run = before_state.get("run") or {}
        a_run = after_state.get("run") or {}
        for key in ("hp", "max_hp", "gold", "relics", "potions"):
            if b_run.get(key) != a_run.get(key):
                return True
    return False


async def run_scenario_suite(
    bridge: BridgeClient,
    suite_source: str | Path | dict[str, Any],
    *,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Execute a full declarative scenario suite against a running STS2 bridge."""
    suite = load_scenario_suite(suite_source)
    suite_name = str(suite.get("suite_name") or "unnamed_suite")
    suite_char = suite.get("character")
    suite_seed = str(suite.get("seed") or "SCENARIO001")
    suite_asc = int(suite.get("ascension", 0))
    suite_timescale = suite.get("timescale")
    suite_mod_id = suite.get("mod_id")
    suite_snapshot = suite.get("snapshot_name")
    cases: list[dict[str, Any]] = list(suite["cases"])

    suite_started = time.monotonic()

    restore_timescale = 1.0
    timescale_changed = False
    if suite_timescale is not None:
        init_st = await bridge.state(detail="summary")
        if init_st.get("ok"):
            raw_ts = (init_st.get("data") or {}).get("timescale")
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0:
                restore_timescale = float(raw_ts)
        ts_res = await bridge.debug_helper("set_timescale", params={"scale": float(suite_timescale)}, wait_for_idle=False)
        if ts_res.get("ok"):
            timescale_changed = True

    run_started = False
    active_run_key: tuple[str, str, int] | None = None
    run_dirty = False
    case_results: list[dict[str, Any]] = []
    total_cases = len(cases)

    try:
        for idx, case in enumerate(cases, start=1):
            case_name = str(case.get("name") or f"case_{idx}")
            case_desc = str(case.get("description") or "")
            case_tags = list(case.get("tags") or [])
            setup = dict(case.get("setup") or {}) if isinstance(case.get("setup"), dict) else {}
            steps = list(case.get("steps") or [])
            assert_spec = case.get("assert") if isinstance(case.get("assert"), dict) else {}

            case_started = time.monotonic()
            await _emit_progress(progress_callback, idx - 1, total_cases, f"[{idx}/{total_cases}] Running scenario '{case_name}'...")

            used_snapshot = bool(setup.get("snapshot") or suite_snapshot)
            setup_ok, run_started, active_run_key, setup_errors = await _execute_setup(
                bridge,
                setup,
                suite_snapshot=suite_snapshot,
                suite_character=suite_char,
                suite_seed=suite_seed,
                suite_ascension=suite_asc,
                run_started=run_started,
                active_run_key=active_run_key,
                run_dirty=run_dirty,
            )

            # Capture baseline state, events seq, logs seq, and perf BEFORE executing steps[]
            before_state_res = await bridge.state(detail="standard")
            before_state = before_state_res.get("data") if before_state_res.get("ok") else None

            before_events_res = await bridge.events(since_seq=0, limit=1)
            baseline_event_seq = int(((before_events_res.get("data") or {}).get("latest_seq")) or 0)

            before_logs_res = await bridge.logs(since_seq=0, limit=1)
            baseline_log_seq = int(((before_logs_res.get("data") or {}).get("latest_seq")) or 0)

            before_perf_res = await bridge.perf(reset_baseline=False, diff_baseline=False)
            before_perf = before_perf_res.get("data") if before_perf_res.get("ok") else None

            # Execute steps[]
            step_results: list[dict[str, Any]] = []
            steps_ok = True
            if setup_ok:
                for s_idx, step in enumerate(steps):
                    if not isinstance(step, dict):
                        continue
                    s_res = await _execute_step(bridge, step, s_idx)
                    step_results.append(s_res)
                    if not s_res.get("ok"):
                        steps_ok = False
                        if not step.get("continue_on_error", False):
                            break
            else:
                steps_ok = False

            # Capture after-state, delta events, delta errors, and after-perf
            after_state_res = await bridge.state(detail="standard")
            after_state = after_state_res.get("data") if after_state_res.get("ok") else None

            after_events_res = await bridge.events(since_seq=baseline_event_seq, limit=500)
            delta_events = (after_events_res.get("data") or {}).get("entries", []) if after_events_res.get("ok") else []

            after_logs_res = await bridge.logs(since_seq=baseline_log_seq, limit=200, level="error,exception")
            logs_ok = bool(before_logs_res.get("ok")) and bool(after_logs_res.get("ok"))
            logs_error = (
                after_logs_res.get("error")
                if not after_logs_res.get("ok")
                else (before_logs_res.get("error") if not before_logs_res.get("ok") else None)
            )
            delta_errors = list((after_logs_res.get("data") or {}).get("entries", [])) if after_logs_res.get("ok") else []
            if not logs_ok:
                delta_errors.append(
                    {
                        "level": "error",
                        "category": "BridgeClient",
                        "message": f"Failed to query bridge /logs: {(logs_error or {}).get('message') or logs_error}",
                        "error": logs_error,
                    }
                )

            after_perf_res = await bridge.perf(reset_baseline=False, diff_baseline=False)
            after_perf = after_perf_res.get("data") if after_perf_res.get("ok") else None

            orphan_delta: int | None = None
            if isinstance(before_perf, dict) and isinstance(after_perf, dict):
                b_o = _to_number(before_perf.get("orphan_node_count"))
                a_o = _to_number(after_perf.get("orphan_node_count"))
                if b_o is not None and a_o is not None:
                    orphan_delta = int(a_o - b_o)

            assertions = evaluate_assertions(
                assert_spec,
                before_state=before_state,
                after_state=after_state,
                events=delta_events,
                errors=delta_errors,
                before_perf=before_perf,
                after_perf=after_perf,
                logs_ok=logs_ok,
                logs_error=logs_error,
            )
            failed_assertions = [a for a in assertions if not a["passed"]]
            case_passed = setup_ok and steps_ok and len(failed_assertions) == 0
            case_elapsed_ms = int((time.monotonic() - case_started) * 1000)

            run_dirty = _case_dirtied_run(
                setup=setup,
                steps=steps,
                before_state=before_state,
                after_state=after_state,
                case_passed=case_passed,
                used_snapshot=used_snapshot,
            )

            case_results.append(
                {
                    "name": case_name,
                    "description": case_desc,
                    "tags": case_tags,
                    "passed": case_passed,
                    "elapsed_ms": case_elapsed_ms,
                    "setup_ok": setup_ok,
                    "setup_errors": setup_errors,
                    "steps_ok": steps_ok,
                    "steps": step_results,
                    "assertions": assertions,
                    "failed_assertions": failed_assertions,
                    "event_count": len(delta_events),
                    "error_count": len(delta_errors),
                    "errors": delta_errors,
                    "orphan_delta": orphan_delta,
                }
            )
            status_label = "PASS" if case_passed else "FAIL"
            await _emit_progress(progress_callback, idx, total_cases, f"[{idx}/{total_cases}] {case_name}: {status_label}")
    finally:
        if timescale_changed:
            try:
                await bridge.debug_helper("set_timescale", params={"scale": restore_timescale}, wait_for_idle=False)
            except Exception:
                pass

    passed_cases = sum(1 for c in case_results if c["passed"])
    failed_cases = total_cases - passed_cases
    total_elapsed_ms = int((time.monotonic() - suite_started) * 1000)

    return {
        "ok": True,
        "passed": failed_cases == 0 and total_cases > 0,
        "suite_name": suite_name,
        "character": suite_char,
        "seed": suite_seed,
        "ascension": suite_asc,
        "mod_id": suite_mod_id,
        "total_cases": total_cases,
        "passed_cases": passed_cases,
        "failed_cases": failed_cases,
        "elapsed_ms": total_elapsed_ms,
        "cases": case_results,
    }


def render_scenario_markdown(result: dict[str, Any]) -> str:
    """Render a scenario suite execution report into crisp GitHub-Flavored Markdown."""
    suite_name = result.get("suite_name") or "Scenario Suite"
    overall = "PASS" if result.get("passed") else "FAIL"
    passed = int(result.get("passed_cases", 0))
    total = int(result.get("total_cases", 0))
    elapsed = int(result.get("elapsed_ms", 0))

    meta_parts = [f"**Status:** `{overall}` ({passed}/{total} passed)"]
    if result.get("character"):
        meta_parts.append(f"**Character:** `{result['character']}`")
    if result.get("mod_id"):
        meta_parts.append(f"**Mod:** `{result['mod_id']}`")
    if result.get("seed"):
        meta_parts.append(f"**Seed:** `{result['seed']}`")
    meta_parts.append(f"**Duration:** `{elapsed} ms`")

    lines = [
        f"# Scenario Suite: {suite_name}",
        "",
        " | ".join(meta_parts),
        "",
        "| Case | Status | Assertions | Events | Errors | Time |",
        "| --- | --- | --- | --- | --- | --- |",
    ]

    cases = result.get("cases") or []
    for c in cases:
        status = "PASS" if c.get("passed") else "FAIL"
        assertions = c.get("assertions") or []
        a_pass = sum(1 for a in assertions if a.get("passed"))
        a_total = len(assertions)
        lines.append(
            f"| `{c.get('name')}` | **{status}** | {a_pass}/{a_total} | "
            f"{c.get('event_count', 0)} | {c.get('error_count', 0)} | {c.get('elapsed_ms', 0)} ms |"
        )

    failed = [c for c in cases if not c.get("passed")]
    if failed:
        lines.extend(["", "## Failures"])
        for c in failed:
            lines.append(f"### `{c.get('name')}`")
            if c.get("description"):
                lines.append(f"> {c['description']}")
            for se in c.get("setup_errors") or []:
                lines.append(f"- **Setup error** (`{se.get('step')}`): `{se.get('error')}`")
            for st in c.get("steps") or []:
                if not st.get("ok"):
                    lines.append(f"- **Step {st.get('index')} failed** (`{st.get('action')}`): {st.get('message')}")
            for fa in c.get("failed_assertions") or []:
                lines.append(
                    f"- **Assertion `{fa.get('path')}`**: {fa.get('message')} "
                    f"(expected=`{fa.get('expected')}`, actual=`{fa.get('actual')}`)"
                )
            for err in (c.get("errors") or [])[:5]:
                lines.append(f"- **Runtime error**: `{err.get('message')}`")

    return "\n".join(lines)
