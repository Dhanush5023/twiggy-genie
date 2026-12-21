"""CLI script to transactionally import the Twiggy Genie catalog into the database."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import get_settings  # noqa: E402
from app.db import configure_database, get_session_factory, init_db  # noqa: E402
from app.services.dataset import (  # noqa: E402
    DatasetError,
    import_catalog,
    load_and_validate_dataset,
    summarize_dataset,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import Twiggy Genie catalog into DB.")
    parser.add_argument(
        "--path",
        default=get_settings().dataset_path,
        help="Path to extracted dataset directory or twiggy_genie_v1.zip",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Optional override for DATABASE_URL.",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Import from CSV mirror instead of JSON.",
    )
    parser.add_argument(
        "--strict-official",
        action="store_true",
        help="Enforce official twiggy_genie_v1 counts and invariants.",
    )
    parser.add_argument(
        "--expect-restaurants",
        type=int,
        default=None,
        help="Expected restaurant row count.",
    )
    parser.add_argument(
        "--expect-dishes",
        type=int,
        default=None,
        help="Expected dish row count.",
    )
    parser.add_argument(
        "--create-schema",
        action="store_true",
        help="Ensure tables exist via SQLAlchemy metadata before importing.",
    )
    args = parser.parse_args(argv)

    try:
        loaded = load_and_validate_dataset(
            args.path,
            prefer_csv=args.csv,
            expected_restaurant_count=args.expect_restaurants,
            expected_dish_count=args.expect_dishes,
            strict_official=args.strict_official,
        )
        if loaded.validation_errors:
            raise DatasetError(
                "Validation failed:\n- " + "\n- ".join(loaded.validation_errors)
            )
    except DatasetError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.database_url:
        configure_database(args.database_url)
    if args.create_schema:
        init_db()

    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            counts = import_catalog(db, loaded)
        except Exception as exc:
            print(f"IMPORT FAILED: {exc}", file=sys.stderr)
            return 1

    summary = summarize_dataset(loaded)
    print(
        json.dumps(
            {
                "status": "ok",
                "import_counts": counts,
                "closed_restaurant_ids": summary["closed_restaurant_ids"],
                "warnings": summary["warnings"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
