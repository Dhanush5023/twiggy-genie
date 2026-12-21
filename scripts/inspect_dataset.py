"""CLI script to inspect and validate the Twiggy Genie dataset (directory or ZIP)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import get_settings  # noqa: E402
from app.services.dataset import (  # noqa: E402
    DatasetError,
    load_and_validate_dataset,
    summarize_dataset,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and validate Twiggy Genie dataset.")
    parser.add_argument(
        "--path",
        default=get_settings().dataset_path,
        help="Path to extracted dataset directory or twiggy_genie_v1.zip",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Read CSV files instead of JSON files.",
    )
    parser.add_argument(
        "--strict-official",
        action="store_true",
        help="Verify all official twiggy_genie_v1 invariants (120/3000/6 cities/9 closed).",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        help="Optional path to write machine-readable inspection summary JSON.",
    )
    args = parser.parse_args(argv)

    try:
        loaded = load_and_validate_dataset(
            args.path,
            prefer_csv=args.csv,
            strict_official=args.strict_official,
        )
    except DatasetError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    summary = summarize_dataset(loaded)
    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(json.dumps(summary, indent=2))
    if loaded.validation_errors:
        print(
            f"\nVALIDATION FAILED ({len(loaded.validation_errors)} errors).",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
