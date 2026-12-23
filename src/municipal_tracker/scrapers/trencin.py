from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, RawSession, RawVote
from .base import BaseScraper, SessionStub
from .pdf_voting import find_voting_pdf_urls, parse_slovak_voting_pdfs
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

BASE_URL = "https://trencin.sk"
LISTING_URL = f"{BASE_URL}/samosprava/mestske-zastupitelstvo/zasadnutia-zastupitelstva/"
COUNCILORS_URL = f"{BASE_URL}/samosprava/mestske-zastupitelstvo/poslankyne-a-poslanci-trencina/"

_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def parse_trencin_listing(html_text: str, *, min_date: str = "2022-11-01") -> list[SessionStub]:
    """Parse Trenčín MsZ session listing links into SessionStubs (default: 2022-present)."""
    soup = BeautifulSoup(html_text, "lxml")
    stubs: list[SessionStub] = []
    seen: set[str] = set()

    for a in soup.select("a[href*='detail-zasadnutia']"):
        href = urljoin(BASE_URL, str(a.get("href", "")))
        qs = parse_qs(urlparse(href).query)
        raw_id = (qs.get("id") or [""])[0].strip()
        if not raw_id or raw_id in seen:
            continue
        title = " ".join(a.get_text(" ", strip=True).split())
        m_date = _ISO_DATE_RE.search(raw_id) or _ISO_DATE_RE.search(title)
        sdate = m_date.group(1) if m_date else None
        if sdate and sdate < min_date:
            continue
        seen.add(raw_id)
        stubs.append(
            SessionStub(
                session_id=raw_id,
                title=title or f"Zasadnutie MsZ Trenčín ({sdate or raw_id})",
                session_date=sdate,
                source_url=href,
            )
        )

    return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)


def parse_trencin_session_links(
    html_text: str,
) -> tuple[list[str], str | None, str | None]:
    """Extract (voting_pdfs, minutes_pdf_url, resolutions_pdf_url) from a session detail page."""
    soup = BeautifulSoup(html_text, "lxml")
    voting_pdfs = find_voting_pdf_urls(soup, BASE_URL)
    minutes_pdf: str | None = None
    resolutions_pdf: str | None = None

    for a in soup.select("a[href$='.pdf']"):
        href = urljoin(BASE_URL, str(a["href"]))
        label = " ".join(a.get_text(" ", strip=True).split()).casefold()
        low_href = href.casefold()
        if href in voting_pdfs:
            continue
        if not minutes_pdf and (
            "zápisnic" in label or "zapisnic" in label or "zapisnic" in low_href
        ):
            minutes_pdf = href
        elif not resolutions_pdf and ("uzneseni" in label or "uzneseni" in low_href):
            resolutions_pdf = href

    return voting_pdfs, minutes_pdf, resolutions_pdf


def parse_trencin_councilors(html_text: str) -> list[CouncilorMeta]:
    """Extract current Trenčín councilors from poslankyne-a-poslanci-trencina/."""
    soup = BeautifulSoup(html_text, "lxml")
    out: list[CouncilorMeta] = []
    seen: set[str] = set()
    for a in soup.select("a[href^='mailto:']"):
        email = str(a.get("href", "")).replace("mailto:", "").strip()
        if not email.endswith("@trencin.sk"):
            continue
        card = a.find_parent(["div", "article", "li", "tr"])
        if not card:
            continue
        h = card.find(["h2", "h3", "h4", "strong"])
        name = " ".join(h.get_text(" ", strip=True).split()) if h else ""
        if not name or len(name) < 4:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        cid = re.sub(r"[^a-z0-9]+", "-", key).strip("-")
        out.append(
            CouncilorMeta(
                councilor_id=cid,
                full_name=name,
                group=None,
                email=email,
                term_id="2026-2030",
                source_url=COUNCILORS_URL,
            )
        )
    return out


class TrencinScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Trenčíne (trencin.sk HTML + voting PDFs)."""

    parser_version = 3

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        resp = client.get(LISTING_URL)
        resp.raise_for_status()
        return parse_trencin_listing(resp.text, min_date="2022-11-01")

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        resp = client.get(COUNCILORS_URL)
        resp.raise_for_status()
        return parse_trencin_councilors(resp.text)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        voting_pdfs, minutes_pdf, resolutions_pdf = parse_trencin_session_links(resp.text)

        votes: list[RawVote] = []
        warnings: list[str] = []
        if voting_pdfs:
            documents: list[tuple[str, bytes]] = []
            for url in voting_pdfs:
                pdf_resp = client.get(url)
                pdf_resp.raise_for_status()
                documents.append((url, pdf_resp.content))
            votes, warnings = parse_slovak_voting_pdfs(
                documents,
                session_id=stub.session_id,
                jurisdiction_slug=self.jurisdiction.slug,
            )

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_pdf,
            resolutions_url=resolutions_pdf,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=True,
        )
