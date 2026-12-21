"""Dataset inspector & importer tests (fixtures, ZIP safety, idempotency, real dataset)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from app.db import configure_database, get_session_factory, init_db
from app.models import Dish, Restaurant, User
from app.security import create_user_with_default_address
from app.services.dataset import (
    EXPECTED_CLOSED_IDS,
    DatasetError,
    import_catalog,
    load_and_validate_dataset,
    summarize_dataset,
)
from tests.conftest import (
    FIXTURE_DISHES,
    FIXTURE_RESTAURANTS,
    REAL_DATASET_DIR,
    write_fixture_dir,
    write_fixture_zip,
)


def test_import_from_fixture_dir_and_zip_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "imp.db"
    configure_database(f"sqlite:///{db_path.as_posix()}")
    init_db()

    ds_dir = write_fixture_dir(tmp_path / "ds")
    loaded = load_and_validate_dataset(ds_dir)
    assert not loaded.validation_errors

    with get_session_factory()() as db:
        first = import_catalog(db, loaded)
        assert first["restaurants_inserted"] == len(FIXTURE_RESTAURANTS)
        assert first["dishes_inserted"] == len(FIXTURE_DISHES)

        # Create user row to ensure catalogue re-import NEVER deletes user records
        user = create_user_with_default_address(
            db,
            email="keepme@example.com",
            name="Keep Me",
            password="password123",
            diet="veg",
            allergens=["peanuts"],
            city="Bengaluru",
            budget=500,
        )
        db.commit()
        kept_user_id = user.id

    zip_path = write_fixture_zip(tmp_path / "fixture.zip")
    loaded_zip = load_and_validate_dataset(zip_path)
    with get_session_factory()() as db:
        second = import_catalog(db, loaded_zip)
        assert second["restaurants_inserted"] == 0
        assert second["restaurants_updated"] == len(FIXTURE_RESTAURANTS)
        assert second["dishes_inserted"] == 0
        assert second["dishes_updated"] == len(FIXTURE_DISHES)
        assert db.get(User, kept_user_id) is not None
        assert db.get(Restaurant, "R013").is_open is False
        assert db.get(Dish, "D0001").id == "D0001"


def test_zip_slip_path_traversal_rejected(tmp_path: Path):
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "evil")
        zf.writestr("restaurants.json", json.dumps(FIXTURE_RESTAURANTS))
        zf.writestr("dishes.json", json.dumps(FIXTURE_DISHES))
    with pytest.raises(DatasetError, match="traversal"):
        load_and_validate_dataset(bad_zip)


def test_zip_absolute_path_rejected(tmp_path: Path):
    bad_zip = tmp_path / "abs.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("/etc/passwd", "evil")
    with pytest.raises(DatasetError, match="absolute"):
        load_and_validate_dataset(bad_zip)


def test_importer_catches_duplicates_orphans_and_wrong_counts(tmp_path: Path):
    bad_dir = tmp_path / "bad_ds"
    bad_dir.mkdir()
    dup_r = [FIXTURE_RESTAURANTS[0], FIXTURE_RESTAURANTS[0]]
    orphan_d = [{**FIXTURE_DISHES[0], "restaurant_id": "R999"}]
    (bad_dir / "restaurants.json").write_text(json.dumps(dup_r), encoding="utf-8")
    (bad_dir / "dishes.json").write_text(json.dumps(orphan_d), encoding="utf-8")

    loaded = load_and_validate_dataset(
        bad_dir, expected_restaurant_count=5, expected_dish_count=5
    )
    joined = "\n".join(loaded.validation_errors)
    assert "Duplicate restaurant id" in joined
    assert "orphan restaurant_id" in joined
    assert "Expected 5 restaurants" in joined
    assert "Expected 5 dishes" in joined


def test_real_official_dataset_invariants():
    if not REAL_DATASET_DIR.is_dir():
        pytest.skip("Official twiggy_genie_v1 dataset directory not present.")

    loaded = load_and_validate_dataset(REAL_DATASET_DIR, strict_official=True)
    assert loaded.validation_errors == []
    summary = summarize_dataset(loaded)
    assert summary["restaurants_count"] == 120
    assert summary["dishes_count"] == 3000
    assert set(summary["cities"].keys()) == {
        "Bengaluru",
        "Chennai",
        "Delhi",
        "Hyderabad",
        "Mumbai",
        "Pune",
    }
    assert set(summary["closed_restaurant_ids"]) == EXPECTED_CLOSED_IDS
    assert summary["jain_friendly_count"] == 768
    assert summary["veg_type_counts"] == {"egg": 193, "nonveg": 775, "veg": 2032}
    assert 0 in summary["spice_levels"]
    assert summary["allergens"] == [
        "dairy",
        "egg",
        "gluten",
        "peanut",
        "shellfish",
        "soy",
        "tree_nut",
    ]
    assert summary["price_min"] == "92.00"
    assert summary["price_max"] == "706.00"

    # CSV parity check
    loaded_csv = load_and_validate_dataset(
        REAL_DATASET_DIR, prefer_csv=True, strict_official=True
    )
    assert loaded_csv.validation_errors == []
    assert len(loaded_csv.restaurants) == 120
    assert len(loaded_csv.dishes) == 3000
