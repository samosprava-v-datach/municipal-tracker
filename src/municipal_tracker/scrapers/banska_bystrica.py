from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..models import RawSession
from .base import BaseScraper, SessionStub
from .pdf_voting import backfill_absent_councilors, parse_slovak_voting_pdf
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

EGOV_BASE = "https://egov.banskabystrica.sk"
LISTING_URL = f"{EGOV_BASE}/Default.aspx?NavigationState=261:0:&F144112005=1"

_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")


def parse_bb_egov_table(
    html_text: str,
    *,
    min_date: str = "2022-11-01",
) -> list[tuple[SessionStub, dict[str, str | None]]]:
    """Parse CG eGOV MsZ sessions table for Banská Bystrica."""
    soup = BeautifulSoup(html_text, "lxml")
    results: list[tuple[SessionStub, dict[str, str | None]]] = []
    seen_ids: set[str] = set()

    for tr in soup.select("table tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 8:
            continue
        organ = " ".join(tds[0].get_text(" ", strip=True).split())
        if organ != "Mestské zastupiteľstvo":
            continue

        year = tds[1].get_text(strip=True)
        snum = tds[2].get_text(strip=True)
        date_raw = tds[3].get_text(strip=True)
        m_date = _DATE_DOT_RE.search(date_raw)
        if not m_date:
            continue
        d, mo, y = (int(g) for g in m_date.groups())
        sdate = f"{y:04d}-{mo:02d}-{d:02d}"
        if sdate < min_date:
            continue

        session_id = f"{y}-{snum}-{sdate}"
        if session_id in seen_ids:
            continue
        seen_ids.add(session_id)

        minutes_url: str | None = None
        resolutions_url: str | None = None
        voting_pdf_url: str | None = None

        for idx, td in enumerate(tds[4:], start=4):
            for a in td.select("a[href*='FileOutputHttpHandler']"):
                img = a.find("img")
                ttl = (a.get("title") or (img.get("title") if img else "") or "").casefold()
                href = urljoin(EGOV_BASE + "/", str(a["href"]).lstrip("/"))
                if idx == 5 and not minutes_url:
                    minutes_url = href
                elif idx == 6 and not resolutions_url:
                    resolutions_url = href
                elif not voting_pdf_url and "hlasovanie" in ttl and ".pdf" in ttl:
                    voting_pdf_url = href

        if not voting_pdf_url:
            continue

        title = f"{snum}. zasadnutie Mestského zastupiteľstva v Banskej Bystrici ({year})"
        stub = SessionStub(
            session_id=session_id,
            title=title,
            session_date=sdate,
            source_url=LISTING_URL,
        )
        results.append(
            (
                stub,
                {
                    "session_number": snum,
                    "voting_pdf_url": voting_pdf_url,
                    "minutes_url": minutes_url,
                    "resolutions_url": resolutions_url,
                },
            )
        )

    return sorted(results, key=lambda x: (x[0].session_date or "", x[0].session_id), reverse=True)


class BanskaBystricaScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Banskej Bystrici (CG eGOV + voting PDFs)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._meta: dict[str, dict[str, str | None]] = {}

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        resp = client.get(LISTING_URL)
        resp.raise_for_status()
        parsed = parse_bb_egov_table(resp.text, min_date="2022-11-01")
        stubs: list[SessionStub] = []
        for stub, meta in parsed:
            self._meta[stub.session_id] = meta
            stubs.append(stub)
        return stubs

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._meta.get(stub.session_id, {})
        voting_pdf_url = meta.get("voting_pdf_url")
        votes = []
        warnings: list[str] = []

        if voting_pdf_url:
            pdf_resp = client.get(voting_pdf_url)
            pdf_resp.raise_for_status()
            votes, warnings = parse_slovak_voting_pdf(
                pdf_resp.content,
                session_id=stub.session_id,
                voting_pdf_url=voting_pdf_url,
                jurisdiction_slug=self.jurisdiction.slug,
            )
            votes = backfill_absent_councilors(votes)

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=meta.get("session_number"),
            session_date=stub.session_date,
            title=stub.title,
            source_url=voting_pdf_url or stub.source_url,
            minutes_url=meta.get("minutes_url"),
            resolutions_url=meta.get("resolutions_url"),
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
        )
