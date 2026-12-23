from __future__ import annotations

import argparse
from pathlib import Path

from municipal_tracker.site_data import build_site_data

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build static JSON bundles for the municipal-tracker web dashboard."
    )
    parser.add_argument("--processed-dir", type=Path, default=ROOT / "data" / "processed")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "site" / "assets" / "data")
    args = parser.parse_args()

    index = build_site_data(args.processed_dir, args.out_dir)
    active = [j["slug"] for j in index["jurisdictions"] if j.get("has_data")]
    print(f"Built site data in {args.out_dir} (active jurisdictions: {active})")


if __name__ == "__main__":
    main()
