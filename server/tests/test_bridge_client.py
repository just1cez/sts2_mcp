"""Unit tests for BridgeClient covering all 10 protocol endpoints and error handling."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from sts2_mcp.bridge_client import BridgeClient


def _make_mock_client(handler) -> BridgeClient:
    return BridgeClient("http://127.0.0.1:15526", transport=httpx.MockTransport(handler))


async def test_all_protocol_endpoints_request_and_response() -> None:
    recorded: list[tuple[str, str, dict[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, request.url.path, dict(request.url.params), body))

        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"ready": True, "screen": "main_menu", "pid": 999}, "state_version": 1, "error": None},
            )
        if request.url.path == "/logs":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"entries": [], "latest_seq": 5, "has_more": False}, "state_version": 1, "error": None},
            )
        if request.url.path == "/state":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"screen": "combat", "is_idle": True, "legal_actions": []}, "state_version": 4, "error": None},
            )
        if request.url.path == "/act":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"results": [{"index": 0, "ok": True}], "settled": True}, "state_version": 5, "error": None},
            )
        if request.url.path == "/debug/console":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"command": body["command"], "success": True, "output": "ok"}, "state_version": 6, "error": None},
            )
        if request.url.path == "/debug/helper":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"helper": body["helper"], "message": "done"}, "state_version": 7, "error": None},
            )
        if request.url.path == "/catalog":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"kind": request.url.params["kind"], "items": [{"id": "CARD.ICE_BOLT", "name": "冰箭"}]}, "state_version": 7, "error": None},
            )
        if request.url.path == "/scene":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"root_path": "/root", "node_count": 1, "tree": {"name": "root"}}, "state_version": 7, "error": None},
            )
        if request.url.path == "/scene/set":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"path": body["path"], "property": body["property"], "new_value": body["value"]}, "state_version": 7, "error": None},
            )
        if request.url.path == "/screenshot":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"path": body["path"], "width": 1280, "height": 720, "bytes": 100}, "state_version": 7, "error": None},
            )
        return httpx.Response(404, json={"ok": False, "data": None, "state_version": 0, "error": {"code": "NOT_FOUND", "message": "nope"}})

    client = _make_mock_client(handler)
    try:
        assert (await client.health())["data"]["ready"] is True
        assert (await client.logs(since_seq=2, limit=50, level="error", contains="ice"))["data"]["latest_seq"] == 5
        assert (await client.state(detail="full"))["state_version"] == 4
        assert (await client.act(action="play_card", params={"card_index": 0}, expected_state_version=4))["state_version"] == 5
        assert (await client.act(actions=[{"action": "end_turn", "params": {}}]))["ok"] is True
        assert (await client.debug_console("card STRIKE_IRONCLAD"))["data"]["success"] is True
        assert (await client.debug_helper("set_timescale", params={"scale": 2.0}))["data"]["helper"] == "set_timescale"
        cat = await client.catalog("cards", query="ice", mod_only=True, limit=25, offset=0)
        assert cat["data"]["items"][0]["name"] == "冰箭"
        assert (await client.scene(path="/root/NGame", max_depth=4, filter_text="Spine", visible_only=True))["ok"] is True
        assert (await client.scene_set(path="/root/NGame/UI", property_name="visible", value=False))["data"]["new_value"] is False
        assert (await client.screenshot(path="C:/tmp/test.png", max_width=800))["data"]["width"] == 1280
    finally:
        await client.aclose()

    # Check exact query params & bodies for key endpoints
    assert recorded[1][1] == "/logs"
    assert recorded[1][2] == {"since_seq": "2", "limit": "50", "level": "error", "contains": "ice"}
    assert recorded[3][3]["action"] == "play_card"
    assert recorded[3][3]["expected_state_version"] == 4
    assert recorded[4][3]["actions"] == [{"action": "end_turn", "params": {}}]
    assert recorded[7][2]["mod_only"] == "true"
    assert recorded[8][2]["filter"] == "Spine"
    assert recorded[8][2]["visible_only"] == "true"


async def test_v1_1_endpoints_snapshots_diagnose_and_screenshot_crop() -> None:
    recorded: list[tuple[str, str, dict[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, request.url.path, dict(request.url.params), body))

        if request.url.path == "/snapshot/save":
            return httpx.Response(200, json={"ok": True, "data": {"name": body["name"], "bytes": 1234}, "state_version": 8, "error": None})
        if request.url.path == "/snapshot/load":
            return httpx.Response(200, json={"ok": True, "data": {"name": body["name"], "loaded": True, "settled": True}, "state_version": 9, "error": None})
        if request.url.path == "/snapshot/list":
            return httpx.Response(200, json={"ok": True, "data": {"count": 1, "snapshots": [{"name": "cp1"}]}, "state_version": 9, "error": None})
        if request.url.path == "/snapshot" and request.method == "DELETE":
            return httpx.Response(200, json={"ok": True, "data": {"name": request.url.params["name"], "deleted": True}, "state_version": 9, "error": None})
        if request.url.path == "/mod/diagnose":
            return httpx.Response(200, json={"ok": True, "data": {"mod_id": request.url.params.get("mod_id"), "healthy": True, "issue_count": 0}, "state_version": 9, "error": None})
        if request.url.path == "/screenshot":
            return httpx.Response(200, json={"ok": True, "data": {"path": body["path"], "width": 320, "height": 240, "cropped": True}, "state_version": 9, "error": None})
        return httpx.Response(404, json={"ok": False, "data": None, "state_version": 0, "error": {"code": "NOT_FOUND", "message": "x"}})

    client = _make_mock_client(handler)
    try:
        assert (await client.snapshot_save("cp1", overwrite=False))["data"]["name"] == "cp1"
        assert (await client.snapshot_list())["data"]["count"] == 1
        assert (await client.snapshot_load("cp1", timeout_ms=12000, return_state="summary"))["data"]["loaded"] is True
        assert (await client.snapshot_delete("cp1"))["data"]["deleted"] is True
        assert (await client.mod_diagnose(mod_id="SampleMod", include_vanilla=False))["data"]["healthy"] is True
        shot = await client.screenshot(path="C:/tmp/crop.png", crop_node_path="/root/NGame/Card")
        assert shot["data"]["cropped"] is True
    finally:
        await client.aclose()

    assert recorded[0][3] == {"name": "cp1", "overwrite": False}
    assert recorded[2][3] == {"name": "cp1", "wait_for_idle": True, "timeout_ms": 12000, "return_state": "summary"}
    assert recorded[3][0] == "DELETE" and recorded[3][2] == {"name": "cp1"}
    assert recorded[4][2] == {"mod_id": "SampleMod", "include_vanilla": "false"}
    assert recorded[5][3]["crop_node_path"] == "/root/NGame/Card"


async def test_v1_2_endpoints_events_perf_scene_action_and_annotations() -> None:
    recorded: list[tuple[str, str, dict[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, request.url.path, dict(request.url.params), body))

        if request.url.path == "/events":
            return httpx.Response(200, json={"ok": True, "data": {"entries": [{"seq": 1, "kind": "card_play_started"}], "latest_seq": 1}, "state_version": 10, "error": None})
        if request.url.path == "/perf":
            return httpx.Response(200, json={"ok": True, "data": {"fps": 60.0, "orphan_node_count": 2}, "state_version": 10, "error": None})
        if request.url.path == "/scene":
            return httpx.Response(200, json={"ok": True, "data": {"tree": {"ref": "n0", "name": "Btn"}}, "state_version": 10, "error": None})
        if request.url.path == "/scene/set":
            return httpx.Response(200, json={"ok": True, "data": {"ref": body.get("ref"), "new_value": body["value"]}, "state_version": 10, "error": None})
        if request.url.path == "/scene/action":
            return httpx.Response(200, json={"ok": True, "data": {"ref": body.get("ref"), "action": body["action"]}, "state_version": 11, "error": None})
        if request.url.path == "/screenshot":
            return httpx.Response(200, json={"ok": True, "data": {"path": body["path"], "annotations": [{"ref": "n0"}]}, "state_version": 11, "error": None})
        return httpx.Response(404, json={"ok": False, "data": None, "state_version": 0, "error": {"code": "NOT_FOUND", "message": "x"}})

    client = _make_mock_client(handler)
    try:
        ev = await client.events(since_seq=0, limit=50, kind="card_play_started", round_num=1, actor="IRONCLAD", include_run_history=True)
        assert ev["data"]["latest_seq"] == 1

        pf = await client.perf(reset_baseline=True, diff_baseline=True)
        assert pf["data"]["fps"] == 60.0

        sc = await client.scene(clickable_only=True, type_filter="NClickableControl")
        assert sc["data"]["tree"]["ref"] == "n0"

        ss = await client.scene_set(ref="n0", property_name="visible", value=True)
        assert ss["data"]["ref"] == "n0"

        sa = await client.scene_action(action="click", ref="n0")
        assert sa["data"]["action"] == "click"

        sa_bad = await client.scene_action(action="click")
        assert sa_bad["ok"] is False and sa_bad["error"]["code"] == "INVALID_ARGUMENT"

        shot = await client.screenshot(path="shot.png", annotate_clickable=True, highlight_paths=["n0"])
        assert len(shot["data"]["annotations"]) == 1
    finally:
        await client.aclose()

    assert recorded[0][2] == {"since_seq": "0", "limit": "50", "kind": "card_play_started", "round": "1", "actor": "IRONCLAD", "include_run_history": "true"}
    assert recorded[1][2] == {"reset_baseline": "true", "diff_baseline": "true"}
    assert recorded[2][2]["clickable_only"] == "true"
    assert recorded[2][2]["type_filter"] == "NClickableControl"
    assert recorded[4][3]["action"] == "click" and recorded[4][3]["ref"] == "n0"
    assert recorded[5][3]["annotate_clickable"] is True and recorded[5][3]["highlight_paths"] == ["n0"]


async def test_act_rejects_missing_or_both_action_fields() -> None:
    client = _make_mock_client(lambda req: httpx.Response(200, json={"ok": True}))
    try:
        r1 = await client.act()
        assert r1["ok"] is False
        assert r1["error"]["code"] == "INVALID_ARGUMENT"

        r2 = await client.act(action="end_turn", actions=[{"action": "end_turn"}])
        assert r2["ok"] is False
        assert r2["error"]["code"] == "INVALID_ARGUMENT"
    finally:
        await client.aclose()


async def test_error_handling_unreachable_timeout_and_conflict() -> None:
    def connect_err(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    c1 = _make_mock_client(connect_err)
    res1 = await c1.health()
    await c1.aclose()
    assert res1["ok"] is False
    assert res1["error"]["code"] == "BRIDGE_UNREACHABLE"

    def timeout_err(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    c2 = _make_mock_client(timeout_err)
    res2 = await c2.state()
    await c2.aclose()
    assert res2["ok"] is False
    assert res2["error"]["code"] == "BRIDGE_TIMEOUT"

    def conflict(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "ok": False,
                "data": None,
                "state_version": 9,
                "error": {"code": "STATE_VERSION_MISMATCH", "message": "stale", "details": {"expected": 8, "actual": 9}},
            },
        )

    c3 = _make_mock_client(conflict)
    res3 = await c3.act(action="end_turn", expected_state_version=8)
    await c3.aclose()
    assert res3["ok"] is False
    assert res3["state_version"] == 9
    assert res3["error"]["code"] == "STATE_VERSION_MISMATCH"


async def test_wait_for_health_retries_and_aborts_on_process_exit() -> None:
    calls = {"n": 0}

    def booting_then_ready(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        ready = calls["n"] >= 3
        return httpx.Response(
            200,
            json={"ok": True, "data": {"ready": ready, "screen": "main_menu" if ready else "booting"}, "state_version": calls["n"], "error": None},
        )

    c = _make_mock_client(booting_then_ready)
    res = await c.wait_for_health(timeout_s=5.0, poll_interval_s=0.01, require_ready=True)
    await c.aclose()
    assert res["ok"] is True
    assert calls["n"] == 3

    c_dead = _make_mock_client(lambda _req: httpx.Response(200, json={"ok": True, "data": {"ready": False}, "state_version": 0, "error": None}))
    res_dead = await c_dead.wait_for_health(timeout_s=5.0, poll_interval_s=0.01, is_process_alive=lambda: False)
    await c_dead.aclose()
    assert res_dead["ok"] is False
    assert res_dead["error"]["code"] == "PROCESS_EXITED"


async def test_invalid_url_returns_structured_error() -> None:
    client = BridgeClient("http://127.0.0.1:notaport")
    try:
        res = await client.health()
        assert res["ok"] is False
        assert res["error"]["code"] == "BRIDGE_HTTP_ERROR"
    finally:
        await client.aclose()


async def test_act_http_timeout_accounts_for_inner_action_timeout_ms() -> None:
    captured_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeout_ext = request.extensions.get("timeout") or {}
        captured_timeouts.append(float(timeout_ext.get("read", 0.0)))
        return httpx.Response(
            200,
            json={"ok": True, "data": {"results": [], "settled": True}, "state_version": 1, "error": None},
        )

    client = BridgeClient("http://127.0.0.1:15526", timeout_s=15.0, transport=httpx.MockTransport(handler))
    try:
        # Single wait_for with inner timeout_ms=30000 -> HTTP read timeout >= 40s
        await client.act(action="wait_for", params={"screen": "combat", "timeout_ms": 30000}, timeout_ms=10000)
        assert captured_timeouts[-1] >= 40.0

        # Batch of two wait_for actions -> sums inner timeout_ms (20000 + 25000 = 45000 -> >= 55s)
        await client.act(
            actions=[
                {"action": "wait_for", "params": {"is_idle": True, "timeout_ms": 20000}},
                {"action": "wait_idle", "params": {"timeout_ms": 25000}},
            ],
            timeout_ms=10000,
        )
        assert captured_timeouts[-1] >= 55.0
    finally:
        await client.aclose()


async def test_bridge_client_bypasses_system_proxies_via_trust_env_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    client = BridgeClient("http://127.0.0.1:15526")
    try:
        http_client = client._get_client()
        assert http_client._trust_env is False
        assert http_client._mounts == {}
    finally:
        await client.aclose()
