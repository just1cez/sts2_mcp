r"""Automated dual-instance local ENet Co-op end-to-end verification script (v0.4.1 / Protocol v1.3).

Launches two isolated Slay the Spire 2 instances on separate localhost bridge ports
(default: Host on 15526, Client on 15527) — or attaches with `--no-launch` — and verifies:
1. Host `coop_host` (`port=33771`, `character_id=IRONCLAD`, `seed=COOPTEST01`, `should_save=False`).
2. Client `coop_join` (`host=127.0.0.1`, `port=33771`, `net_id=1001`, `character_id=DEFECT`, `should_save=False`).
3. Both observe `coop_lobby` via `GET /state` with `len(players) == 2`.
4. Both call `coop_ready(ready=True)` and wait for `in_run == True`.
5. Both observe `run.is_multiplayer == True`, `len(run.players) == 2`, and `run.multiplayer.net_type` (`Host` / `Client`).
6. Coordinated progression through Neow/event -> map screen -> Co-op map voting (`map_votes`
   observed on both peers after Host votes -> Client votes same coord -> enter combat).
7. In-combat Co-op turn sync: Host calls `end_turn` -> `waiting_for_teammates_end_turn == True` ->
   Host calls `undo_end_turn` -> `ended_turn == False` -> both play a card & call `end_turn` ->
   turn advances cleanly (`round >= 2`).
8. Zero runtime/bridge errors on both instances, clean `coop_disconnect` / `abandon_run`,
   and structured JSON report written to `reports/coop/coop_dual_test.json`.

Usage (PowerShell, from repository root):
    .\server\.venv\Scripts\python.exe .\scripts\coop_dual_test.py --stop-on-exit
    .\server\.venv\Scripts\python.exe .\scripts\coop_dual_test.py --no-launch --host-port 15526 --client-port 15527
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
import traceback
from dataclasses import asdict, dataclass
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

DEFAULT_OUTPUT_PATH = REPO_ROOT / "reports" / "coop" / "coop_dual_test.json"


def log_coop(tag: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


@dataclass
class CheckResult:
    name: str
    passed: bool
    elapsed_ms: int
    message: str
    details: dict[str, Any] | None = None


def _lobby_players(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    st = state or {}
    lobby = st.get("coop_lobby") or {}
    players = lobby.get("players")
    if isinstance(players, list):
        return players
    return []


def _extract_waiting_for_teammates(state: dict[str, Any] | None) -> bool:
    st = state or {}
    mp = (st.get("run") or {}).get("multiplayer") or {}
    if mp.get("waiting_for_teammates_end_turn") is True:
        return True
    combat = st.get("combat") or {}
    if combat.get("waiting_for_teammates_end_turn") is True:
        return True
    return False


def _extract_local_ended_turn(state: dict[str, Any] | None) -> bool:
    st = state or {}
    run_obj = st.get("run") or {}
    for pl in run_obj.get("players") or []:
        if pl.get("is_local") and pl.get("ended_turn") is not None:
            return bool(pl["ended_turn"])
    mp = run_obj.get("multiplayer") or {}
    local_net_id = mp.get("local_net_id")
    for entry in mp.get("combat_ready_to_end_turn") or []:
        if local_net_id is not None and entry.get("net_id") == local_net_id:
            return bool(entry.get("ended_turn"))
    combat_player = (st.get("combat") or {}).get("player") or {}
    if combat_player.get("ended_turn") is not None:
        return bool(combat_player["ended_turn"])
    return _extract_waiting_for_teammates(st)


def _extract_map_votes(state: dict[str, Any] | None) -> list[Any]:
    mp = ((state or {}).get("run") or {}).get("multiplayer") or {}
    votes = mp.get("map_votes")
    if isinstance(votes, list):
        return votes
    if isinstance(votes, dict):
        return list(votes.items())
    return []


async def _poll_until(
    fn: Any,
    *,
    timeout_s: float = 15.0,
    interval_s: float = 0.4,
) -> tuple[bool, Any]:
    deadline = time.monotonic() + timeout_s
    last_val = None
    while True:
        ok, val = await fn()
        last_val = val
        if ok:
            return True, val
        if time.monotonic() >= deadline:
            return False, last_val
        await asyncio.sleep(interval_s)


async def _ensure_instance(
    *,
    label: str,
    port: int,
    cfg: ServerConfig,
    proc_mgr: ProcessManager,
    bridge: BridgeClient,
    no_launch: bool,
    renderer: str,
    launch_timeout: float,
    settings_backed_up: list[bool],
) -> tuple[dict[str, Any], int | None]:
    health = await bridge.health(timeout_s=2.5)
    if health.get("ok") and (health.get("data") or {}).get("ready"):
        log_coop("INIT", f"{label} already ready on port {port} (PID={health['data'].get('pid')})")
        return health["data"], None

    if no_launch:
        raise RuntimeError(f"{label} bridge not reachable on port {port} and --no-launch was set.")

    if not settings_backed_up[0]:
        settings_path = cfg.resolve_settings_path()
        if settings_path.is_file():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            shutil.copy2(settings_path, settings_path.with_name(f"{settings_path.name}.coop_bak.{stamp}"))
            proc_mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", source="mods_directory", enabled=True, backup=False)
        settings_backed_up[0] = True

    log_coop("LAUNCH", f"Launching {label} on bridge_port={port} (renderer={renderer})...")
    launch_res = proc_mgr.launch(
        renderer=renderer,
        windowed=True,
        skip_intro=True,
        width=960,
        height=540,
        bridge_port=port,
        allow_multiple=True,
    )
    if not launch_res.get("ok"):
        raise RuntimeError(f"Failed to launch {label}: {launch_res}")

    pid = int(launch_res["pid"]) if launch_res.get("pid") else None
    ready = await bridge.wait_for_health(
        timeout_s=launch_timeout,
        require_ready=True,
        is_process_alive=(lambda: is_pid_running(pid)) if pid else None,
    )
    if not ready.get("ok"):
        raise RuntimeError(f"{label} (PID={pid}) bridge on port {port} did not become ready: {ready.get('error')}")
    log_coop("LAUNCH", f"{label} ready! PID={ready['data'].get('pid')} | port={port}")
    return ready["data"], pid


def _extract_log_errors(logs_res: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Extract error entries from GET /logs, recording an explicit error if the audit call itself failed."""
    if not logs_res.get("ok"):
        return [
            {
                "category": "Sts2McpBridge.LogAudit",
                "level": "error",
                "message": f"{source} GET /logs audit failed: {logs_res.get('error') or 'unknown error'}",
            }
        ]
    entries = (logs_res.get("data") or {}).get("entries")
    if not isinstance(entries, list):
        return [
            {
                "category": "Sts2McpBridge.LogAudit",
                "level": "error",
                "message": f"{source} GET /logs returned malformed response (missing entries list).",
            }
        ]
    return entries


async def _resolve_card_select_overlay(bridge: BridgeClient, label: str, state: dict[str, Any]) -> dict[str, Any]:
    """Resolve any active hand_select / card_select / card_choice overlay cleanly."""
    cur = state
    for _ in range(3):
        overlay = cur.get("overlay") or {}
        ov_type = overlay.get("type")
        if ov_type not in ("hand_select", "card_select", "card_choice"):
            break
        options = [o for o in (overlay.get("options") or []) if o.get("enabled", True)]
        min_sel = max(0, int(overlay.get("min_select") or 0))
        max_sel = max(min_sel, int(overlay.get("max_select") or max(1, min_sel)))
        selected = {int(i) for i in (overlay.get("selected_indices") or [])}

        if options:
            target_n = min(max(1, min_sel), max_sel, len(options))
            if len(selected) >= target_n:
                res = await bridge.act(
                    action="choose_cards",
                    params={"indices": [], "confirm": True},
                    wait_for_idle=True,
                    timeout_ms=10000,
                    return_state="standard",
                )
            else:
                remaining = [o for o in options if int(o["index"]) not in selected] or options
                need = max(1, target_n - len(selected))
                pick_indices = [int(o["index"]) for o in remaining[:need]]
                log_coop("OVERLAY", f"{label} resolving {ov_type}: choose_cards({pick_indices})")
                res = await bridge.act(
                    action="choose_cards",
                    params={"indices": pick_indices, "confirm": True},
                    wait_for_idle=True,
                    timeout_ms=10000,
                    return_state="standard",
                )
        elif overlay.get("can_proceed"):
            res = await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="standard")
        elif overlay.get("can_skip"):
            res = await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000, return_state="standard")
        elif overlay.get("can_cancel"):
            res = await bridge.act(
                action="choose_cards",
                params={"indices": [], "cancel": True},
                wait_for_idle=True,
                timeout_ms=10000,
                return_state="standard",
            )
        else:
            break

        next_st = (res.get("data") or {}).get("state") if res.get("ok") else None
        if next_st is None:
            st_env = await bridge.state(detail="standard")
            next_st = st_env.get("data") if st_env.get("ok") else None
        if not next_st:
            break
        cur = next_st
    return cur


async def _advance_single_peer_to_map(bridge: BridgeClient, label: str, state: dict[str, Any]) -> None:
    """Perform one safe step on a peer to progress through Neow/event/dialogue toward the map."""
    screen = state.get("screen") or "unknown"
    overlay = state.get("overlay") or {}
    ov_type = overlay.get("type")
    options = [o for o in (overlay.get("options") or []) if o.get("enabled", True)]

    if screen == "map":
        return
    if not state.get("is_idle", True):
        await bridge.act(action="wait_idle", params={"timeout_ms": 5000}, wait_for_idle=True, timeout_ms=8000, return_state="none")
        return

    if ov_type == "dialogue":
        await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="none")
        return

    if ov_type in ("hand_select", "card_select", "card_choice"):
        if overlay.get("can_skip") and int(overlay.get("min_select") or 0) == 0:
            await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000, return_state="none")
        else:
            await _resolve_card_select_overlay(bridge, label, state)
        return

    if ov_type == "card_reward":
        if overlay.get("can_skip"):
            await bridge.act(action="skip", wait_for_idle=True, timeout_ms=10000, return_state="none")
        elif options:
            await bridge.act(
                action="choose_cards",
                params={"indices": [int(options[0]["index"])], "confirm": True},
                wait_for_idle=True,
                timeout_ms=10000,
                return_state="none",
            )
        elif overlay.get("can_proceed"):
            await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="none")
        return

    if screen == "event" or ov_type == "event":
        non_proc = [o for o in options if not (o.get("metadata") or {}).get("is_proceed")]
        if non_proc:
            # Prefer a simple, non-modal bonus (gold / max hp / heal) to avoid extra card pick modals
            def _rank(o: dict[str, Any]) -> int:
                txt = f"{o.get('label', '')} {o.get('description', '')}".lower()
                if any(k in txt for k in ("gold", "max hp", "heal", "potion", "relic")):
                    return 0
                if any(k in txt for k in ("upgrade", "remove", "transform", "choose")):
                    return 2
                return 1

            chosen = sorted(non_proc, key=_rank)[0]
            log_coop("EVENT", f"{label} choosing option [{chosen['index']}] {chosen.get('label')}")
            await bridge.act(
                action="choose_option",
                params={"index": int(chosen["index"])},
                wait_for_idle=True,
                timeout_ms=12000,
                return_state="none",
            )
            return
        if overlay.get("can_proceed"):
            await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="none")
            return
        if options:
            await bridge.act(
                action="choose_option",
                params={"index": int(options[0]["index"])},
                wait_for_idle=True,
                timeout_ms=10000,
                return_state="none",
            )
            return

    if overlay.get("can_proceed"):
        await bridge.act(action="proceed", wait_for_idle=True, timeout_ms=10000, return_state="none")
    elif state.get("in_run") and not state.get("in_combat") and screen != "map":
        await bridge.act(action="open_map", wait_for_idle=True, timeout_ms=10000, return_state="none")


async def _play_one_playable_card(bridge: BridgeClient, label: str) -> dict[str, Any]:
    """Attempt to play one legal card in combat (resolving any triggered hand_select overlay)."""
    st_env = await bridge.state(detail="standard")
    st = st_env.get("data") if st_env.get("ok") else {}
    if (st.get("overlay") or {}).get("type") in ("hand_select", "card_select", "card_choice"):
        st = await _resolve_card_select_overlay(bridge, label, st)
    legal = st.get("legal_actions") or []
    play_acts = [a for a in legal if a.get("action") == "play_card"]
    if not play_acts:
        return {"played": False, "reason": "no_playable_card"}

    pick = play_acts[0]
    params = dict(pick.get("params") or {})
    res = await bridge.act(
        action="play_card",
        params=params,
        wait_for_idle=True,
        timeout_ms=12000,
        return_state="standard",
    )
    ok = bool(res.get("ok"))
    log_coop("COMBAT", f"{label} play_card({params}) -> ok={ok}")
    after_state = (res.get("data") or {}).get("state") if ok else None
    if after_state is None and ok:
        poll = await bridge.state(detail="standard")
        after_state = poll.get("data") if poll.get("ok") else None
    if after_state and (after_state.get("overlay") or {}).get("type") in ("hand_select", "card_select", "card_choice"):
        await _resolve_card_select_overlay(bridge, label, after_state)
    return {"played": ok, "params": params, "label": pick.get("label")}


async def run_coop_dual_test(args: argparse.Namespace) -> int:
    host_cfg = ServerConfig(bridge_port=args.host_port)
    client_cfg = ServerConfig(bridge_port=args.client_port)
    proc_mgr = ProcessManager(host_cfg)

    host_bridge = BridgeClient(host_cfg.bridge_url, timeout_s=25.0)
    client_bridge = BridgeClient(client_cfg.bridge_url, timeout_s=25.0)

    launched_pids: list[int] = []
    checks: list[CheckResult] = []
    settings_backed_up = [False]
    timescale_changed = False
    t_all = time.monotonic()

    def record(name: str, passed: bool, started: float, message: str, details: dict[str, Any] | None = None) -> None:
        rec = CheckResult(
            name=name,
            passed=passed,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            message=message,
            details=details,
        )
        checks.append(rec)
        log_coop("PASS" if passed else "FAIL", f"[{name}] {message} ({rec.elapsed_ms} ms)")

    host_baseline_seq = 0
    client_baseline_seq = 0
    host_health: dict[str, Any] = {}
    client_health: dict[str, Any] = {}

    try:
        # ------------------------------------------------------------------
        # 0. Launch or attach to both STS2 instances
        # ------------------------------------------------------------------
        t0 = time.monotonic()
        host_health, host_pid = await _ensure_instance(
            label="Host",
            port=args.host_port,
            cfg=host_cfg,
            proc_mgr=proc_mgr,
            bridge=host_bridge,
            no_launch=args.no_launch,
            renderer=args.renderer,
            launch_timeout=args.launch_timeout,
            settings_backed_up=settings_backed_up,
        )
        if host_pid is not None:
            launched_pids.append(host_pid)

        client_health, client_pid = await _ensure_instance(
            label="Client",
            port=args.client_port,
            cfg=client_cfg,
            proc_mgr=proc_mgr,
            bridge=client_bridge,
            no_launch=args.no_launch,
            renderer=args.renderer,
            launch_timeout=args.launch_timeout,
            settings_backed_up=settings_backed_up,
        )
        if client_pid is not None:
            launched_pids.append(client_pid)

        record(
            "dual_bridge_ready",
            True,
            t0,
            f"Host PID={host_health.get('pid')} (:{args.host_port}), Client PID={client_health.get('pid')} (:{args.client_port})",
            {"host_pid": host_health.get("pid"), "client_pid": client_health.get("pid")},
        )

        h_log_base, c_log_base = await asyncio.gather(
            host_bridge.logs(since_seq=0, limit=1),
            client_bridge.logs(since_seq=0, limit=1),
        )
        host_baseline_seq = int(((h_log_base.get("data") or {}).get("latest_seq")) or 0)
        client_baseline_seq = int(((c_log_base.get("data") or {}).get("latest_seq")) or 0)

        if args.timescale and abs(args.timescale - 1.0) > 1e-3:
            ts_h, ts_c = await asyncio.gather(
                host_bridge.debug_helper("set_timescale", params={"scale": float(args.timescale)}),
                client_bridge.debug_helper("set_timescale", params={"scale": float(args.timescale)}),
            )
            timescale_changed = bool(ts_h.get("ok") or ts_c.get("ok"))

        # Clean up any leftover runs before hosting
        for br in (client_bridge, host_bridge):
            st = await br.state(detail="summary")
            if st.get("ok") and (st.get("data") or {}).get("in_run"):
                await br.act(action="abandon_run", wait_for_idle=True, timeout_ms=12000, return_state="none")

        # ------------------------------------------------------------------
        # 1. Host opens local ENet Co-op lobby
        # ------------------------------------------------------------------
        t1 = time.monotonic()
        host_res = await host_bridge.debug_helper(
            "coop_host",
            params={
                "port": args.enet_port,
                "character_id": args.host_character,
                "seed": args.seed,
                "should_save": False,
            },
            wait_for_idle=True,
            timeout_ms=20000,
        )
        ok_host = bool(host_res.get("ok"))
        record(
            "coop_host",
            ok_host,
            t1,
            f"Host lobby on ENet :{args.enet_port} ({args.host_character}, seed={args.seed}, should_save=False)"
            if ok_host
            else f"coop_host failed: {host_res.get('error')}",
            {"response": host_res.get("data") if ok_host else host_res.get("error")},
        )
        if not ok_host:
            return 1

        # ------------------------------------------------------------------
        # 2. Client joins local ENet Co-op lobby
        # ------------------------------------------------------------------
        t2 = time.monotonic()
        join_res = await client_bridge.debug_helper(
            "coop_join",
            params={
                "host": "127.0.0.1",
                "port": args.enet_port,
                "net_id": args.client_net_id,
                "character_id": args.client_character,
                "should_save": False,
            },
            wait_for_idle=True,
            timeout_ms=20000,
        )
        ok_join = bool(join_res.get("ok"))
        record(
            "coop_join",
            ok_join,
            t2,
            f"Client joined 127.0.0.1:{args.enet_port} (net_id={args.client_net_id}, {args.client_character})"
            if ok_join
            else f"coop_join failed: {join_res.get('error')}",
            {"response": join_res.get("data") if ok_join else join_res.get("error")},
        )
        if not ok_join:
            return 1

        # ------------------------------------------------------------------
        # 3. Verify coop_lobby state with 2 players on BOTH instances
        # ------------------------------------------------------------------
        t3 = time.monotonic()

        async def _check_lobby() -> tuple[bool, dict[str, Any]]:
            hs, cs = await asyncio.gather(
                host_bridge.state(detail="standard"),
                client_bridge.state(detail="standard"),
            )
            hd = hs.get("data") or {}
            cd = cs.get("data") or {}
            hp = _lobby_players(hd)
            cp = _lobby_players(cd)
            ok = (
                hd.get("screen") == "coop_lobby"
                and cd.get("screen") == "coop_lobby"
                and len(hp) == 2
                and len(cp) == 2
            )
            return ok, {
                "host_screen": hd.get("screen"),
                "client_screen": cd.get("screen"),
                "host_players": len(hp),
                "client_players": len(cp),
            }

        ok_lobby, lobby_info = await _poll_until(_check_lobby, timeout_s=15.0)
        record(
            "coop_lobby_two_players",
            ok_lobby,
            t3,
            f"Both peers see coop_lobby with 2 players ({lobby_info})",
            lobby_info,
        )
        if not ok_lobby:
            return 1

        # ------------------------------------------------------------------
        # 4. Both ready up and wait_for(in_run=True)
        # ------------------------------------------------------------------
        t4 = time.monotonic()
        r_host, r_client = await asyncio.gather(
            host_bridge.debug_helper("coop_ready", params={"ready": True}, wait_for_idle=False, timeout_ms=15000),
            client_bridge.debug_helper("coop_ready", params={"ready": True}, wait_for_idle=False, timeout_ms=15000),
        )
        if not (r_host.get("ok") and r_client.get("ok")):
            record(
                "coop_ready_and_start",
                False,
                t4,
                f"coop_ready failed: host={r_host.get('error')} client={r_client.get('error')}",
            )
            return 1

        w_host, w_client = await asyncio.gather(
            host_bridge.act(
                action="wait_for",
                params={"in_run": True, "is_idle": True, "timeout_ms": 25000},
                wait_for_idle=False,
                timeout_ms=30000,
                return_state="standard",
            ),
            client_bridge.act(
                action="wait_for",
                params={"in_run": True, "is_idle": True, "timeout_ms": 25000},
                wait_for_idle=False,
                timeout_ms=30000,
                return_state="standard",
            ),
        )
        ok_start = bool(w_host.get("ok") and w_client.get("ok"))
        record(
            "coop_ready_and_start",
            ok_start,
            t4,
            "Both peers transitioned into active Co-op run"
            if ok_start
            else f"wait_for(in_run=True) failed: host={w_host.get('error')} client={w_client.get('error')}",
        )
        if not ok_start:
            return 1

        # ------------------------------------------------------------------
        # 5. Verify run.is_multiplayer, len(run.players)==2, net_type Host/Client
        # ------------------------------------------------------------------
        t5 = time.monotonic()
        hs_env, cs_env = await asyncio.gather(
            host_bridge.state(detail="standard"),
            client_bridge.state(detail="standard"),
        )
        h_state = hs_env.get("data") or {}
        c_state = cs_env.get("data") or {}
        h_run = h_state.get("run") or {}
        c_run = c_state.get("run") or {}
        h_net = str((h_run.get("multiplayer") or {}).get("net_type") or "")
        c_net = str((c_run.get("multiplayer") or {}).get("net_type") or "")

        mp_ok = (
            bool(h_run.get("is_multiplayer"))
            and bool(c_run.get("is_multiplayer"))
            and len(h_run.get("players") or []) == 2
            and len(c_run.get("players") or []) == 2
            and "host" in h_net.lower()
            and "client" in c_net.lower()
        )
        mp_details = {
            "host_is_multiplayer": h_run.get("is_multiplayer"),
            "host_players_count": len(h_run.get("players") or []),
            "host_net_type": h_net,
            "client_is_multiplayer": c_run.get("is_multiplayer"),
            "client_players_count": len(c_run.get("players") or []),
            "client_net_type": c_net,
        }
        record(
            "verify_multiplayer_run_state",
            mp_ok,
            t5,
            f"Host net_type={h_net} ({mp_details['host_players_count']}p), Client net_type={c_net} ({mp_details['client_players_count']}p)",
            mp_details,
        )
        if not mp_ok:
            return 1

        # ------------------------------------------------------------------
        # 6. Coordinate through Neow/event -> Map -> Co-op map voting -> Combat
        # ------------------------------------------------------------------
        t6 = time.monotonic()
        reached_map = False
        for _ in range(25):
            hs_env, cs_env = await asyncio.gather(
                host_bridge.state(detail="standard"),
                client_bridge.state(detail="standard"),
            )
            h_state = hs_env.get("data") or {}
            c_state = cs_env.get("data") or {}
            if h_state.get("screen") == "map" and c_state.get("screen") == "map":
                reached_map = True
                break
            await asyncio.gather(
                _advance_single_peer_to_map(host_bridge, "Host", h_state),
                _advance_single_peer_to_map(client_bridge, "Client", c_state),
            )
            await asyncio.sleep(0.35)

        if not reached_map:
            record(
                "coop_map_voting_and_enter_combat",
                False,
                t6,
                f"Did not reach map on both peers (host={h_state.get('screen')}, client={c_state.get('screen')})",
            )
            return 1

        avail_nodes = (h_state.get("map") or {}).get("available_nodes") or []
        if not avail_nodes:
            record("coop_map_voting_and_enter_combat", False, t6, "No available_nodes on Host map screen.")
            return 1

        # Prefer a monster node so voting enters combat directly
        monster_node = next(
            (n for n in avail_nodes if str(n.get("type") or "").lower() == "monster"),
            avail_nodes[0],
        )
        target_col = int(monster_node["col"])
        target_row = int(monster_node["row"])
        log_coop("MAP", f"Host voting for node ({target_col},{target_row}) type={monster_node.get('type')}")

        hv_res = await host_bridge.act(
            action="map_move",
            params={"col": target_col, "row": target_row},
            wait_for_idle=True,
            timeout_ms=15000,
            return_state="standard",
        )
        if not hv_res.get("ok"):
            record("coop_map_voting_and_enter_combat", False, t6, f"Host map_move vote failed: {hv_res.get('error')}")
            return 1

        async def _check_votes() -> tuple[bool, dict[str, Any]]:
            hs, cs = await asyncio.gather(
                host_bridge.state(detail="standard"),
                client_bridge.state(detail="standard"),
            )
            h_votes = _extract_map_votes(hs.get("data"))
            c_votes = _extract_map_votes(cs.get("data"))
            return (len(h_votes) >= 1 and len(c_votes) >= 1), {
                "host_map_votes": h_votes,
                "client_map_votes": c_votes,
            }

        votes_ok, vote_info = await _poll_until(_check_votes, timeout_s=8.0, interval_s=0.3)
        if not votes_ok:
            record(
                "coop_map_voting_and_enter_combat",
                False,
                t6,
                f"Host vote was not reflected in run.multiplayer.map_votes on both peers: {vote_info}",
                vote_info,
            )
            return 1

        log_coop("MAP", f"Verified map_votes synced on both peers; Client voting ({target_col},{target_row})...")
        cv_res = await client_bridge.act(
            action="map_move",
            params={"col": target_col, "row": target_row},
            wait_for_idle=True,
            timeout_ms=15000,
            return_state="standard",
        )
        if not cv_res.get("ok"):
            record("coop_map_voting_and_enter_combat", False, t6, f"Client map_move vote failed: {cv_res.get('error')}")
            return 1

        async def _check_combat() -> tuple[bool, dict[str, Any]]:
            hs, cs = await asyncio.gather(
                host_bridge.state(detail="standard"),
                client_bridge.state(detail="standard"),
            )
            hd = hs.get("data") or {}
            cd = cs.get("data") or {}
            ok = (
                bool(hd.get("in_combat"))
                and bool(cd.get("in_combat"))
                and hd.get("screen") == "combat"
                and cd.get("screen") == "combat"
                and bool(hd.get("is_idle"))
                and bool(cd.get("is_idle"))
            )
            return ok, {"host_screen": hd.get("screen"), "client_screen": cd.get("screen")}

        in_combat_ok, combat_info = await _poll_until(_check_combat, timeout_s=20.0, interval_s=0.4)
        record(
            "coop_map_voting_and_enter_combat",
            in_combat_ok,
            t6,
            f"Co-op map vote ({target_col},{target_row}) synced and entered combat on both peers"
            if in_combat_ok
            else f"Failed to enter combat after map vote: {combat_info}",
            {"target_coord": {"col": target_col, "row": target_row}, **vote_info, **combat_info},
        )
        if not in_combat_ok:
            return 1

        # ------------------------------------------------------------------
        # 7. Combat turn sync: end_turn -> waiting -> undo_end_turn -> both play & end_turn -> round >= 2
        # ------------------------------------------------------------------
        t7 = time.monotonic()

        # 7a. Host calls end_turn -> waiting_for_teammates_end_turn == True
        et_host = await host_bridge.act(
            action="end_turn",
            wait_for_idle=True,
            timeout_ms=15000,
            return_state="standard",
        )
        if not et_host.get("ok"):
            record("coop_combat_turn_sync", False, t7, f"Host end_turn failed: {et_host.get('error')}")
            return 1

        async def _check_waiting() -> tuple[bool, dict[str, Any]]:
            hs = await host_bridge.state(detail="standard")
            hd = hs.get("data") or {}
            waiting = _extract_waiting_for_teammates(hd)
            ended = _extract_local_ended_turn(hd)
            return waiting, {"waiting_for_teammates_end_turn": waiting, "ended_turn": ended, "round": (hd.get("combat") or {}).get("round")}

        waiting_ok, wait_info = await _poll_until(_check_waiting, timeout_s=6.0, interval_s=0.25)
        if not waiting_ok:
            record(
                "coop_combat_turn_sync",
                False,
                t7,
                f"Expected waiting_for_teammates_end_turn=True after Host end_turn, got {wait_info}",
                wait_info,
            )
            return 1
        log_coop("COMBAT", f"Host waiting_for_teammates_end_turn=True verified ({wait_info})")

        # 7b. Host calls undo_end_turn -> ended_turn == False
        undo_res = await host_bridge.act(
            action="undo_end_turn",
            wait_for_idle=True,
            timeout_ms=15000,
            return_state="standard",
        )
        if not undo_res.get("ok"):
            record("coop_combat_turn_sync", False, t7, f"Host undo_end_turn failed: {undo_res.get('error')}")
            return 1

        async def _check_undone() -> tuple[bool, dict[str, Any]]:
            hs = await host_bridge.state(detail="standard")
            hd = hs.get("data") or {}
            ended = _extract_local_ended_turn(hd)
            waiting = _extract_waiting_for_teammates(hd)
            return (not ended and not waiting), {"ended_turn": ended, "waiting_for_teammates_end_turn": waiting}

        undone_ok, undo_info = await _poll_until(_check_undone, timeout_s=6.0, interval_s=0.25)
        if not undone_ok:
            record(
                "coop_combat_turn_sync",
                False,
                t7,
                f"Expected ended_turn=False after undo_end_turn, got {undo_info}",
                undo_info,
            )
            return 1
        log_coop("COMBAT", f"Host undo_end_turn verified ({undo_info})")

        # 7c. Both play a card (if playable) and end_turn -> round >= 2
        h_play, c_play = await asyncio.gather(
            _play_one_playable_card(host_bridge, "Host"),
            _play_one_playable_card(client_bridge, "Client"),
        )
        et_h2, et_c2 = await asyncio.gather(
            host_bridge.act(action="end_turn", wait_for_idle=False, timeout_ms=15000, return_state="none"),
            client_bridge.act(action="end_turn", wait_for_idle=False, timeout_ms=15000, return_state="none"),
        )
        if not (et_h2.get("ok") and et_c2.get("ok")):
            record(
                "coop_combat_turn_sync",
                False,
                t7,
                f"Synchronized end_turn failed: host={et_h2.get('error')} client={et_c2.get('error')}",
            )
            return 1

        async def _check_round_2() -> tuple[bool, dict[str, Any]]:
            hs, cs = await asyncio.gather(
                host_bridge.state(detail="standard"),
                client_bridge.state(detail="standard"),
            )
            hd = hs.get("data") or {}
            cd = cs.get("data") or {}
            h_round = int((hd.get("combat") or {}).get("round") or 0)
            c_round = int((cd.get("combat") or {}).get("round") or 0)
            ok = (h_round >= 2 and c_round >= 2) or (not hd.get("in_combat") and not cd.get("in_combat"))
            return ok, {
                "host_round": h_round,
                "client_round": c_round,
                "host_in_combat": hd.get("in_combat"),
                "client_in_combat": cd.get("in_combat"),
            }

        round_ok, round_info = await _poll_until(_check_round_2, timeout_s=20.0, interval_s=0.4)
        record(
            "coop_combat_turn_sync",
            round_ok,
            t7,
            f"Verified end_turn wait -> undo_end_turn -> synchronized turn advance ({round_info})"
            if round_ok
            else f"Turn did not advance to round >= 2 cleanly: {round_info}",
            {
                "wait_info": wait_info,
                "undo_info": undo_info,
                "host_card": h_play,
                "client_card": c_play,
                "round_info": round_info,
            },
        )
        if not round_ok:
            return 1

        # ------------------------------------------------------------------
        # 8. Zero runtime/bridge errors audit on BOTH instances
        # ------------------------------------------------------------------
        t8 = time.monotonic()
        h_logs, c_logs = await asyncio.gather(
            host_bridge.logs(since_seq=host_baseline_seq, limit=300, level="error,exception"),
            client_bridge.logs(since_seq=client_baseline_seq, limit=300, level="error,exception"),
        )
        h_errs = _extract_log_errors(h_logs, "Host")
        c_errs = _extract_log_errors(c_logs, "Client")
        errs_ok = len(h_errs) == 0 and len(c_errs) == 0
        record(
            "zero_errors_both_peers",
            errs_ok,
            t8,
            f"Host errors={len(h_errs)}, Client errors={len(c_errs)}",
            {"host_errors": h_errs[:10], "client_errors": c_errs[:10]},
        )
        return 0 if all(c.passed for c in checks) else 1

    except Exception as exc:
        log_coop("FAIL", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        checks.append(
            CheckResult(
                name="unhandled_exception",
                passed=False,
                elapsed_ms=0,
                message=f"{type(exc).__name__}: {exc}",
            )
        )
        return 1

    finally:
        should_stop = bool(args.stop_on_exit) or (len(launched_pids) > 0 and not args.keep_running)

        try:
            if timescale_changed and not should_stop:
                await asyncio.gather(
                    host_bridge.debug_helper("set_timescale", params={"scale": 1.0}),
                    client_bridge.debug_helper("set_timescale", params={"scale": 1.0}),
                    return_exceptions=True,
                )
        except Exception:
            pass

        # Clean disconnect / abandon run on both instances
        for label, br in (("Client", client_bridge), ("Host", host_bridge)):
            try:
                await br.debug_helper("coop_disconnect", wait_for_idle=False, timeout_ms=5000)
            except Exception:
                pass
            try:
                st = await br.state(detail="summary")
                if st.get("ok") and (st.get("data") or {}).get("in_run"):
                    await br.act(action="abandon_run", wait_for_idle=True, timeout_ms=10000, return_state="none")
                    log_coop("CLEANUP", f"{label} abandoned unsaved run")
            except Exception:
                pass

        await asyncio.gather(host_bridge.aclose(), client_bridge.aclose(), return_exceptions=True)

        if should_stop:
            if launched_pids:
                for pid in launched_pids:
                    log_coop("CLEANUP", f"Stopping launched SlayTheSpire2.exe PID={pid}...")
                    try:
                        await proc_mgr.stop(pid=pid, timeout_s=10.0)
                    except Exception:
                        pass
            elif args.stop_on_exit:
                log_coop("CLEANUP", "Stopping all running SlayTheSpire2.exe instances...")
                try:
                    await proc_mgr.stop(timeout_s=10.0)
                except Exception:
                    pass

        report = {
            "passed": len(checks) > 0 and all(c.passed for c in checks),
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "elapsed_s": round(time.monotonic() - t_all, 2),
            "config": {
                "host_port": args.host_port,
                "client_port": args.client_port,
                "enet_port": args.enet_port,
                "host_character": args.host_character,
                "client_character": args.client_character,
                "client_net_id": args.client_net_id,
                "seed": args.seed,
                "timescale": args.timescale,
            },
            "host_game_version": host_health.get("game_version"),
            "client_game_version": client_health.get("game_version"),
            "checks_passed": sum(1 for c in checks if c.passed),
            "checks_total": len(checks),
            "checks": [asdict(c) for c in checks],
        }
        out_path = Path(args.output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log_coop(
            "REPORT",
            f"Overall={'PASS' if report['passed'] else 'FAIL'} "
            f"({report['checks_passed']}/{report['checks_total']} checks) -> {out_path}",
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Automated dual-instance local ENet Co-op end-to-end verification test for STS2 MCP."
    )
    parser.add_argument("--host-port", type=int, default=15526, help="Bridge HTTP port for Host instance (default: 15526).")
    parser.add_argument("--client-port", type=int, default=15527, help="Bridge HTTP port for Client instance (default: 15527).")
    parser.add_argument("--enet-port", type=int, default=33771, help="Local ENet UDP port for Co-op lobby (default: 33771).")
    parser.add_argument("--host-character", default="IRONCLAD", help="Host character ID (default: IRONCLAD).")
    parser.add_argument("--client-character", default="DEFECT", help="Client character ID (default: DEFECT).")
    parser.add_argument("--client-net-id", type=int, default=1001, help="ENet net_id for Client peer (default: 1001).")
    parser.add_argument("--seed", default="COOPTEST01", help="Deterministic Co-op run seed (default: COOPTEST01).")
    parser.add_argument("--timescale", type=float, default=3.0, help="Engine timescale on both instances (default: 3.0).")
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Attach to two already-running STS2 bridges instead of launching instances.",
    )
    parser.add_argument(
        "--stop-on-exit",
        action="store_true",
        help="Stop STS2 instances on exit (launched instances are always stopped unless --keep-running is set).",
    )
    parser.add_argument(
        "--keep-running",
        action="store_true",
        help="Keep instances launched by this script running on exit (ignored if --stop-on-exit is passed).",
    )
    parser.add_argument(
        "--renderer",
        choices=["vulkan", "d3d12", "opengl3"],
        default="vulkan",
        help="Godot renderer when launching instances (default: vulkan).",
    )
    parser.add_argument("--launch-timeout", type=float, default=90.0, help="Bridge readiness timeout in seconds.")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Output JSON report path (default: reports/coop/coop_dual_test.json).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return asyncio.run(run_coop_dual_test(args))


if __name__ == "__main__":
    sys.exit(main())
