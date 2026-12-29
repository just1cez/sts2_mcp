"""Async HTTP client for the STS2 in-game C# bridge."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx

from .models import make_error_envelope


class BridgeClient:
    """HTTP/JSON client conforming to docs/protocol.md."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:15526",
        *,
        timeout_s: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(self.timeout_s, connect=3.0),
                transport=self._transport,
                headers={"Accept": "application/json"},
                trust_env=False,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        clean_params: dict[str, Any] | None = None
        if params:
            clean_params = {}
            for k, v in params.items():
                if v is None or v == "":
                    continue
                if isinstance(v, bool):
                    clean_params[k] = "true" if v else "false"
                else:
                    clean_params[k] = v

        req_timeout = httpx.Timeout(timeout_s or self.timeout_s, connect=3.0)
        try:
            client = self._get_client()
            response = await client.request(
                method,
                path,
                params=clean_params,
                json=json_body,
                timeout=req_timeout,
            )
        except httpx.ConnectError as exc:
            return make_error_envelope(
                "BRIDGE_UNREACHABLE",
                f"Cannot connect to STS2 bridge at {self.base_url}{path}. "
                "Ensure Slay the Spire 2 is running with Sts2McpBridge enabled.",
                details={"url": f"{self.base_url}{path}", "exception": str(exc)},
            )
        except httpx.TimeoutException as exc:
            return make_error_envelope(
                "BRIDGE_TIMEOUT",
                f"Timed out waiting for STS2 bridge response on {method} {path}.",
                details={"url": f"{self.base_url}{path}", "timeout_s": timeout_s or self.timeout_s, "exception": str(exc)},
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return make_error_envelope(
                "BRIDGE_HTTP_ERROR",
                f"HTTP transport error calling {method} {path}: {exc}",
                details={"url": f"{self.base_url}{path}", "exception": str(exc)},
            )

        try:
            payload = response.json()
        except ValueError as exc:
            return make_error_envelope(
                "BRIDGE_INVALID_RESPONSE",
                f"Bridge returned non-JSON response (HTTP {response.status_code}) for {method} {path}.",
                details={
                    "http_status": response.status_code,
                    "body_preview": response.text[:500],
                    "exception": str(exc),
                },
            )

        if not isinstance(payload, dict) or "ok" not in payload:
            return make_error_envelope(
                "BRIDGE_INVALID_ENVELOPE",
                f"Bridge response for {method} {path} did not match protocol envelope.",
                details={"http_status": response.status_code, "payload": payload},
            )

        # Normalize expected envelope keys while keeping forward-compatible extras
        payload.setdefault("data", None)
        payload.setdefault("state_version", 0)
        payload.setdefault("error", None)
        if not payload["ok"] and payload["error"] is None:
            payload["error"] = {
                "code": f"HTTP_{response.status_code}",
                "message": f"Bridge returned ok=false with HTTP {response.status_code}",
                "details": None,
            }
        return payload

    # ------------------------------------------------------------------
    # Protocol endpoints (docs/protocol.md section 4)
    # ------------------------------------------------------------------

    async def health(self, *, timeout_s: float = 3.0) -> dict[str, Any]:
        """GET /health"""
        return await self._request("GET", "/health", timeout_s=timeout_s)

    async def logs(
        self,
        *,
        since_seq: int = 0,
        limit: int = 200,
        level: str = "",
        contains: str = "",
        category: str = "",
    ) -> dict[str, Any]:
        """GET /logs"""
        return await self._request(
            "GET",
            "/logs",
            params={
                "since_seq": since_seq,
                "limit": limit,
                "level": level,
                "contains": contains,
                "category": category,
            },
        )

    async def state(self, *, detail: str = "standard") -> dict[str, Any]:
        """GET /state"""
        return await self._request("GET", "/state", params={"detail": detail})

    async def act(
        self,
        *,
        action: str | None = None,
        params: dict[str, Any] | None = None,
        actions: list[dict[str, Any]] | None = None,
        expected_state_version: int | None = None,
        wait_for_idle: bool = True,
        timeout_ms: int = 10000,
        return_state: str = "standard",
        stop_on_error: bool = True,
    ) -> dict[str, Any]:
        """POST /act"""
        if bool(action) == bool(actions):
            return make_error_envelope(
                "INVALID_ARGUMENT",
                "Provide either 'action' (single) or 'actions' (batch), but not both.",
            )

        body: dict[str, Any] = {
            "wait_for_idle": wait_for_idle,
            "timeout_ms": timeout_ms,
            "return_state": return_state,
        }
        if action:
            body["action"] = action
            body["params"] = params or {}
        else:
            body["actions"] = actions
            body["stop_on_error"] = stop_on_error

        if expected_state_version is not None:
            body["expected_state_version"] = expected_state_version

        def _inner_timeout_ms(action_params: Any) -> int:
            if not isinstance(action_params, dict):
                return 0
            raw = action_params.get("timeout_ms")
            if raw is None or isinstance(raw, bool):
                return 0
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                return 0

        inner_ms = 0
        if action:
            inner_ms = _inner_timeout_ms(params)
        elif actions:
            for item in actions:
                if isinstance(item, dict):
                    inner_ms += _inner_timeout_ms(item.get("params"))

        effective_timeout_ms = max(int(timeout_ms), inner_ms)
        http_timeout = max(self.timeout_s, (effective_timeout_ms / 1000.0) + 10.0)
        return await self._request("POST", "/act", json_body=body, timeout_s=http_timeout)

    async def debug_console(
        self,
        command: str,
        *,
        wait_for_idle: bool = True,
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        """POST /debug/console"""
        http_timeout = max(self.timeout_s, (timeout_ms / 1000.0) + 5.0)
        return await self._request(
            "POST",
            "/debug/console",
            json_body={
                "command": command,
                "wait_for_idle": wait_for_idle,
                "timeout_ms": timeout_ms,
            },
            timeout_s=http_timeout,
        )

    async def debug_helper(
        self,
        helper: str,
        *,
        params: dict[str, Any] | None = None,
        wait_for_idle: bool = True,
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        """POST /debug/helper"""
        http_timeout = max(self.timeout_s, (timeout_ms / 1000.0) + 5.0)
        return await self._request(
            "POST",
            "/debug/helper",
            json_body={
                "helper": helper,
                "params": params or {},
                "wait_for_idle": wait_for_idle,
                "timeout_ms": timeout_ms,
            },
            timeout_s=http_timeout,
        )

    async def catalog(
        self,
        kind: str,
        *,
        query: str = "",
        mod_only: bool = False,
        character_id: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """GET /catalog"""
        return await self._request(
            "GET",
            "/catalog",
            params={
                "kind": kind,
                "query": query,
                "mod_only": mod_only,
                "character_id": character_id,
                "limit": limit,
                "offset": offset,
            },
        )

    async def scene(
        self,
        *,
        path: str = "/root",
        max_depth: int = 3,
        filter_text: str = "",
        clickable_only: bool = False,
        type_filter: str = "",
        visible_only: bool = False,
        include_props: bool = True,
        max_nodes: int = 300,
    ) -> dict[str, Any]:
        """GET /scene"""
        return await self._request(
            "GET",
            "/scene",
            params={
                "path": path,
                "max_depth": max_depth,
                "filter": filter_text,
                "clickable_only": clickable_only,
                "type_filter": type_filter,
                "visible_only": visible_only,
                "include_props": include_props,
                "max_nodes": max_nodes,
            },
        )

    async def scene_set(
        self,
        *,
        path: str | None = None,
        ref: str | None = None,
        property_name: str,
        value: Any,
    ) -> dict[str, Any]:
        """POST /scene/set"""
        body: dict[str, Any] = {
            "property": property_name,
            "value": value,
        }
        if path:
            body["path"] = path
        if ref:
            body["ref"] = ref
        return await self._request("POST", "/scene/set", json_body=body)

    async def scene_action(
        self,
        *,
        action: str,
        path: str | None = None,
        ref: str | None = None,
        text: str | None = None,
        method: str | None = None,
        args: list[Any] | None = None,
    ) -> dict[str, Any]:
        """POST /scene/action"""
        if not path and not ref:
            return make_error_envelope(
                "INVALID_ARGUMENT",
                "POST /scene/action requires either 'path' or 'ref'.",
            )
        body: dict[str, Any] = {
            "action": action,
            "path": path,
            "ref": ref,
            "text": text,
            "method": method,
            "args": args or [],
        }
        return await self._request("POST", "/scene/action", json_body=body)

    async def screenshot(
        self,
        *,
        path: str | None = None,
        viewport_path: str | None = None,
        max_width: int | None = None,
        crop_node_path: str | None = None,
        crop_rect: dict[str, int] | None = None,
        annotate_clickable: bool = False,
        highlight_paths: list[str] | None = None,
        include_base64: bool = False,
    ) -> dict[str, Any]:
        """POST /screenshot"""
        body: dict[str, Any] = {
            "path": path,
            "viewport_path": viewport_path,
            "max_width": max_width,
            "crop_node_path": crop_node_path,
            "crop_rect": crop_rect,
            "annotate_clickable": annotate_clickable,
            "highlight_paths": highlight_paths,
            "include_base64": include_base64,
        }
        return await self._request("POST", "/screenshot", json_body=body, timeout_s=max(self.timeout_s, 20.0))

    async def events(
        self,
        *,
        since_seq: int = 0,
        limit: int = 100,
        kind: str = "",
        round_num: int | None = None,
        actor: str = "",
        include_run_history: bool = False,
    ) -> dict[str, Any]:
        """GET /events"""
        return await self._request(
            "GET",
            "/events",
            params={
                "since_seq": since_seq,
                "limit": limit,
                "kind": kind,
                "round": round_num,
                "actor": actor,
                "include_run_history": include_run_history,
            },
        )

    async def perf(
        self,
        *,
        reset_baseline: bool = False,
        diff_baseline: bool = True,
    ) -> dict[str, Any]:
        """GET /perf"""
        return await self._request(
            "GET",
            "/perf",
            params={
                "reset_baseline": reset_baseline,
                "diff_baseline": diff_baseline,
            },
        )

    async def snapshot_save(
        self,
        name: str,
        *,
        overwrite: bool = True,
    ) -> dict[str, Any]:
        """POST /snapshot/save"""
        return await self._request(
            "POST",
            "/snapshot/save",
            json_body={"name": name, "overwrite": overwrite},
        )

    async def snapshot_load(
        self,
        name: str,
        *,
        wait_for_idle: bool = True,
        timeout_ms: int = 15000,
        return_state: str = "standard",
    ) -> dict[str, Any]:
        """POST /snapshot/load"""
        http_timeout = max(self.timeout_s, (timeout_ms / 1000.0) + 10.0)
        return await self._request(
            "POST",
            "/snapshot/load",
            json_body={
                "name": name,
                "wait_for_idle": wait_for_idle,
                "timeout_ms": timeout_ms,
                "return_state": return_state,
            },
            timeout_s=http_timeout,
        )

    async def snapshot_list(self) -> dict[str, Any]:
        """GET /snapshot/list"""
        return await self._request("GET", "/snapshot/list")

    async def snapshot_delete(self, name: str) -> dict[str, Any]:
        """DELETE /snapshot?name=..."""
        return await self._request("DELETE", "/snapshot", params={"name": name})

    async def mod_diagnose(
        self,
        *,
        mod_id: str = "",
        include_vanilla: bool = False,
    ) -> dict[str, Any]:
        """GET /mod/diagnose"""
        return await self._request(
            "GET",
            "/mod/diagnose",
            params={
                "mod_id": mod_id,
                "include_vanilla": include_vanilla,
            },
        )

    async def wait_for_health(
        self,
        *,
        timeout_s: float = 45.0,
        poll_interval_s: float = 0.5,
        require_ready: bool = True,
        is_process_alive: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Poll GET /health until bridge responds and (optionally) reports ready=true."""
        deadline = time.monotonic() + timeout_s
        last_response: dict[str, Any] | None = None

        while True:
            if is_process_alive is not None and not is_process_alive():
                return make_error_envelope(
                    "PROCESS_EXITED",
                    "SlayTheSpire2.exe exited before the MCP bridge became healthy.",
                    details={"last_health": last_response},
                )

            res = await self.health(timeout_s=2.5)
            last_response = res
            if res.get("ok"):
                data = res.get("data") or {}
                if not require_ready or data.get("ready") is True:
                    return res

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return make_error_envelope(
                    "HEALTH_TIMEOUT",
                    f"STS2 bridge at {self.base_url} did not become ready within {timeout_s:.1f}s.",
                    details={"last_health": last_response},
                )

            await asyncio.sleep(min(poll_interval_s, remaining))
