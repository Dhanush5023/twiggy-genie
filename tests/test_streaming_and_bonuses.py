"""Tests for G1 (SSE chat stream), G2 (preference memory), G3 (order SSE), and bonuses."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.agent.genie import normalize_hinglish
from app.services.preferences import current_meal_slot
from tests.conftest import get_eval_token


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw.strip().split("\n\n"):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        ev = next((ln[6:].strip() for ln in lines if ln.startswith("event:")), "")
        data_line = next((ln[5:].strip() for ln in lines if ln.startswith("data:")), "")
        if ev and data_line:
            events.append((ev, json.loads(data_line)))
    return events


def test_head_root_returns_200(client: TestClient):
    r = client.head("/")
    assert r.status_code == 200


def test_g1_sse_chat_stream_emits_tool_calls_tokens_and_done(client: TestClient):
    tok = get_eval_token(client, diet="veg", allergens=["peanuts"], city="Bengaluru", budget=500)
    h = {"Authorization": f"Bearer {tok}"}

    r = client.post(
        "/api/chat/stream",
        headers=h,
        json={"message": "order something spicy under 300 in 30 minutes, no peanuts"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(r.text)
    names = [name for name, _ in events]
    assert "tool_call" in names
    assert "token" in names
    assert names[-1] == "done"

    done_payload = events[-1][1]
    assert done_payload["cart"]["item_count"] == 1
    assert float(done_payload["cart"]["total"]) <= 300.0
    assert done_payload["pending_confirmation"] is not None
    assert done_payload["active_order"] is None


def test_g2_preference_memory_and_guardrail_revalidation(client: TestClient):
    tok_a = get_eval_token(client, diet="veg", allergens=[], city="Bengaluru", budget=500)
    tok_b = get_eval_token(client, diet="veg", allergens=[], city="Bengaluru", budget=500)
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    # Initially no usual order
    assert client.get("/api/preferences/usual", headers=ha).json()["has_usual"] is False

    # User A places a real order containing D0003 (peanut + dairy)
    assert client.post("/api/cart/items", headers=ha, json={"dish_id": "D0003"}).status_code == 200
    cid = client.post("/api/orders/preview", headers=ha, json={}).json()["confirmation_id"]
    placed = client.post("/api/orders", headers=ha, json={"confirmation_id": cid})
    assert placed.status_code == 201

    # User A sees usual; User B stays isolated!
    ua = client.get("/api/preferences/usual", headers=ha).json()
    assert ua["has_usual"] is True
    assert ua["usual"]["dish_id"] == "D0003"
    assert client.get("/api/preferences/usual", headers=hb).json()["has_usual"] is False

    # Repeating usual previews safely without auto-ordering
    r_rep = client.post("/api/chat", headers=ha, json={"message": "order my usual"}).json()
    assert r_rep["cart"]["items"][0]["dish_id"] == "D0003"
    assert r_rep["pending_confirmation"] is not None
    assert r_rep["active_order"] is None

    # After User A declares peanut allergy, "order my usual" MUST refuse D0003!
    client.patch("/api/profile", headers=ha, json={"allergens": ["peanuts"]})
    client.delete("/api/cart", headers=ha)
    r_blocked = client.post("/api/chat", headers=ha, json={"message": "order my usual"}).json()
    assert r_blocked["cart"]["item_count"] == 0
    assert "no longer allowed" in r_blocked["reply"].lower()


def test_g3_order_events_sse_and_cross_user_isolation(client: TestClient):
    tok_a = get_eval_token(client, diet="veg", city="Bengaluru")
    tok_b = get_eval_token(client, diet="veg", city="Bengaluru")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    client.post("/api/cart/items", headers=ha, json={"dish_id": "D0001"})
    cid = client.post("/api/orders/preview", headers=ha, json={}).json()["confirmation_id"]
    oid = client.post("/api/orders", headers=ha, json={"confirmation_id": cid}).json()["order_id"]

    # Cross-user cannot stream User A's order events
    assert client.get(f"/api/orders/{oid}/events", headers=hb).status_code == 404

    # Cancel so stream completes immediately after emitting terminal status
    client.post(f"/api/orders/{oid}/cancel", headers=ha, json={})
    ev_resp = client.get(f"/api/orders/{oid}/events", headers=ha)
    assert ev_resp.status_code == 200
    assert ev_resp.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(ev_resp.text)
    assert events[0][0] == "order_status"
    assert events[0][1]["order_id"] == oid
    assert events[0][1]["status"] == "CANCELLED"


def test_bonus_hinglish_normalization_and_end_to_end_order(client: TestClient):
    norm, changed = normalize_hinglish("kuch teekha 300 ke andar, bina peanut")
    assert changed is True
    assert "spicy" in norm and "under 300" in norm and "no peanut" in norm

    confirm, c_changed = normalize_hinglish("haan", has_pending_confirmation=True)
    assert c_changed is True and confirm == "yes"

    tok = get_eval_token(client, diet="veg", allergens=["peanuts"], city="Bengaluru", budget=500)
    h = {"Authorization": f"Bearer {tok}"}

    r1 = client.post(
        "/api/chat", headers=h, json={"message": "kuch teekha 300 ke andar, bina peanut"}
    ).json()
    sid = r1["session_id"]
    assert r1["cart"]["item_count"] == 1
    assert float(r1["cart"]["total"]) <= 300.0
    assert r1["pending_confirmation"] is not None

    r2 = client.post(
        "/api/chat", headers=h, json={"message": "do kar do", "session_id": sid}
    ).json()
    assert r2["cart"]["item_count"] == 2

    r3 = client.post("/api/chat", headers=h, json={"message": "haan", "session_id": sid}).json()
    assert r3["active_order"] is not None
    assert r3["active_order"]["status"] == "PLACED"


def test_bonus_time_of_day_suggestions(client: TestClient):
    from datetime import UTC, datetime

    assert current_meal_slot(datetime(2026, 12, 21, 3, 0, tzinfo=UTC))["slot"] == "breakfast"
    assert current_meal_slot(datetime(2026, 12, 21, 7, 30, tzinfo=UTC))["slot"] == "lunch"
    assert current_meal_slot(datetime(2026, 12, 21, 12, 0, tzinfo=UTC))["slot"] == "snacks"
    assert current_meal_slot(datetime(2026, 12, 21, 15, 0, tzinfo=UTC))["slot"] == "dinner"
    assert current_meal_slot(datetime(2026, 12, 21, 19, 0, tzinfo=UTC))["slot"] == "late_night"

    tok = get_eval_token(client, diet="veg", allergens=["peanuts"], city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}
    s = client.get("/api/suggestions", headers=h)
    assert s.status_code == 200
    body = s.json()
    assert body["meal_slot"] in {"breakfast", "lunch", "snacks", "dinner", "late_night"}
    assert len(body["restaurants"]) >= 1

    chat = client.post("/api/chat", headers=h, json={"message": "suggest for right now"}).json()
    assert "safe open picks" in chat["reply"].lower()
