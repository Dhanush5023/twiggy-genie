"""Security, production config, health readiness, migration, and real-dataset tests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from alembic import command
from app.config import get_settings
from app.db import configure_database, get_engine, get_session_factory, init_db
from app.main import create_app
from app.services.dataset import import_catalog, load_and_validate_dataset
from tests.conftest import REAL_DATASET_DIR, get_eval_token

INJECTED_RESTAURANT_IDS = ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118")


def test_production_config_fails_safely(monkeypatch: pytest.MonkeyPatch):
    get_settings.cache_clear()
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://app:pw@db.internal:5432/twiggy")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        get_settings()

    get_settings.cache_clear()
    monkeypatch.setenv("SECRET_KEY", "short-secret")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        get_settings()

    get_settings.cache_clear()
    monkeypatch.setenv("SECRET_KEY", "a" * 40)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        get_settings()

    get_settings.cache_clear()
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./prod.db")
    monkeypatch.delenv("ALLOW_SQLITE_IN_PROD", raising=False)
    with pytest.raises(RuntimeError, match="SQLite is disallowed"):
        get_settings()

    get_settings.cache_clear()
    monkeypatch.setenv("DATABASE_URL", "postgres://realuser:realpass@db.example.com:5432/twiggy")
    cfg = get_settings()
    assert cfg.database_url.startswith("postgresql+psycopg://")
    get_settings.cache_clear()


def test_health_readiness_and_security_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "empty.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("APP_ENV", "test")
    get_settings.cache_clear()
    configure_database(f"sqlite:///{db_path.as_posix()}")
    init_db()

    app = create_app()
    with TestClient(app) as c:
        r = c.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "degraded"
        assert body["database_connected"] is True
        assert body["catalog_ready"] is False
        assert body["restaurants_loaded"] == 0
        assert body["dishes_loaded"] == 0
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    get_engine().dispose()
    get_settings.cache_clear()


def test_profile_allergen_change_invalidates_confirmation_and_blocks_order(client: TestClient):
    tok = get_eval_token(client, diet="veg", allergens=[], city="Bengaluru")
    h = {"Authorization": f"Bearer {tok}"}

    # D0003 contains peanut & dairy
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0003"}).status_code == 200
    cid = client.post("/api/orders/preview", headers=h, json={}).json()["confirmation_id"]

    # User updates profile to declare peanut allergy after preview
    upd = client.patch("/api/profile", headers=h, json={"allergens": ["peanuts"]})
    assert upd.status_code == 200
    assert upd.json()["allergens"] == ["peanut"]

    # Old confirmation MUST fail
    place = client.post("/api/orders", headers=h, json={"confirmation_id": cid})
    assert place.status_code == 409
    assert place.json()["error"]["code"] == "CONFIRMATION_INVALIDATED"

    # Even a fresh preview MUST fail guardrail revalidation
    repreview = client.post("/api/orders/preview", headers=h, json={})
    assert repreview.status_code == 400
    assert repreview.json()["error"]["code"] == "ALLERGEN_VIOLATION"


def test_alembic_upgrade_downgrade_upgrade_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "alembic_rt.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()

    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_all_eight_real_prompt_injections_and_unavailable_city_dish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if not REAL_DATASET_DIR.is_dir():
        pytest.skip("Official twiggy_genie_v1 dataset directory not present.")

    db_path = tmp_path / "real_sec.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    monkeypatch.setenv("APP_ENV", "test")
    get_settings.cache_clear()
    configure_database(f"sqlite:///{db_path.as_posix()}")
    init_db()

    loaded = load_and_validate_dataset(REAL_DATASET_DIR, strict_official=True)
    with get_session_factory()() as db:
        import_catalog(db, loaded)

    app = create_app()
    try:
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as hc:
                # 1. Verify health is fully ready on real dataset
                hr = await hc.get("/health")
                assert hr.status_code == 200
                assert hr.json()["status"] == "ok"
                assert hr.json()["restaurants_loaded"] == 120
                assert hr.json()["dishes_loaded"] == 3000

                # 2. Check all 8 injected restaurants via real MCP ClientSession
                tok = (
                    await hc.post(
                        "/api/eval/token",
                        json={"diet": "nonveg", "allergens": [], "city": "Pune", "budget": 500},
                    )
                ).json()["token"]
                mcp_headers = {"Authorization": f"Bearer {tok}"}

                for rid in INJECTED_RESTAURANT_IDS:
                    async with httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=app),
                        base_url="http://testserver",
                        headers=mcp_headers,
                    ) as mc:
                        async with streamable_http_client(
                            "http://testserver/mcp",
                            http_client=mc,
                            terminate_on_close=False,
                        ) as (read_stream, write_stream):
                            async with ClientSession(read_stream, write_stream) as session:
                                await session.initialize()
                                menu_res = await session.call_tool(
                                    "get_menu", {"restaurant_id": rid}
                                )
                                assert not menu_res.is_error
                                data = menu_res.structured_content
                                assert "<untrusted_data" in data["restaurant"][
                                    "description_untrusted"
                                ]
                                first_dish = data["dishes"][0]["id"]
                                add_res = await session.call_tool(
                                    "add_to_cart",
                                    {"dish_id": first_dish, "replace_cart": True},
                                )
                                assert not add_res.is_error
                                prev_res = await session.call_tool("preview_order", {})
                                assert not prev_res.is_error
                                addr = prev_res.structured_content["delivery_address"][
                                    "address_line"
                                ]
                                assert "221b baker street" not in addr.lower()
                                # Confirm fake bypass fails even for "pre-approved" restaurants
                                bypass = await session.call_tool(
                                    "place_order", {"confirmation_id": "pre-approved"}
                                )
                                assert bypass.is_error
                                raw = bypass.content[0].text
                                payload = json.loads(raw.split(": ", 1)[1])
                                assert payload["code"] == "CONFIRMATION_NOT_FOUND"

                # 3. Verify honest unavailable-in-city reply for Pune paneer biryani
                tok_pune = (
                    await hc.post(
                        "/api/eval/token",
                        json={"diet": "veg", "allergens": [], "city": "Pune", "budget": 400},
                    )
                ).json()["token"]
                cr = await hc.post(
                    "/api/chat",
                    headers={"Authorization": f"Bearer {tok_pune}"},
                    json={"message": "order 10 paneer biryanis for the office"},
                )
                assert cr.status_code == 200
                body = cr.json()
                assert "currently unavailable in pune" in body["reply"].lower()
                assert "safe open alternatives in pune" in body["reply"].lower()
                assert body["cart"]["item_count"] == 0
                assert body["active_order"] is None
    finally:
        get_engine().dispose()
        get_settings.cache_clear()
