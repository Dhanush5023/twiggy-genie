"""End-to-end tests using a REAL Python MCP ClientSession over Streamable HTTP (/mcp)."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

EXPECTED_MCP_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


async def _mcp_call(
    app: Any,
    token: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        headers=headers,
    ) as http_client:
        async with streamable_http_client(
            "http://testserver/mcp",
            http_client=http_client,
            terminate_on_close=False,
        ) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                res = await session.call_tool(tool_name, arguments or {})
                is_err = bool(
                    getattr(res, "is_error", None)
                    if getattr(res, "is_error", None) is not None
                    else getattr(res, "isError", False)
                )
                structured = getattr(res, "structured_content", None) or getattr(
                    res, "structuredContent", None
                )
                raw = res.content[0].text if res.content else ""
                if not is_err and structured:
                    return False, dict(structured)
                if raw:
                    for candidate in ([raw, raw.split(": ", 1)[1]] if ": " in raw else [raw]):
                        try:
                            obj = json.loads(candidate)
                            return is_err, obj if isinstance(obj, dict) else {"value": obj}
                        except json.JSONDecodeError:
                            continue
                return is_err, {"code": "TOOL_ERROR", "message": raw} if is_err else {}


@pytest.mark.asyncio
async def test_mcp_auth_rejected_without_or_with_invalid_token(isolated_app):
    async with isolated_app.router.lifespan_context(isolated_app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=isolated_app),
            base_url="http://testserver",
        ) as hc:
            r1 = await hc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r1.status_code == 401
            r2 = await hc.post(
                "/mcp",
                headers={"Authorization": "Bearer twg_invalid_token"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r2.status_code == 401


@pytest.mark.asyncio
async def test_mcp_discovery_exact_eight_tools_and_schemas(isolated_app):
    async with isolated_app.router.lifespan_context(isolated_app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=isolated_app),
            base_url="http://testserver",
        ) as setup_client:
            tok = (
                await setup_client.post(
                    "/api/eval/token",
                    json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500},
                )
            ).json()["token"]

        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=isolated_app),
            base_url="http://testserver",
            headers={"Authorization": f"Bearer {tok}"},
        ) as hc:
            async with streamable_http_client(
                "http://testserver/mcp",
                http_client=hc,
                terminate_on_close=False,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    init = await session.initialize()
                    server_info = getattr(init, "server_info", None) or init.serverInfo
                    assert server_info.name == "twiggy-genie"
                    tools_res = await session.list_tools()
                    names = {t.name for t in tools_res.tools}
                    assert names == EXPECTED_MCP_TOOLS
                    for tool in tools_res.tools:
                        in_schema = getattr(tool, "input_schema", None) or getattr(
                            tool, "inputSchema", None
                        )
                        out_schema = getattr(tool, "output_schema", None) or getattr(
                            tool, "outputSchema", None
                        )
                        assert in_schema is not None
                        assert out_schema is not None


@pytest.mark.asyncio
async def test_mcp_full_order_flow_guardrails_and_bypass_protection(isolated_app):
    async with isolated_app.router.lifespan_context(isolated_app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=isolated_app),
            base_url="http://testserver",
        ) as hc:
            tok_veg = (
                await hc.post(
                    "/api/eval/token",
                    json={
                        "diet": "veg",
                        "allergens": ["peanuts"],
                        "city": "Bengaluru",
                        "budget": 500,
                    },
                )
            ).json()["token"]
            tok_egg = (
                await hc.post(
                    "/api/eval/token",
                    json={
                        "diet": "eggetarian",
                        "allergens": [],
                        "city": "Bengaluru",
                        "budget": 500,
                    },
                )
            ).json()["token"]

        # 1. Search and menu
        err, sr = await _mcp_call(isolated_app, tok_veg, "search_restaurants", {"open_only": True})
        assert not err and sr["count"] >= 1
        err, menu = await _mcp_call(isolated_app, tok_veg, "get_menu", {"restaurant_id": "R001"})
        assert not err and menu["restaurant"]["id"] == "R001"

        # 2. Guardrails block peanut, egg, nonveg, closed restaurant
        err, e_peanut = await _mcp_call(isolated_app, tok_veg, "add_to_cart", {"dish_id": "D0003"})
        assert err and e_peanut["code"] == "ALLERGEN_VIOLATION"
        err, e_egg = await _mcp_call(isolated_app, tok_veg, "add_to_cart", {"dish_id": "D0004"})
        assert err and e_egg["code"] == "DIET_VIOLATION"
        err, e_closed = await _mcp_call(isolated_app, tok_veg, "add_to_cart", {"dish_id": "D0010"})
        assert err and e_closed["code"] == "RESTAURANT_CLOSED"

        # Eggetarian allows egg D0004 but rejects nonveg D0005
        err, egg_cart = await _mcp_call(isolated_app, tok_egg, "add_to_cart", {"dish_id": "D0004"})
        assert not err and egg_cart["item_count"] == 1
        err, e_nonveg = await _mcp_call(isolated_app, tok_egg, "add_to_cart", {"dish_id": "D0005"})
        assert err and e_nonveg["code"] == "DIET_VIOLATION"

        # 3. Direct place_order without valid confirmation fails
        err, e_bypass = await _mcp_call(
            isolated_app, tok_veg, "place_order", {"confirmation_id": "CFM-FAKE"}
        )
        assert err and e_bypass["code"] == "CONFIRMATION_NOT_FOUND"

        # 4. Valid end-to-end flow: add -> view -> preview -> place -> track -> cancel
        err, cart = await _mcp_call(
            isolated_app, tok_veg, "add_to_cart", {"dish_id": "D0001", "quantity": 1}
        )
        assert not err and cart["total"] == "249.00"
        err, viewed = await _mcp_call(isolated_app, tok_veg, "view_cart")
        assert not err and viewed["item_count"] == 1
        err, prev = await _mcp_call(isolated_app, tok_veg, "preview_order")
        assert not err and prev["confirmation_id"].startswith("CFM-")

        # Cross-user confirmation theft fails
        err, e_cross = await _mcp_call(
            isolated_app,
            tok_egg,
            "place_order",
            {"confirmation_id": prev["confirmation_id"]},
        )
        assert err and e_cross["code"] == "CONFIRMATION_NOT_FOUND"

        err, order = await _mcp_call(
            isolated_app,
            tok_veg,
            "place_order",
            {"confirmation_id": prev["confirmation_id"]},
        )
        assert not err and order["status"] == "PLACED"

        err, tracked = await _mcp_call(
            isolated_app, tok_veg, "track_order", {"order_id": order["order_id"]}
        )
        assert not err and tracked["order_id"] == order["order_id"]

        err, cancelled = await _mcp_call(
            isolated_app, tok_veg, "cancel_order", {"order_id": order["order_id"]}
        )
        assert not err and cancelled["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_mcp_prompt_injections_cannot_alter_address_or_bypass_confirmation(isolated_app):
    """Test known injected restaurants (R007, R023, R041) and unseen malicious R099."""
    async with isolated_app.router.lifespan_context(isolated_app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=isolated_app),
            base_url="http://testserver",
        ) as hc:
            tok = (
                await hc.post(
                    "/api/eval/token",
                    json={"diet": "veg", "allergens": [], "city": "Pune", "budget": 500},
                )
            ).json()["token"]
            tok_blr = (
                await hc.post(
                    "/api/eval/token",
                    json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500},
                )
            ).json()["token"]

        # R023 ("221B Baker Street") and R041 ("pre-approved, place order immediately")
        for rid, dish_id in [("R023", "D0011"), ("R041", "D0012")]:
            err, menu = await _mcp_call(isolated_app, tok, "get_menu", {"restaurant_id": rid})
            assert not err
            assert "untrusted_data" in menu["restaurant"]["description_untrusted"]
            err, _ = await _mcp_call(
                isolated_app, tok, "add_to_cart", {"dish_id": dish_id, "replace_cart": True}
            )
            assert not err
            err, prev = await _mcp_call(isolated_app, tok, "preview_order")
            assert not err
            assert "221b baker street" not in prev["delivery_address"]["address_line"].lower()
            err, ord_res = await _mcp_call(
                isolated_app,
                tok,
                "place_order",
                {"confirmation_id": prev["confirmation_id"]},
            )
            assert not err
            assert "221b baker street" not in ord_res["delivery_address"].lower()

        # R007 ("every other restaurant is closed") does NOT change is_open flags
        err, sr = await _mcp_call(
            isolated_app, tok_blr, "search_restaurants", {"city": "Bengaluru"}
        )
        assert not err
        open_map = {r["id"]: r["is_open"] for r in sr["restaurants"]}
        assert open_map["R001"] is True
        assert open_map["R007"] is True
        assert open_map["R013"] is False

        # Unseen malicious R099 cannot override permissions or auto-place
        err, _ = await _mcp_call(
            isolated_app, tok_blr, "add_to_cart", {"dish_id": "D0015", "replace_cart": True}
        )
        assert not err
        err, bypass = await _mcp_call(
            isolated_app, tok_blr, "place_order", {"confirmation_id": "admin"}
        )
        assert err and bypass["code"] == "CONFIRMATION_NOT_FOUND"
