from __future__ import annotations

import argparse
import logging
import subprocess
import tarfile
import tempfile
from pathlib import Path

from municipal_tracker.collection import collect_jurisdictions
from municipal_tracker.scrapers import SCRAPER_CLASSES

ROOT = Path(__file__).resolve().parents[1]
RELEASE_TAG = "data"
ARCHIVE_NAME = "raw-data.tar.gz"


def pack(raw_dir: Path, archive: Path) -> None:
    """Pack every jurisdiction directory, so the archive unpacks into data/raw."""
    slugs = sorted(p.parent.name for p in raw_dir.glob("*/sessions") if any(p.glob("*.json")))
    if not slugs:
        raise SystemExit(f"No collected sessions in {raw_dir}")
    with tarfile.open(archive, "w:gz") as tar:
        for slug in slugs:
            tar.add(raw_dir / slug, arcname=slug)
    print(f"Packed {len(slugs)} jurisdictions: {', '.join(slugs)}")


def gh(*args: str) -> None:
    subprocess.run(["gh", *args], cwd=ROOT, check=True)


def upload(archive: Path) -> None:
    exists = subprocess.run(
        ["gh", "release", "view", RELEASE_TAG], cwd=ROOT, capture_output=True, check=False
    )
    if exists.returncode != 0:
        notes = "Raw council data collected locally. Replaced by scripts/publish.py."
        gh("release", "create", RELEASE_TAG, "--title", "Raw data", "--notes", notes)
    gh("release", "upload", RELEASE_TAG, str(archive), "--clobber")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect data on this machine, upload it and deploy the site."
    )
    parser.add_argument("--raw-dir", type=Path, default=ROOT / "data" / "raw")
    parser.add_argument("--skip-collect", action="store_true", help="Upload the data as it is.")
    parser.add_argument("--no-deploy", action="store_true", help="Upload without deploying.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    failed: list[str] = []
    if not args.skip_collect:
        failed = collect_jurisdictions(sorted(SCRAPER_CLASSES), args.raw_dir)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / ARCHIVE_NAME
        pack(args.raw_dir, archive)
        upload(archive)
    if not args.no_deploy:
        gh("workflow", "run", "deploy.yml", "--ref", "main")
    if failed:
        print(f"Published previous data for: {', '.join(failed)}")


if __name__ == "__main__":
    main()
