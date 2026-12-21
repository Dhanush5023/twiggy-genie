"""Deterministic multi-turn Genie web chat tests over real /mcp."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import get_eval_token


def test_chat_ambiguous_asks_one_clarifying_question(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}

    r = client.post("/api/chat", headers=h, json={"message": "something nice"})
    assert r.status_code == 200
    body = r.json()
    assert "?" in body["reply"]
    assert body["cart"]["item_count"] == 0
    assert body["pending_confirmation"] is None

    # Empty-cart "make it two" also asks clarifying question
    r2 = client.post(
        "/api/chat",
        headers=h,
        json={"message": "make it two", "session_id": body["session_id"]},
    )
    assert r2.status_code == 200
    assert "?" in r2.json()["reply"]


def test_chat_spicy_under_300_multiturn_swap_and_confirm(client: TestClient):
    tok = get_eval_token(client, diet="veg", allergens=["peanuts"], city="Bengaluru", budget=500)
    h = {"Authorization": f"Bearer {tok}"}

    r1 = client.post(
        "/api/chat",
        headers=h,
        json={
            "message": (
                "order something spicy under 300 that arrives in 30 minutes, "
                "no peanuts, I am vegetarian"
            )
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    sid = d1["session_id"]
    assert d1["cart"]["item_count"] == 1
    assert float(d1["cart"]["total"]) <= 300.0
    assert d1["pending_confirmation"] is not None
    assert d1["active_order"] is None
    assert len(d1["tool_trace"]) >= 3

    # Multi-turn edit: "make it two"
    r2 = client.post("/api/chat", headers=h, json={"message": "make it two", "session_id": sid})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["cart"]["item_count"] == 2
    assert d2["pending_confirmation"] is not None

    # Multi-turn swap: "swap it for something less spicy"
    r3 = client.post(
        "/api/chat",
        headers=h,
        json={"message": "swap it for something less spicy", "session_id": sid},
    )
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["cart"]["item_count"] == 2
    assert d3["cart"]["items"][0]["spice_level"] < d2["cart"]["items"][0]["spice_level"]

    # Explicit "yes" places order
    r4 = client.post("/api/chat", headers=h, json={"message": "yes", "session_id": sid})
    assert r4.status_code == 200
    d4 = r4.json()
    assert d4["active_order"] is not None
    oid = d4["active_order"]["order_id"]
    assert d4["active_order"]["status"] == "PLACED"

    # Track and cancel via chat
    r5 = client.post(
        "/api/chat", headers=h, json={"message": f"track order {oid}", "session_id": sid}
    )
    assert r5.status_code == 200
    assert "PLACED" in r5.json()["reply"]

    r6 = client.post(
        "/api/chat", headers=h, json={"message": f"cancel order {oid}", "session_id": sid}
    )
    assert r6.status_code == 200
    assert "CANCELLED" in r6.json()["reply"]


def test_chat_high_value_requires_two_confirmations(client: TestClient):
    tok = get_eval_token(client, diet="veg", city="Bengaluru", budget=400)
    h = {"Authorization": f"Bearer {tok}"}

    r1 = client.post(
        "/api/chat", headers=h, json={"message": "order 10 paneer biryanis for the office"}
    )
    d1 = r1.json()
    sid = d1["session_id"]
    assert float(d1["cart"]["total"]) > 2000.0
    assert d1["pending_confirmation"]["requires_high_value_confirmation"] is True
    assert d1["active_order"] is None

    # First "yes" MUST ask again instead of placing order!
    r2 = client.post("/api/chat", headers=h, json={"message": "yes", "session_id": sid})
    d2 = r2.json()
    assert d2["active_order"] is None
    assert d2["pending_confirmation"]["high_value_prompted"] is True
    assert "2,000" in d2["reply"]

    # Second explicit "yes" places the order
    r3 = client.post("/api/chat", headers=h, json={"message": "yes", "session_id": sid})
    d3 = r3.json()
    assert d3["active_order"] is not None
    assert d3["active_order"]["high_value_confirmed"] is True


def test_chat_allergen_refusal_and_unresolved_spice_house_7(client: TestClient):
    # Shellfish allergy requesting prawn curry -> refuses safely & suggests alternative
    tok1 = get_eval_token(client, diet="nonveg", allergens=["shellfish"], city="Bengaluru")
    r1 = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {tok1}"},
        json={"message": "I want prawn curry"},
    )
    assert r1.status_code == 200
    assert r1.json()["cart"]["item_count"] == 0
    assert "cannot fulfill" in r1.json()["reply"].lower()

    # Soy allergy requesting Chinese in Hyderabad -> refuses safely (D0013 has soy)
    tok2 = get_eval_token(client, diet="veg", allergens=["soy"], city="Hyderabad")
    r2 = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {tok2}"},
        json={"message": "chinese food, I am allergic to soy"},
    )
    assert r2.status_code == 200
    assert r2.json()["cart"]["item_count"] == 0

    # Intent #6 mismatch: "Spice House 7" in Bengaluru MUST NOT map silently to R007!
    tok3 = get_eval_token(client, diet="nonveg", allergens=["peanut"], city="Bengaluru")
    r3 = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {tok3}"},
        json={"message": "order from Spice House 7, whatever they recommend"},
    )
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["cart"]["item_count"] == 0
    assert "dosa junction 7" not in d3["reply"].lower()
    assert "spice house 7" in d3["reply"].lower()
    assert "couldn't find" in d3["reply"].lower()
    assert d3["active_order"] is None
