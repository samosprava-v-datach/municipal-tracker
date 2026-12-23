from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from ..models import RawSession
from .base import BaseScraper, SessionStub
from .pdf_voting import backfill_absent_councilors, parse_slovak_voting_pdf
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

NITRA_TERM_PAGES: list[str] = [
    "https://nitra.sk/mestske-zastupitelstvo-2026-2030/",
    "https://nitra.sk/mestske-zastupitelstvo-2022-2026-2/",
]

_DATE_DASH_RE = re.compile(r"(\d{2})-(\d{2})-(\d{4})")
_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")


def parse_nitra_term_page(html_text: str) -> list[SessionStub]:
    """Extract MsZ session page links from a Nitra term index page."""
    soup = BeautifulSoup(html_text, "lxml")
    stubs: list[SessionStub] = []
    seen: set[str] = set()

    for a in soup.select("a[href]"):
        href = str(a.get("href", ""))
        if "zasadnutie-mestskeho-zastupitelstva" not in href.casefold():
            continue
        full_url = urljoin("https://nitra.sk/", href)
        path = urlparse(full_url).path.strip("/")
        if not path or path in seen:
            continue
        seen.add(path)

        title = " ".join(a.get_text(" ", strip=True).split()) or path
        sdate: str | None = None
        m_dash = _DATE_DASH_RE.search(path)
        if m_dash:
            d, mo, y = (int(g) for g in m_dash.groups())
            sdate = f"{y:04d}-{mo:02d}-{d:02d}"
        else:
            m_dot = _DATE_DOT_RE.search(title)
            if m_dot:
                d, mo, y = (int(g) for g in m_dot.groups())
                sdate = f"{y:04d}-{mo:02d}-{d:02d}"

        sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", path).strip("-")
        stubs.append(
            SessionStub(
                session_id=sid,
                title=title,
                session_date=sdate,
                source_url=full_url,
            )
        )

    return stubs


def parse_nitra_session_links(html_text: str) -> tuple[str | None, str | None, str | None]:
    """Extract (voting_pdf, minutes_pdf, resolutions_pdf) from a Nitra MsZ session page."""
    soup = BeautifulSoup(html_text, "lxml")
    content = soup.select_one("main, article, .entry-content") or soup
    voting_pdf: str | None = None
    minutes_pdf: str | None = None
    resolutions_pdf: str | None = None

    for a in content.select("a[href$='.pdf']"):
        href = urljoin("https://nitra.sk/", str(a["href"]))
        txt = " ".join(a.get_text(" ", strip=True).split()).casefold()
        low_href = href.casefold()
        if not voting_pdf and ("hlasovani" in low_href or "hlasovani" in txt):
            voting_pdf = href
        elif not minutes_pdf and (
            ("zapisnic" in low_href or "zápisnic" in txt or "zapisnic" in txt)
            and "pracovneho-stretnutia" not in low_href
        ):
            minutes_pdf = href
        elif not resolutions_pdf and ("uzneseni" in low_href or "uzneseni" in txt):
            resolutions_pdf = href

    return voting_pdf, minutes_pdf, resolutions_pdf


class NitraScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Nitre (nitra.sk + voting PDFs)."""

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs_by_id: dict[str, SessionStub] = {}
        for url in NITRA_TERM_PAGES:
            resp = client.get(url)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            for stub in parse_nitra_term_page(resp.text):
                if stub.session_date and stub.session_date < "2022-11-01":
                    continue
                stubs_by_id.setdefault(stub.session_id, stub)

        return sorted(
            stubs_by_id.values(),
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        voting_pdf, minutes_pdf, resolutions_pdf = parse_nitra_session_links(resp.text)

        votes = []
        warnings: list[str] = []
        if voting_pdf:
            pdf_resp = client.get(voting_pdf)
            pdf_resp.raise_for_status()
            votes, warnings = parse_slovak_voting_pdf(
                pdf_resp.content,
                session_id=stub.session_id,
                voting_pdf_url=voting_pdf,
                jurisdiction_slug=self.jurisdiction.slug,
            )
            votes = backfill_absent_councilors(votes)

        m_num = _SESSION_NUM_RE.match(stub.title)
        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=m_num.group(1) if m_num else None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_pdf,
            resolutions_url=resolutions_pdf,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
        )
