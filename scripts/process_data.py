from __future__ import annotations

import argparse
from pathlib import Path

from municipal_tracker.processing import process_jurisdiction
from municipal_tracker.scrapers import SCRAPER_CLASSES

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Process raw jurisdiction JSON into normalized Polars JSONL tables."
    )
    parser.add_argument(
        "--jurisdiction",
        default="all",
        help="Jurisdiction slug or 'all'.",
    )
    parser.add_argument("--raw-dir", type=Path, default=ROOT / "data" / "raw")
    parser.add_argument("--processed-dir", type=Path, default=ROOT / "data" / "processed")
    args = parser.parse_args()

    slugs = sorted(SCRAPER_CLASSES) if args.jurisdiction == "all" else [args.jurisdiction]
    for slug in slugs:
        meta = process_jurisdiction(slug, args.raw_dir, args.processed_dir)
        print(
            f"[{slug}] sessions={meta['sessions_with_votes']}/{meta['sessions_total']} "
            f"votes={meta['votes_total']} records={meta['councilor_votes_total']} "
            f"terms={meta['terms']} warnings={meta['warnings_count']}"
        )


if __name__ == "__main__":
    main()
