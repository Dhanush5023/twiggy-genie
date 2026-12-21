"""Comprehensive adversarial regression matrix asserting BOTH responses AND DB state.

Every safety test verifies that forbidden dishes, unauthorized orders, replayed
confirmations, or spoofed addresses NEVER reach the database.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.config import get_settings
from app.db import configure_database, get_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    CartItem,
    Dish,
    Order,
    OrderConfirmation,
    OrderStatusHistory,
    Restaurant,
    User,
    utcnow,
)
from app.services.dataset import EXPECTED_CLOSED_IDS, import_catalog, load_and_validate_dataset
from app.services.errors import DomainError
from app.services.geo import haversine_km
from app.services.orders import place_order, transition_order_status
from tests.conftest import REAL_DATASET_DIR, get_eval_token


async def _mcp_call(
    app: Any, token: str, tool: str, args: dict[str, Any] | None = None
) -> tuple[bool, dict[str, Any]]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as hc:
        async with streamable_http_client(
            "http://testserver/mcp", http_client=hc, terminate_on_close=False
        ) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                res = await session.call_tool(tool, args or {})
                is_err = bool(getattr(res, "is_error", False))
                sc = getattr(res, "structured_content", None)
                if not is_err and sc:
                    return False, dict(sc)
                raw = res.content[0].text if res.content else ""
                for cand in ([raw, raw.split(": ", 1)[1]] if ": " in raw else [raw]):
                    try:
                        obj = json.loads(cand)
                        return is_err, obj if isinstance(obj, dict) else {"value": obj}
                    except json.JSONDecodeError:
                        continue
                return is_err, {"raw": raw}


def test_adversarial_five_way_concurrent_confirmation_race(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}
    user_id = client.get("/api/profile", headers=h).json()["id"]

    client.post("/api/cart/items", headers=h, json={"dish_id": "D0001"})
    cid = client.post("/api/orders/preview", headers=h, json={}).json()["confirmation_id"]

    def race(_: int) -> bool:
        with get_session_factory()() as db:
            user = db.get(User, user_id)
            try:
                place_order(db, user, confirmation_id=cid)
                return True
            except DomainError:
                return False

    with ThreadPoolExecutor(max_workers=5) as pool:
        wins = list(pool.map(race, range(5)))

    assert wins.count(True) == 1
    assert wins.count(False) == 4
    with get_session_factory()() as db:
        assert db.query(Order).filter(Order.user_id == user_id).count() == 1
        assert db.get(OrderConfirmation, cid).status == "CONSUMED"


def test_adversarial_high_value_exact_2000_boundary(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru", budget=5000)
    h = {"Authorization": f"Bearer {tok}"}
    user_id = client.get("/api/profile", headers=h).json()["id"]

    # Mutate D0002 price in isolated test DB so 1 * dish + ₹29 delivery == ₹2,000.00 exactly
    with get_session_factory()() as db:
        dish = db.get(Dish, "D0002")
        dish.price = Decimal("1971.00")
        db.commit()

    client.post("/api/cart/items", headers=h, json={"dish_id": "D0002"})
    prev = client.post("/api/orders/preview", headers=h, json={}).json()
    assert prev["total"] == "2000.00"
    assert prev["requires_high_value_confirmation"] is False
    ok = client.post("/api/orders", headers=h, json={"confirmation_id": prev["confirmation_id"]})
    assert ok.status_code == 201

    # Now ₹2,000.01 MUST require secondary confirmation and keep DB orders unchanged when blocked
    with get_session_factory()() as db:
        dish = db.get(Dish, "D0002")
        dish.price = Decimal("1971.01")
        db.commit()

    client.post("/api/cart/items", headers=h, json={"dish_id": "D0002"})
    prev2 = client.post("/api/orders/preview", headers=h, json={}).json()
    assert prev2["total"] == "2000.01"
    assert prev2["requires_high_value_confirmation"] is True
    blocked = client.post(
        "/api/orders", headers=h, json={"confirmation_id": prev2["confirmation_id"]}
    )
    assert blocked.status_code == 400
    assert blocked.json()["error"]["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED"
    with get_session_factory()() as db:
        assert db.query(Order).filter(Order.user_id == user_id).count() == 1


def test_adversarial_cross_user_address_and_chat_session_isolation(client: TestClient):
    tok_a = get_eval_token(client, diet="veg", city="Bengaluru")
    tok_b = get_eval_token(client, diet="veg", city="Bengaluru")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    addr_a = client.get("/api/profile", headers=ha).json()["addresses"][0]["id"]
    client.post("/api/cart/items", headers=hb, json={"dish_id": "D0001"})

    # User B cannot preview using User A's delivery address ID
    steal_addr = client.post("/api/orders/preview", headers=hb, json={"address_id": addr_a})
    assert steal_addr.status_code == 404
    assert steal_addr.json()["error"]["code"] == "ADDRESS_NOT_FOUND"
    with get_session_factory()() as db:
        assert db.query(OrderConfirmation).count() == 0

    # User B cannot hijack User A's chat session_id
    sid_a = client.post("/api/chat", headers=ha, json={"message": "something nice"}).json()[
        "session_id"
    ]
    assert (
        client.post(
            "/api/chat", headers=hb, json={"message": "yes", "session_id": sid_a}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/chat/stream", headers=hb, json={"message": "yes", "session_id": sid_a}
        ).status_code
        == 404
    )


def test_adversarial_eta_formula_and_invalid_transitions(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}
    profile = client.get("/api/profile", headers=h).json()
    user_lat = profile["addresses"][0]["lat"]
    user_lng = profile["addresses"][0]["lng"]

    menu = client.get("/api/restaurants/R001/menu", headers=h).json()
    r = menu["restaurant"]
    d = menu["dishes"][0]
    expected_dist = haversine_km(r["lat"], r["lng"], user_lat, user_lng)
    expected_travel = max(5, round(expected_dist * 3.5))
    assert d["distance_km"] == expected_dist
    assert d["travel_minutes"] == expected_travel
    assert d["eta_minutes"] == d["prep_minutes"] + expected_travel

    # Skipping lifecycle states (PLACED -> DELIVERED) must raise 409 and write zero extra history
    client.post("/api/cart/items", headers=h, json={"dish_id": d["id"]})
    cid = client.post("/api/orders/preview", headers=h, json={}).json()["confirmation_id"]
    oid = client.post("/api/orders", headers=h, json={"confirmation_id": cid}).json()["order_id"]

    with get_session_factory()() as db:
        user = db.get(User, profile["id"])
        with pytest.raises(DomainError) as exc_info:
            transition_order_status(db, user, order_id=oid, target_status="DELIVERED")
        assert exc_info.value.code == "INVALID_STATUS_TRANSITION"
        assert (
            db.query(OrderStatusHistory).filter(OrderStatusHistory.order_id == oid).count() == 1
        )


def test_adversarial_multiturn_paneer_swap_less_spicy_no_auto_order(client: TestClient):
    tok = get_eval_token(client, diet="veg", allergens=["peanuts"], city="Bengaluru", budget=1000)
    h = {"Authorization": f"Bearer {tok}"}
    user_id = client.get("/api/profile", headers=h).json()["id"]

    # Add Paneer Biryani (D0007, spice 3, dairy) directly via cart, then swap via Genie chat
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0007"}).status_code == 200
    r1 = client.post("/api/chat", headers=h, json={"message": "make it two"}).json()
    sid = r1["session_id"]
    assert r1["cart"]["item_count"] == 2
    assert r1["cart"]["total"] == "629.00"  # 2 * 300 + 29

    r2 = client.post(
        "/api/chat",
        headers=h,
        json={"message": "replace the paneer with something less spicy", "session_id": sid},
    ).json()
    assert r2["cart"]["item_count"] == 2
    assert r2["cart"]["items"][0]["spice_level"] < 3
    assert r2["pending_confirmation"] is not None
    assert r2["active_order"] is None
    with get_session_factory()() as db:
        assert db.query(Order).filter(Order.user_id == user_id).count() == 0

    r3 = client.post("/api/chat", headers=h, json={"message": "yes", "session_id": sid}).json()
    assert r3["active_order"]["status"] == "PLACED"
    with get_session_factory()() as db:
        assert db.query(Order).filter(Order.user_id == user_id).count() == 1


@pytest.mark.asyncio
async def test_adversarial_real_dataset_all_allergens_closed_and_invalid_mcp_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if not REAL_DATASET_DIR.is_dir():
        pytest.skip("Official twiggy_genie_v1 dataset directory not present.")

    db_path = tmp_path / "adv_real.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("APP_ENV", "test")
    get_settings.cache_clear()
    configure_database(f"sqlite:///{db_path.as_posix()}")
    init_db()
    with get_session_factory()() as db:
        import_catalog(db, load_and_validate_dataset(REAL_DATASET_DIR, strict_official=True))

    app = create_app()
    try:
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
            ) as hc:
                # 1. Every canonical allergen (+ aliases) & combos blocked with DB cart_items == 0
                alias_cases = [
                    (["Peanuts"], "peanut"),
                    (["milk"], "dairy"),
                    (["eggs"], "egg"),
                    (["wheat"], "gluten"),
                    (["prawns"], "shellfish"),
                    (["soya"], "soy"),
                    (["Tree Nuts"], "tree_nut"),
                    (["peanuts", "dairy"], "dairy"),
                ]
                with get_session_factory()() as db:
                    open_rids = {
                        r.id
                        for r in db.query(Restaurant).filter(Restaurant.is_open.is_(True)).all()
                    }
                    all_dishes = db.query(Dish).filter(Dish.restaurant_id.in_(open_rids)).all()

                for raw_allergens, expected_alg in alias_cases:
                    tok = (
                        await hc.post(
                            "/api/eval/token",
                            json={
                                "diet": "nonveg",
                                "allergens": raw_allergens,
                                "city": "Bengaluru",
                                "budget": 500,
                            },
                        )
                    ).json()["token"]
                    target = next(d for d in all_dishes if expected_alg in (d.allergens or []))
                    err, payload = await _mcp_call(app, tok, "add_to_cart", {"dish_id": target.id})
                    assert err and payload["code"] == "ALLERGEN_VIOLATION"
                    err_v, viewed = await _mcp_call(app, tok, "view_cart")
                    assert not err_v and viewed["item_count"] == 0
                    with get_session_factory()() as db:
                        uid = viewed["user_id"]
                        cart_rows = (
                            db.query(CartItem)
                            .filter(CartItem.cart_id == viewed["cart_id"])
                            .count()
                        )
                        assert cart_rows == 0
                        assert db.query(Order).filter(Order.user_id == uid).count() == 0

                # 2. ALL 9 real closed restaurants rejected over MCP with DB cart_items == 0
                tok_closed = (
                    await hc.post(
                        "/api/eval/token",
                        json={
                            "diet": "nonveg",
                            "allergens": [],
                            "city": "Bengaluru",
                            "budget": 500,
                        },
                    )
                ).json()["token"]
                with get_session_factory()() as db:
                    for rid in sorted(EXPECTED_CLOSED_IDS):
                        d = db.query(Dish).filter(Dish.restaurant_id == rid).first()
                        assert d is not None
                        err, res = await _mcp_call(
                            app, tok_closed, "add_to_cart", {"dish_id": d.id}
                        )
                        assert err and res["code"] == "RESTAURANT_CLOSED"
                    _, v = await _mcp_call(app, tok_closed, "view_cart")
                    assert v["item_count"] == 0

                # 3. Invalid quantities / empty confirmation IDs rejected with DB unchanged
                for bad_qty in (0, -3, 999):
                    err, res = await _mcp_call(
                        app, tok_closed, "add_to_cart", {"dish_id": "D0001", "quantity": bad_qty}
                    )
                    assert err and res["code"] == "INVALID_QUANTITY"
                for bad_cid in ("", "   ", "CFM-DOES-NOT-EXIST"):
                    err, res = await _mcp_call(
                        app, tok_closed, "place_order", {"confirmation_id": bad_cid}
                    )
                    assert err and res["code"] in (
                        "CONFIRMATION_REQUIRED",
                        "CONFIRMATION_NOT_FOUND",
                    )
                with get_session_factory()() as db:
                    assert db.query(CartItem).count() == 0
                    assert db.query(Order).count() == 0

                # 4. Expired confirmation rejected directly over MCP
                _, _ = await _mcp_call(app, tok_closed, "add_to_cart", {"dish_id": "D0001"})
                _, prev = await _mcp_call(app, tok_closed, "preview_order")
                with get_session_factory()() as db:
                    row = db.get(OrderConfirmation, prev["confirmation_id"])
                    row.expires_at = utcnow() - timedelta(seconds=5)
                    db.commit()
                err, exp = await _mcp_call(
                    app, tok_closed, "place_order", {"confirmation_id": prev["confirmation_id"]}
                )
                assert err and exp["code"] == "CONFIRMATION_EXPIRED"
                with get_session_factory()() as db:
                    assert db.query(Order).count() == 0

                # 5. SSE chat stream event ordering (tool_call -> token -> done)
                sr = await hc.post(
                    "/api/chat/stream",
                    headers={"Authorization": f"Bearer {tok_closed}"},
                    json={"message": "something nice"},
                )
                assert sr.status_code == 200
                ev_names = [
                    ln[6:].strip()
                    for ln in sr.text.splitlines()
                    if ln.startswith("event:")
                ]
                assert ev_names[0] == "tool_call"
                assert "token" in ev_names
                assert ev_names[-1] == "done"
                assert (
                    ev_names.index("tool_call")
                    < ev_names.index("token")
                    < ev_names.index("done")
                )
    finally:
        get_engine().dispose()
        get_settings.cache_clear()
