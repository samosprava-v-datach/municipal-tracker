from __future__ import annotations

from pathlib import Path

from ..registry import get_jurisdiction
from .banska_bystrica import BanskaBystricaScraper
from .base import BaseScraper
from .bbsk import BbskScraper
from .bratislava import BratislavaScraper
from .bsk import BskScraper
from .kosice import KosiceScraper
from .ksk import KskScraper
from .nitra import NitraScraper
from .nsk import NskScraper
from .presov import PresovScraper
from .psk import PskScraper
from .trencin import TrencinScraper
from .trnava import TrnavaScraper
from .tsk import TskScraper
from .ttsk import TtskScraper
from .zilina import ZilinaScraper
from .zsk import ZskScraper

SCRAPER_CLASSES: dict[str, type[BaseScraper]] = {
    "banska-bystrica": BanskaBystricaScraper,
    "bbsk": BbskScraper,
    "bratislava": BratislavaScraper,
    "bsk": BskScraper,
    "kosice": KosiceScraper,
    "ksk": KskScraper,
    "nitra": NitraScraper,
    "nsk": NskScraper,
    "presov": PresovScraper,
    "psk": PskScraper,
    "trencin": TrencinScraper,
    "trnava": TrnavaScraper,
    "tsk": TskScraper,
    "ttsk": TtskScraper,
    "zilina": ZilinaScraper,
    "zsk": ZskScraper,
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
