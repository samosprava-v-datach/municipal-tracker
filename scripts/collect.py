from __future__ import annotations

import argparse
import logging
from pathlib import Path

from municipal_tracker.collection import collect_jurisdictions
from municipal_tracker.scrapers import SCRAPER_CLASSES

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect raw council session and voting data for a Slovak municipality or VÚC."
    )
    parser.add_argument(
        "--jurisdiction",
        default="trnava",
        help=f"Jurisdiction slug or 'all'. Implemented: {', '.join(sorted(SCRAPER_CLASSES))}",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=ROOT / "data" / "raw",
        help="Root directory for raw cached JSON files.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of uncached sessions to fetch (useful for quick tests).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-fetch already cached sessions.",
    )
    parser.add_argument(
        "--include-future",
        action="store_true",
        help="Also fetch sessions dated in the future.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    slugs = sorted(SCRAPER_CLASSES) if args.jurisdiction == "all" else [args.jurisdiction]
    failed = collect_jurisdictions(
        slugs,
        args.raw_dir,
        force=args.force,
        limit=args.limit,
        skip_future=not args.include_future,
    )
    if failed:
        raise SystemExit(f"Failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
