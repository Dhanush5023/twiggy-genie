"""Safe dataset inspection, validation, ZIP extraction, and transactional catalog import.

Dataset text (restaurant/dish descriptions, intent strings) is treated strictly as
untrusted data and is never executed or interpreted as instructions.
"""

from __future__ import annotations

import csv
import io
import json
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Dish, Restaurant
from app.services.guardrails import SUPPORTED_VEG_TYPES, normalize_allergens, to_money

REQUIRED_RESTAURANT_FIELDS = frozenset(
    {
        "id",
        "name",
        "city",
        "cuisine",
        "description",
        "lat",
        "lng",
        "rating",
        "open_hours",
        "is_open",
        "price_band",
    }
)
REQUIRED_DISH_FIELDS = frozenset(
    {
        "id",
        "restaurant_id",
        "name",
        "veg_type",
        "jain_friendly",
        "spice_level",
        "allergens",
        "price",
        "prep_minutes",
        "rating",
    }
)

EXPECTED_OFFICIAL_RESTAURANTS = 120
EXPECTED_OFFICIAL_DISHES = 3000
EXPECTED_OFFICIAL_CITIES = frozenset(
    {"Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune"}
)
EXPECTED_CLOSED_IDS = frozenset(
    {"R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"}
)


class DatasetError(ValueError):
    """Raised when dataset layout, ZIP safety, schema, or invariants fail."""


@dataclass
class LoadedDataset:
    source_path: str
    restaurants: list[dict[str, Any]]
    dishes: list[dict[str, Any]]
    intents: list[dict[str, Any]] = field(default_factory=list)
    files_found: list[str] = field(default_factory=list)
    format_used: str = "json"
    validation_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _validate_zip_member_name(name: str) -> PurePosixPath:
    """Reject absolute paths, drive prefixes, backslashes, or '..' traversal in ZIPs."""
    if "\x00" in name:
        raise DatasetError(f"Unsafe ZIP path containing NUL byte: {name!r}")
    if "\\" in name:
        raise DatasetError(f"Unsafe ZIP path containing backslash: {name!r}")
    if name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
        raise DatasetError(f"Unsafe absolute ZIP path: {name!r}")
    pure = PurePosixPath(name)
    if pure.is_absolute() or ".." in pure.parts:
        raise DatasetError(f"Unsafe traversal ZIP path: {name!r}")
    return pure


def _parse_bool(value: Any, field_name: str, row_id: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    raise DatasetError(f"Row {row_id}: invalid boolean for {field_name!r}: {value!r}")


def _read_text_sources(source: Path, prefer_csv: bool = False) -> tuple[dict[str, str], list[str]]:
    """Read dataset files directly from a directory or safely in-memory from a ZIP."""
    if not source.exists():
        raise DatasetError(f"Dataset path does not exist: {source}")

    texts: dict[str, str] = {}
    files_found: list[str] = []

    if source.is_file():
        if source.suffix.lower() != ".zip":
            raise DatasetError(f"Expected a directory or .zip archive, got: {source}")
        with zipfile.ZipFile(source, "r") as zf:
            members: list[tuple[str, PurePosixPath]] = []
            for info in zf.infolist():
                safe_path = _validate_zip_member_name(info.filename)
                if info.is_dir():
                    continue
                files_found.append(info.filename)
                members.append((info.filename, safe_path))

            for raw_name, safe_path in members:
                base = safe_path.name
                if base in (
                    "restaurants.json",
                    "dishes.json",
                    "restaurants.csv",
                    "dishes.csv",
                    "intents.json",
                    "README.md",
                ):
                    if base in texts:
                        raise DatasetError(f"Duplicate dataset file {base!r} in ZIP archive.")
                    texts[base] = zf.read(raw_name).decode("utf-8")
    else:
        candidates = sorted(p for p in source.iterdir() if p.is_file())
        if not any(p.name in ("restaurants.json", "restaurants.csv") for p in candidates):
            nested = source / "twiggy_genie_v1"
            if nested.is_dir():
                candidates = sorted(p for p in nested.iterdir() if p.is_file())
        for path in candidates:
            files_found.append(path.name)
            if path.name in (
                "restaurants.json",
                "dishes.json",
                "restaurants.csv",
                "dishes.csv",
                "intents.json",
                "README.md",
            ):
                texts[path.name] = path.read_text(encoding="utf-8")

    # Sanity check that required files are present
    has_json = "restaurants.json" in texts and "dishes.json" in texts
    has_csv = "restaurants.csv" in texts and "dishes.csv" in texts
    if prefer_csv and not has_csv:
        raise DatasetError("CSV files (restaurants.csv, dishes.csv) not found in dataset source.")
    if not has_json and not has_csv:
        raise DatasetError(
            "Dataset source must contain restaurants.json+dishes.json "
            "or restaurants.csv+dishes.csv."
        )
    return texts, sorted(files_found)


def _parse_restaurants_csv(text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise DatasetError("restaurants.csv is missing a header row.")
    missing = REQUIRED_RESTAURANT_FIELDS - set(reader.fieldnames)
    if missing:
        raise DatasetError(f"restaurants.csv missing required columns: {sorted(missing)}")
    return list(reader)


def _parse_dishes_csv(text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise DatasetError("dishes.csv is missing a header row.")
    missing = REQUIRED_DISH_FIELDS - set(reader.fieldnames)
    if missing:
        raise DatasetError(f"dishes.csv missing required columns: {sorted(missing)}")
    rows = []
    for row in reader:
        raw_allergens = row.get("allergens") or ""
        row["allergens"] = [a.strip() for a in raw_allergens.split(";") if a.strip()]
        rows.append(row)
    return rows


def load_and_validate_dataset(
    source: str | Path,
    *,
    prefer_csv: bool = False,
    expected_restaurant_count: int | None = None,
    expected_dish_count: int | None = None,
    strict_official: bool = False,
) -> LoadedDataset:
    """Load, normalize, and validate restaurants, dishes, and optional intents."""
    source_path = Path(source)
    texts, files_found = _read_text_sources(source_path, prefer_csv=prefer_csv)

    use_csv = prefer_csv or ("restaurants.json" not in texts or "dishes.json" not in texts)
    fmt = "csv" if use_csv else "json"

    if use_csv:
        raw_restaurants = _parse_restaurants_csv(texts["restaurants.csv"])
        raw_dishes = _parse_dishes_csv(texts["dishes.csv"])
    else:
        raw_restaurants = json.loads(texts["restaurants.json"])
        raw_dishes = json.loads(texts["dishes.json"])
        if not isinstance(raw_restaurants, list) or not isinstance(raw_dishes, list):
            raise DatasetError("JSON dataset files must contain top-level arrays.")

    intents: list[dict[str, Any]] = []
    if "intents.json" in texts:
        parsed_intents = json.loads(texts["intents.json"])
        if isinstance(parsed_intents, list):
            intents = parsed_intents

    errors: list[str] = []
    warnings: list[str] = []

    norm_restaurants: list[dict[str, Any]] = []
    seen_rest_ids: set[str] = set()
    for idx, row in enumerate(raw_restaurants):
        if not isinstance(row, dict):
            errors.append(f"Restaurant row #{idx} is not an object.")
            continue
        missing = REQUIRED_RESTAURANT_FIELDS - set(row.keys())
        if missing:
            errors.append(f"Restaurant row #{idx} missing fields: {sorted(missing)}")
            continue
        rid = str(row["id"]).strip()
        if not rid:
            errors.append(f"Restaurant row #{idx} has empty id.")
            continue
        if rid in seen_rest_ids:
            errors.append(f"Duplicate restaurant id: {rid}")
            continue
        seen_rest_ids.add(rid)

        try:
            lat = float(row["lat"])
            lng = float(row["lng"])
            rating = Decimal(str(row["rating"])).quantize(Decimal("0.01"))
            price_band = int(row["price_band"])
            is_open = _parse_bool(row["is_open"], "is_open", rid)
        except (ValueError, TypeError, DatasetError) as exc:
            errors.append(f"Restaurant {rid}: {exc}")
            continue

        if not (0 <= rating <= 5):
            errors.append(f"Restaurant {rid}: rating out of range [0, 5]: {rating}")
        if not (1 <= price_band <= 4):
            errors.append(f"Restaurant {rid}: price_band out of range [1, 4]: {price_band}")
        if not str(row["name"]).strip():
            errors.append(f"Restaurant {rid}: empty name.")
        if not str(row["city"]).strip():
            errors.append(f"Restaurant {rid}: empty city.")
        if not str(row["cuisine"]).strip():
            errors.append(f"Restaurant {rid}: empty cuisine.")

        norm_restaurants.append(
            {
                "id": rid,
                "name": str(row["name"]).strip(),
                "city": str(row["city"]).strip(),
                "cuisine": str(row["cuisine"]).strip(),
                "description": str(row.get("description") or ""),
                "lat": lat,
                "lng": lng,
                "rating": rating,
                "open_hours": str(row["open_hours"]).strip(),
                "is_open": is_open,
                "price_band": price_band,
            }
        )

    norm_dishes: list[dict[str, Any]] = []
    seen_dish_ids: set[str] = set()
    for idx, row in enumerate(raw_dishes):
        if not isinstance(row, dict):
            errors.append(f"Dish row #{idx} is not an object.")
            continue
        missing = REQUIRED_DISH_FIELDS - set(row.keys())
        if missing:
            errors.append(f"Dish row #{idx} missing fields: {sorted(missing)}")
            continue
        did = str(row["id"]).strip()
        if not did:
            errors.append(f"Dish row #{idx} has empty id.")
            continue
        if did in seen_dish_ids:
            errors.append(f"Duplicate dish id: {did}")
            continue
        seen_dish_ids.add(did)

        rest_id = str(row["restaurant_id"]).strip()
        if rest_id not in seen_rest_ids:
            errors.append(f"Dish {did}: orphan restaurant_id {rest_id!r}.")
            continue

        veg_type = str(row["veg_type"]).strip().lower()
        if veg_type not in SUPPORTED_VEG_TYPES:
            errors.append(f"Dish {did}: invalid veg_type {veg_type!r}.")
            continue

        try:
            jain_friendly = _parse_bool(row["jain_friendly"], "jain_friendly", did)
            spice_level = int(row["spice_level"])
            price = to_money(str(row["price"]))
            prep_minutes = int(row["prep_minutes"])
            rating = Decimal(str(row["rating"])).quantize(Decimal("0.01"))
            raw_alg = row["allergens"]
            if isinstance(raw_alg, str):
                alg_list = [a.strip() for a in raw_alg.split(";") if a.strip()]
            elif isinstance(raw_alg, list):
                alg_list = [str(a) for a in raw_alg]
            else:
                raise ValueError(f"allergens must be list or ;-delimited string, got {raw_alg!r}")
            allergens = normalize_allergens(alg_list)
        except (ValueError, TypeError, DatasetError) as exc:
            errors.append(f"Dish {did}: {exc}")
            continue

        if jain_friendly and veg_type != "veg":
            errors.append(f"Dish {did}: jain_friendly=True but veg_type={veg_type!r}.")
        if not (0 <= spice_level <= 5):
            errors.append(f"Dish {did}: spice_level out of range [0, 5]: {spice_level}")
        if price < 0:
            errors.append(f"Dish {did}: negative price {price}.")
        if prep_minutes <= 0:
            errors.append(f"Dish {did}: prep_minutes must be > 0, got {prep_minutes}.")
        if not (0 <= rating <= 5):
            errors.append(f"Dish {did}: rating out of range [0, 5]: {rating}")

        if spice_level == 0:
            pass  # valid in actual dataset despite README stating 1-5

        norm_dishes.append(
            {
                "id": did,
                "restaurant_id": rest_id,
                "name": str(row["name"]).strip(),
                "veg_type": veg_type,
                "jain_friendly": jain_friendly,
                "spice_level": spice_level,
                "allergens": allergens,
                "price": price,
                "prep_minutes": prep_minutes,
                "rating": rating,
            }
        )

    if any(d["spice_level"] == 0 for d in norm_dishes):
        warnings.append(
            "Dataset contains spice_level=0 rows (accepted; README states 1-5)."
        )

    if expected_restaurant_count is not None and len(norm_restaurants) != expected_restaurant_count:
        errors.append(
            f"Expected {expected_restaurant_count} restaurants, found {len(norm_restaurants)}."
        )
    if expected_dish_count is not None and len(norm_dishes) != expected_dish_count:
        errors.append(f"Expected {expected_dish_count} dishes, found {len(norm_dishes)}.")

    if strict_official:
        if len(norm_restaurants) != EXPECTED_OFFICIAL_RESTAURANTS:
            errors.append(
                f"Official invariant failed: expected {EXPECTED_OFFICIAL_RESTAURANTS} "
                f"restaurants, found {len(norm_restaurants)}."
            )
        if len(norm_dishes) != EXPECTED_OFFICIAL_DISHES:
            errors.append(
                f"Official invariant failed: expected {EXPECTED_OFFICIAL_DISHES} dishes, "
                f"found {len(norm_dishes)}."
            )
        actual_cities = {r["city"] for r in norm_restaurants}
        if actual_cities != EXPECTED_OFFICIAL_CITIES:
            errors.append(
                f"Official cities mismatch: {sorted(actual_cities)} != "
                f"{sorted(EXPECTED_OFFICIAL_CITIES)}."
            )
        actual_closed = {r["id"] for r in norm_restaurants if not r["is_open"]}
        if actual_closed != EXPECTED_CLOSED_IDS:
            errors.append(
                f"Official closed restaurant IDs mismatch: {sorted(actual_closed)} != "
                f"{sorted(EXPECTED_CLOSED_IDS)}."
            )

    return LoadedDataset(
        source_path=str(source_path),
        restaurants=norm_restaurants,
        dishes=norm_dishes,
        intents=intents,
        files_found=files_found,
        format_used=fmt,
        validation_errors=errors,
        warnings=warnings,
    )


def summarize_dataset(loaded: LoadedDataset) -> dict[str, Any]:
    cities: dict[str, int] = {}
    cuisines: dict[str, int] = {}
    closed_ids: list[str] = []
    for r in loaded.restaurants:
        cities[r["city"]] = cities.get(r["city"], 0) + 1
        cuisines[r["cuisine"]] = cuisines.get(r["cuisine"], 0) + 1
        if not r["is_open"]:
            closed_ids.append(r["id"])

    veg_counts: dict[str, int] = {}
    allergens: set[str] = set()
    spice_levels: set[int] = set()
    jain_count = 0
    prices: list[Decimal] = []
    for d in loaded.dishes:
        veg_counts[d["veg_type"]] = veg_counts.get(d["veg_type"], 0) + 1
        if d["jain_friendly"]:
            jain_count += 1
        allergens.update(d["allergens"])
        spice_levels.add(d["spice_level"])
        prices.append(d["price"])

    return {
        "source_path": loaded.source_path,
        "format_used": loaded.format_used,
        "files_found": loaded.files_found,
        "restaurants_count": len(loaded.restaurants),
        "dishes_count": len(loaded.dishes),
        "intents_count": len(loaded.intents),
        "cities": dict(sorted(cities.items())),
        "cuisines": dict(sorted(cuisines.items())),
        "closed_restaurant_ids": sorted(closed_ids),
        "veg_type_counts": dict(sorted(veg_counts.items())),
        "jain_friendly_count": jain_count,
        "allergens": sorted(allergens),
        "spice_levels": sorted(spice_levels),
        "price_min": str(min(prices)) if prices else None,
        "price_max": str(max(prices)) if prices else None,
        "warnings": loaded.warnings,
        "validation_errors": loaded.validation_errors,
    }


def import_catalog(db: Session, loaded: LoadedDataset) -> dict[str, int]:
    """Transactionally upsert restaurants and dishes without touching user/cart/order rows."""
    if loaded.validation_errors:
        raise DatasetError(
            "Dataset validation failed:\n- " + "\n- ".join(loaded.validation_errors)
        )

    rest_inserted = 0
    rest_updated = 0
    dish_inserted = 0
    dish_updated = 0

    try:
        rest_ids = [r["id"] for r in loaded.restaurants]
        existing_rests = {
            row.id: row
            for row in db.execute(
                select(Restaurant).where(Restaurant.id.in_(rest_ids))
            ).scalars()
        }
        new_rests: list[Restaurant] = []
        for r in loaded.restaurants:
            existing = existing_rests.get(r["id"])
            if existing is None:
                new_rests.append(Restaurant(**r))
                rest_inserted += 1
            else:
                for key, val in r.items():
                    if key != "id":
                        setattr(existing, key, val)
                rest_updated += 1
        if new_rests:
            db.add_all(new_rests)
        db.flush()

        dish_ids = [d["id"] for d in loaded.dishes]
        existing_dishes = {
            row.id: row
            for row in db.execute(select(Dish).where(Dish.id.in_(dish_ids))).scalars()
        }
        new_dishes: list[Dish] = []
        for d in loaded.dishes:
            existing_dish = existing_dishes.get(d["id"])
            if existing_dish is None:
                new_dishes.append(Dish(**d, is_available=True))
                dish_inserted += 1
            else:
                for key, val in d.items():
                    if key != "id":
                        setattr(existing_dish, key, val)
                dish_updated += 1
        if new_dishes:
            db.add_all(new_dishes)

        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "restaurants_inserted": rest_inserted,
        "restaurants_updated": rest_updated,
        "dishes_inserted": dish_inserted,
        "dishes_updated": dish_updated,
        "total_restaurants_in_payload": len(loaded.restaurants),
        "total_dishes_in_payload": len(loaded.dishes),
    }
