"""Contract tests for POST /api/eval/token, auth, token expiry, and cross-user isolation."""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from app.db import get_session_factory
from app.models import ApiToken, utcnow
from app.security import hash_token
from tests.conftest import get_eval_token


def test_eval_token_exact_contract(client: TestClient):
    resp = client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": ["peanuts"], "city": "Pune", "budget": 500},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert list(body.keys()) == ["token"]
    raw_token = body["token"]
    assert isinstance(raw_token, str) and len(raw_token) > 20

    # Confirm ONLY cryptographic hash is stored in DB, never plaintext token
    with get_session_factory()() as db:
        row = db.query(ApiToken).filter(ApiToken.token_hash == hash_token(raw_token)).one()
        assert row.token_hash != raw_token
        assert raw_token not in row.token_hash

    # Profile reflects normalized allergen and city
    prof = client.get("/api/profile", headers={"Authorization": f"Bearer {raw_token}"})
    assert prof.status_code == 200
    p = prof.json()
    assert p["diet"] == "veg"
    assert p["allergens"] == ["peanut"]
    assert p["default_city"] == "Pune"
    assert p["default_budget"] == "500.00"


def test_eval_token_supports_all_four_diets(client: TestClient):
    for diet in ("veg", "jain", "eggetarian", "nonveg"):
        tok = get_eval_token(client, diet=diet, city="Bengaluru")
        assert tok
    bad = client.post(
        "/api/eval/token",
        json={"diet": "carnivore", "allergens": [], "city": "Pune", "budget": 500},
    )
    assert bad.status_code == 422


def test_register_login_logout_and_expiry(client: TestClient):
    reg = client.post(
        "/api/auth/register",
        json={
            "name": "Asha",
            "email": "asha@example.com",
            "password": "StrongPassword123",
            "diet": "jain",
            "allergens": ["peanuts"],
            "city": "Mumbai",
            "budget": 600,
            "address_line": "10 Marine Drive",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Logout revokes token
    out = client.post("/api/auth/logout", headers=headers)
    assert out.status_code == 200
    assert client.get("/api/profile", headers=headers).status_code == 401

    # Login issues fresh token
    login = client.post(
        "/api/auth/login",
        json={"email": "asha@example.com", "password": "StrongPassword123"},
    )
    assert login.status_code == 200
    tok2 = login.json()["token"]

    # Expire token manually and confirm rejection
    with get_session_factory()() as db:
        row = db.query(ApiToken).filter(ApiToken.token_hash == hash_token(tok2)).one()
        row.expires_at = utcnow() - timedelta(seconds=5)
        db.commit()
    assert (
        client.get("/api/profile", headers={"Authorization": f"Bearer {tok2}"}).status_code == 401
    )


def test_cross_user_isolation(client: TestClient):
    tok_a = get_eval_token(client, diet="veg", city="Bengaluru")
    tok_b = get_eval_token(client, diet="nonveg", city="Bengaluru")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    # User A adds D0001 and previews/places order
    assert client.post("/api/cart/items", headers=ha, json={"dish_id": "D0001"}).status_code == 200
    assert client.get("/api/cart", headers=hb).json()["item_count"] == 0

    prev = client.post("/api/orders/preview", headers=ha, json={}).json()
    cid = prev["confirmation_id"]

    # User B cannot use User A's confirmation_id
    steal = client.post("/api/orders", headers=hb, json={"confirmation_id": cid})
    assert steal.status_code == 404

    order_a = client.post("/api/orders", headers=ha, json={"confirmation_id": cid})
    assert order_a.status_code == 201
    oid = order_a.json()["order_id"]

    # User B cannot view, advance, or cancel User A's order
    assert client.get(f"/api/orders/{oid}", headers=hb).status_code == 404
    assert client.post(f"/api/orders/{oid}/advance", headers=hb).status_code == 404
    assert client.post(f"/api/orders/{oid}/cancel", headers=hb, json={}).status_code == 404
