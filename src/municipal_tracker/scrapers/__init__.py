from __future__ import annotations

from pathlib import Path

from ..registry import get_jurisdiction
from .base import BaseScraper
from .bratislava import BratislavaScraper
from .bsk import BskScraper
from .kosice import KosiceScraper
from .trencin import TrencinScraper
from .trnava import TrnavaScraper
from .ttsk import TtskScraper

SCRAPER_CLASSES: dict[str, type[BaseScraper]] = {
    "bratislava": BratislavaScraper,
    "bsk": BskScraper,
    "kosice": KosiceScraper,
    "trencin": TrencinScraper,
    "trnava": TrnavaScraper,
    "ttsk": TtskScraper,
}


def create_scraper(slug: str, raw_root: Path) -> BaseScraper:
    """Instantiate the scraper registered for a jurisdiction slug."""
    if slug not in SCRAPER_CLASSES:
        available = ", ".join(sorted(SCRAPER_CLASSES))
        raise KeyError(
            f"No scraper implemented yet for '{slug}'. Implemented scrapers: {available}"
        )
    jurisdiction = get_jurisdiction(slug)
    return SCRAPER_CLASSES[slug](jurisdiction, raw_root)
