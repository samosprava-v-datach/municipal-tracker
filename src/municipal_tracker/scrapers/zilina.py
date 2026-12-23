from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from html import unescape
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..models import RawSession
from .base import BaseScraper, SessionStub
from .pdf_voting import find_voting_pdf_urls, parse_slovak_voting_pdfs
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

WP_API_BASE = "https://zilina.sk/wp-json/wp/v2"
MSZ_CATEGORY_ID = 406

_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")


def parse_zilina_session_links(html_text: str) -> tuple[list[str], str | None, str | None]:
    """Extract (voting_pdfs, minutes_pdf, resolutions_pdf) from a Žilina MsZ session page."""
    soup = BeautifulSoup(html_text, "lxml")
    voting_pdfs = find_voting_pdf_urls(soup, "https://zilina.sk/")
    minutes_pdf: str | None = None
    resolutions_pdf: str | None = None

    for a in soup.select("a[href$='.pdf']"):
        href = urljoin("https://zilina.sk/", str(a["href"]))
        txt = " ".join(a.get_text(" ", strip=True).split()).casefold()
        low_href = href.casefold()
        if href in voting_pdfs:
            continue
        if not minutes_pdf and ("zapisnic" in low_href or "zápisnic" in txt or "zapisnic" in txt):
            minutes_pdf = href
        elif not resolutions_pdf and ("uzneseni" in low_href or "uzneseni" in txt):
            resolutions_pdf = href

    return voting_pdfs, minutes_pdf, resolutions_pdf


class ZilinaScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Žiline (WP REST API + voting PDFs)."""

    parser_version = 3

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        page = 1

        while page <= 5:
            resp = client.get(
                f"{WP_API_BASE}/council_meeting",
                params={
                    "council_meeting__category": str(MSZ_CATEGORY_ID),
                    "per_page": "50",
                    "page": str(page),
                },
            )
            if resp.status_code == 400:
                break
            resp.raise_for_status()
            rows = resp.json()
            if not rows:
                break

            reached_old = False
            for row in rows:
                sid = str(row.get("id") or "")
                if not sid or sid in seen:
                    continue
                title = " ".join(unescape(str(row.get("title", {}).get("rendered") or "")).split())
                m_date = _DATE_DOT_RE.search(title)
                if m_date:
                    d, mo, y = (int(g) for g in m_date.groups())
                    sdate = f"{y:04d}-{mo:02d}-{d:02d}"
                else:
                    sdate = str(row.get("date") or "")[:10] or None

                if sdate and sdate < "2022-11-01":
                    reached_old = True
                    continue

                seen.add(sid)
                stubs.append(
                    SessionStub(
                        session_id=sid,
                        title=title,
                        session_date=sdate,
                        source_url=str(row.get("link") or ""),
                    )
                )

            if reached_old or len(rows) < 50:
                break
            page += 1

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        voting_pdfs, minutes_pdf, resolutions_pdf = parse_zilina_session_links(resp.text)

        votes = []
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
            absences_inferred=True,
        )
