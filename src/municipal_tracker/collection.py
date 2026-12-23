from __future__ import annotations

import logging
from collections.abc import Iterable
from pathlib import Path

from .scrapers import create_scraper

logger = logging.getLogger(__name__)


def collect_jurisdictions(
    slugs: Iterable[str],
    raw_dir: Path,
    *,
    force: bool = False,
    limit: int | None = None,
    skip_future: bool = True,
) -> list[str]:
    """Collect jurisdictions one by one and return the slugs that failed.

    A portal that is down or blocks us must not stop the others. Sessions collected earlier stay
    in `raw_dir`, so a failed jurisdiction keeps its previous data.
    """
    failed: list[str] = []
    for slug in slugs:
        scraper = create_scraper(slug, raw_dir)
        try:
            counts = scraper.collect(force=force, limit=limit, skip_future=skip_future)
        except Exception:
            logger.exception("[%s] Collection failed, keeping previous data", slug)
            failed.append(slug)
            continue
        print(f"[{slug}] {counts}")
    return failed
