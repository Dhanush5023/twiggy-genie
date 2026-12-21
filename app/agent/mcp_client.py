"""MCP tool invocation bridge for Genie — calls the real MCP server over Streamable HTTP."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


class MCPToolCallResult:
    def __init__(
        self,
        *,
        tool: str,
        arguments: dict[str, Any],
        ok: bool,
        data: dict[str, Any],
        latency_ms: float,
    ) -> None:
        self.tool = tool
        self.arguments = arguments
        self.ok = ok
        self.data = data
        self.latency_ms = latency_ms

    def to_trace_entry(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "ok": self.ok,
            "latency_ms": round(self.latency_ms, 2),
            "error_code": None if self.ok else self.data.get("code"),
            "summary": _summarize_result(self.tool, self.ok, self.data),
        }


def _summarize_result(tool: str, ok: bool, data: dict[str, Any]) -> str:
    if not ok:
        return data.get("message") or data.get("code") or "Tool error"
    if tool == "search_restaurants":
        return f"Found {data.get('count', 0)} restaurant(s)"
    if tool == "get_menu":
        r = data.get("restaurant") or {}
        return f"{r.get('name', '?')}: {data.get('dish_count', 0)} matching dish(es)"
    if tool in ("add_to_cart", "view_cart"):
        return f"Cart: {data.get('item_count', 0)} item(s), total ₹{data.get('total', '0.00')}"
    if tool == "preview_order":
        return f"Preview {data.get('confirmation_id')}, total ₹{data.get('total')}"
    if tool in ("place_order", "track_order", "cancel_order"):
        return f"Order {data.get('order_id')}: {data.get('status')}"
    return "ok"


class InProcessMCPCaller:
    """Connects a real MCP ClientSession to the ASGI app's /mcp endpoint with Bearer auth."""

    def __init__(
        self, asgi_app: Any, bearer_token: str, base_url: str = "http://testserver"
    ) -> None:
        self._asgi_app = asgi_app
        self._bearer_token = bearer_token
        self._base_url = base_url.rstrip("/")
        self.trace: list[dict[str, Any]] = []

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> MCPToolCallResult:
        args = arguments or {}
        start = time.perf_counter()
        headers = {"Authorization": f"Bearer {self._bearer_token}"}
        transport = httpx2.ASGITransport(app=self._asgi_app)
        async with httpx2.AsyncClient(
            transport=transport,
            base_url=self._base_url,
            headers=headers,
        ) as http_client:
            async with streamable_http_client(
                f"{self._base_url}/mcp",
                http_client=http_client,
                terminate_on_close=False,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool(name, args)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        raw_text = ""
        if result.content:
            first = result.content[0]
            raw_text = getattr(first, "text", "") or ""

        is_error = bool(
            getattr(result, "is_error", None)
            if getattr(result, "is_error", None) is not None
            else getattr(result, "isError", False)
        )
        structured = getattr(result, "structured_content", None) or getattr(
            result, "structuredContent", None
        )
        parsed: dict[str, Any]
        if not is_error and structured:
            parsed = dict(structured)
        else:
            parsed = _parse_tool_text(raw_text, is_error=is_error)

        wrapped = MCPToolCallResult(
            tool=name,
            arguments=args,
            ok=not is_error,
            data=parsed,
            latency_ms=elapsed_ms,
        )
        self.trace.append(wrapped.to_trace_entry())
        return wrapped


def _parse_tool_text(raw_text: str, *, is_error: bool) -> dict[str, Any]:
    if not raw_text:
        return {}
    candidates = [raw_text]
    if is_error and ": " in raw_text:
        # mcp 2.x wraps ToolError as "Error executing tool <name>: <payload>"
        candidates.append(raw_text.split(": ", 1)[1])
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
            return obj if isinstance(obj, dict) else {"value": obj}
        except json.JSONDecodeError:
            continue
    return {"code": "TOOL_ERROR", "message": raw_text} if is_error else {"text": raw_text}
