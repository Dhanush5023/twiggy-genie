"""Commerce API tests: search, ETA, cart, guardrails, lifecycle, confirmation & concurrency."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from fastapi.testclient import TestClient

from app.db import get_session_factory
from app.models import OrderConfirmation, Restaurant, utcnow
from app.services.orders import place_order
from tests.conftest import get_eval_token


def test_restaurant_and_menu_filtering_with_eta(client: TestClient):
    tok = get_eval_token(client, diet="jain", allergens=["tree nuts"], city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}

    res = client.get("/api/restaurants?open_only=true&min_rating=4.0", headers=h)
    assert res.status_code == 200
    data = res.json()
    ids = [r["id"] for r in data["restaurants"]]
    assert "R001" in ids
    assert "R013" not in ids  # closed
    assert all(r["estimated_eta_minutes"] > 0 for r in data["restaurants"])

    menu = client.get("/api/restaurants/R001/menu", headers=h)
    assert menu.status_code == 200
    dish_ids = [d["id"] for d in menu.json()["dishes"]]
    assert "D0002" in dish_ids  # Plain Idli (jain, no allergens)
    assert "D0008" in dish_ids  # Mild Paneer Pulao (jain, no allergens)
    assert "D0001" not in dish_ids  # veg but not jain
    assert "D0006" not in dish_ids  # jain but contains tree_nut!
    assert "D0004" not in dish_ids  # egg
    assert "D0005" not in dish_ids  # nonveg


def test_closed_restaurant_rejected_at_add_and_at_placement(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}

    # Closed at add_to_cart
    closed_add = client.post("/api/cart/items", headers=h, json={"dish_id": "D0010"})
    assert closed_add.status_code == 400
    assert closed_add.json()["error"]["code"] == "RESTAURANT_CLOSED"

    # Add from open R001, preview, THEN close R001 before placement
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0001"}).status_code == 200
    prev = client.post("/api/orders/preview", headers=h, json={}).json()
    with get_session_factory()() as db:
        r = db.get(Restaurant, "R001")
        r.is_open = False
        db.commit()

    place = client.post(
        "/api/orders", headers=h, json={"confirmation_id": prev["confirmation_id"]}
    )
    assert place.status_code == 400
    assert place.json()["error"]["code"] == "RESTAURANT_CLOSED"


def test_order_lifecycle_and_cancellation_rules(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}

    client.post("/api/cart/items", headers=h, json={"dish_id": "D0001"})
    prev = client.post("/api/orders/preview", headers=h, json={}).json()
    order = client.post(
        "/api/orders", headers=h, json={"confirmation_id": prev["confirmation_id"]}
    ).json()
    oid = order["order_id"]
    assert order["status"] == "PLACED"

    for expected in ("ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY"):
        adv = client.post(f"/api/orders/{oid}/advance", headers=h)
        assert adv.status_code == 200
        assert adv.json()["status"] == expected

    # Cannot cancel once OUT_FOR_DELIVERY
    bad_cancel = client.post(f"/api/orders/{oid}/cancel", headers=h, json={})
    assert bad_cancel.status_code == 409

    # Advance to DELIVERED and reject advancing further
    assert client.post(f"/api/orders/{oid}/advance", headers=h).json()["status"] == "DELIVERED"
    assert client.post(f"/api/orders/{oid}/advance", headers=h).status_code == 409
    assert client.post(f"/api/orders/{oid}/cancel", headers=h, json={}).status_code == 409

    # Verify history recorded every transition in order
    tracked = client.get(f"/api/orders/{oid}", headers=h).json()
    assert [e["to_status"] for e in tracked["status_history"]] == [
        "PLACED",
        "ACCEPTED",
        "PREPARING",
        "OUT_FOR_DELIVERY",
        "DELIVERED",
    ]

    # Fresh order can be cancelled while PLACED
    client.post("/api/cart/items", headers=h, json={"dish_id": "D0002"})
    prev2 = client.post("/api/orders/preview", headers=h, json={}).json()
    oid2 = client.post(
        "/api/orders", headers=h, json={"confirmation_id": prev2["confirmation_id"]}
    ).json()["order_id"]
    cancelled = client.post(
        f"/api/orders/{oid2}/cancel", headers=h, json={"reason": "Changed mind"}
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    # Cannot advance cancelled order
    assert client.post(f"/api/orders/{oid2}/advance", headers=h).status_code == 409


def test_confirmation_expiry_cart_mutation_and_high_value_gate(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru", budget=400)
    h = {"Authorization": f"Bearer {tok}"}

    # 1. Expired confirmation rejected
    client.post("/api/cart/items", headers=h, json={"dish_id": "D0001"})
    prev = client.post("/api/orders/preview", headers=h, json={}).json()
    cid = prev["confirmation_id"]
    with get_session_factory()() as db:
        row = db.get(OrderConfirmation, cid)
        row.expires_at = utcnow() - timedelta(seconds=10)
        db.commit()
    expired = client.post("/api/orders", headers=h, json={"confirmation_id": cid})
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "CONFIRMATION_EXPIRED"

    # 2. Mutating cart after preview invalidates confirmation
    prev2 = client.post("/api/orders/preview", headers=h, json={}).json()
    cid2 = prev2["confirmation_id"]
    client.post("/api/cart/items", headers=h, json={"dish_id": "D0002"})
    stale = client.post("/api/orders", headers=h, json={"confirmation_id": cid2})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CONFIRMATION_INVALIDATED"

    # 3. > ₹2,000 requires confirm_high_value=true
    client.delete("/api/cart", headers=h)
    client.post("/api/cart/items", headers=h, json={"dish_id": "D0007", "quantity": 10})
    hv_prev = client.post("/api/orders/preview", headers=h, json={}).json()
    assert hv_prev["requires_high_value_confirmation"] is True
    assert hv_prev["exceeds_user_budget"] is True
    hv_cid = hv_prev["confirmation_id"]

    blocked = client.post("/api/orders", headers=h, json={"confirmation_id": hv_cid})
    assert blocked.status_code == 400
    assert blocked.json()["error"]["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED"

    # Confirmation remained PENDING so second explicit confirm succeeds
    ok = client.post(
        "/api/orders",
        headers=h,
        json={"confirmation_id": hv_cid, "confirm_high_value": True},
    )
    assert ok.status_code == 201
    assert ok.json()["high_value_confirmed"] is True

    # Reusing consumed confirmation fails
    reuse = client.post(
        "/api/orders",
        headers=h,
        json={"confirmation_id": hv_cid, "confirm_high_value": True},
    )
    assert reuse.status_code == 409
    assert reuse.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"


def test_concurrent_duplicate_place_order_creates_only_one_order(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}
    profile = client.get("/api/profile", headers=h).json()
    user_id = profile["id"]

    client.post("/api/cart/items", headers=h, json={"dish_id": "D0001"})
    cid = client.post("/api/orders/preview", headers=h, json={}).json()["confirmation_id"]

    from app.models import User

    def attempt_place(_: int) -> str:
        with get_session_factory()() as db:
            user = db.get(User, user_id)
            try:
                res = place_order(db, user, confirmation_id=cid)
                return f"OK:{res['order_id']}"
            except Exception as exc:
                return f"ERR:{type(exc).__name__}:{getattr(exc, 'code', '')}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt_place, range(2)))

    successes = [o for o in outcomes if o.startswith("OK:")]
    errors = [o for o in outcomes if o.startswith("ERR:")]
    assert len(successes) == 1, outcomes
    assert len(errors) == 1, outcomes
