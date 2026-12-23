from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..models import RawSession, RawVote
from .base import BaseScraper, SessionStub
from .pdf_voting import parse_slovak_voting_pdf

logger = logging.getLogger(__name__)

TSK_HOST = "https://www.tsk.sk"
TSK_LIST_URL = (
    f"{TSK_HOST}/uradna-tabula/zasadnutia-zastupitelstva-tsk/"
    "zasadnutia-zastupitelstva-tsk.html?page_id=172"
)

_DATE_DMY_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_DATE_DASH_RE = re.compile(r"(\d{2})-(\d{2})-(\d{4})")
_PAGE_ID_RE = re.compile(r"page_id=(\d+)")


def parse_tsk_date(text: str) -> str | None:
    m = _DATE_DMY_RE.search(text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m2 = _DATE_DASH_RE.search(text)
    if m2:
        d, mo, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def infer_tsk_term(session_date: str | None) -> str:
    if not session_date:
        return "2022-2026"
    if session_date >= "2026-11-01":
        return "2026-2030"
    if session_date >= "2022-11-01":
        return "2022-2026"
    return "2017-2022"


class TskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Trenčianskeho samosprávneho kraja (tsk.sk)."""

    parser_version = 2

    def __init__(self, *args, max_pages: int = 8, **kwargs) -> None:
        super().__init__(*args, timeout=45.0, **kwargs)
        self.max_pages = max_pages

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()

        for page in range(1, self.max_pages + 1):
            url = TSK_LIST_URL if page == 1 else f"{TSK_LIST_URL}&page={page}"
            resp = client.get(url)
            if resp.status_code != 200:
                break
            soup = BeautifulSoup(resp.text, "html.parser")
            main = soup.find("main") or soup.find(id="content") or soup

            page_found = 0
            stop_older = False
            for a in main.find_all("a", href=True):
                href = str(a["href"]).strip()
                low_href = href.casefold()
                if "/zasadnutia-zastupitelstva-tsk/zasadnutia-zastupitelstva-tsk/" not in low_href:
                    continue
                if "pozvanka" in low_href or "page=" in low_href:
                    continue
                title = " ".join(a.get_text(" ", strip=True).split())
                if not title or "pozvánka" in title.casefold():
                    continue
                m_pid = _PAGE_ID_RE.search(href)
                sid = m_pid.group(1) if m_pid else re.sub(r"[^a-zA-Z0-9_-]+", "-", href)[-40:]
                if sid in seen:
                    continue
                seen.add(sid)
                full_url = urljoin(TSK_HOST, href)
                parent_txt = a.parent.get_text(" ", strip=True) if a.parent else title
                sdate = parse_tsk_date(title) or parse_tsk_date(parent_txt)
                if sdate and sdate < "2022-11-01":
                    stop_older = True
                    continue
                stubs.append(
                    SessionStub(
                        session_id=sid,
                        title=title,
                        session_date=sdate,
                        source_url=full_url,
                    )
                )
                page_found += 1

            if page_found == 0 or stop_older:
                break

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        voting_pdf_url: str | None = None
        minutes_url: str | None = None
        resolutions_url: str | None = None

        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            low = href.casefold()
            if not low.endswith(".pdf"):
                continue
            full_u = urljoin(TSK_HOST, href)
            if not voting_pdf_url and ("hlasovanie" in low or "zoznam_hlasovani" in low):
                voting_pdf_url = full_u
            elif not minutes_url and "zapisnica" in low:
                minutes_url = full_u
            elif not resolutions_url and "uznesenia" in low:
                resolutions_url = full_u

        sdate = stub.session_date
        if not sdate and voting_pdf_url:
            sdate = parse_tsk_date(voting_pdf_url)
        if not sdate:
            sdate = parse_tsk_date(soup.get_text(" ", strip=True))

        votes: list[RawVote] = []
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
        else:
            warnings.append("No voting PDF found on session page")

        m_num = re.match(r"^\s*([IVXLCDM]+|\d+)\.", stub.title)
        snum = m_num.group(1) if m_num else None

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_tsk_term(sdate),
            session_number=snum,
            session_date=sdate,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_url,
            resolutions_url=resolutions_url,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=True,
        )
