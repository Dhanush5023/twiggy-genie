"""Optional PostgreSQL integration test (skipped cleanly when TEST_POSTGRES_URL is unset)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.db import configure_database, get_session_factory, init_db
from app.services.dataset import import_catalog, load_and_validate_dataset
from tests.conftest import write_fixture_dir


def test_postgres_optional_integration(tmp_path: Path):
    pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
    if not pg_url:
        pytest.skip("TEST_POSTGRES_URL is not configured; skipping PostgreSQL integration test.")

    configure_database(pg_url)
    init_db()
    fixture = write_fixture_dir(tmp_path / "pg_fixture")
    loaded = load_and_validate_dataset(fixture)
    with get_session_factory()() as db:
        counts = import_catalog(db, loaded)
    assert counts["total_restaurants_in_payload"] > 0
