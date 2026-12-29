from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from itertools import count
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession, RawVote
from ..processing import name_token_key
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
_DATE_TEXT_RE = re.compile(r"(\d{1,2})\.\s*([^\W\d]{4,})\s*(\d{4})")
_MONTHS = "janu febr marc aprí mája júna júla augu sept októ nove dece".split()
_PAGE_ID_RE = re.compile(r"page_id=(\d+)")
# The oldest published term started with the session of 13 November 2017.
_FIRST_TERM_START = "2017-11-01"
# A row of the attendance list: "8.", "MUDr. Viliam CÍBIK, PhD.", "OSPRAVEDLNENÝ"
_ATTENDANCE_RE = re.compile(r"^\s*\d+\.\s+(\S[^\n]*?)\s+(?:NE)?(?:PRÍTOMN|OSPRAVEDLNEN)[ÝÁ]", re.M)
# Before 2024 there are no attendance lists. Only the spoken word in the minutes tells who was
# excused, by surname. Processing derives absences between the first and the last session in which
# a councilor is recorded, so these are the excused at the edges of a term, copied by hand.
_EXCUSED_IN_MINUTES: dict[str, tuple[str, ...]] = {
    "2017-11-20": ("Bc. Tomáš Vaňo", "Ing. Juraj Hort"),
    "2022-08-30": ("MUDr. Viliam Cíbik, PhD.",),
    "2022-09-26": (
        "doc. MUDr. Ján Bielik, CSc.",
        "MUDr. Igor Steiner, MPH",
        "MUDr. Mohamed Hemza",
        "JUDr. Vladimír Fraňo, LL.M.",
        "Ing. Miroslav Žiak",
        "MUDr. Peter Daňo",
        "František Matušík",
        "doc. MUDr. Mária Šramková, PhD.",
    ),
    "2023-09-25": ("Ing. Richard Takáč",),
    "2022-12-16": (
        "Mgr. Peter Wolf",
        "Ing. Milan Panáček",
        "Bc. Eduard Filo",
        "Pavel Halabrín",
        "MUDr. Viliam Cíbik, PhD.",
    ),
}
# Councilors who took the oath during a session, according to its minutes.
_SWORN_IN: dict[str, tuple[str, ...]] = {
    "2017-11-20": ("Ing. Zuzana Máčeková", "Pavel Halabrín"),
    "2023-11-27": ("Mgr. Dominika Vážna",),
}


def parse_tsk_attendance(pdf_bytes: bytes) -> list[str]:
    """Return the names of all councilors, present or not, from an attendance list."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc)
    names: list[str] = []
    for row in _ATTENDANCE_RE.findall(text):
        name, comma, degrees = row.partition(",")
        name = " ".join(w.capitalize() if w.isupper() else w for w in name.split())
        # The voting PDFs write this degree without the hyphen.
        names.append(name + comma + degrees.replace("EFOG-EBCOG", "EFOGEBCOG"))
    return names


def add_tsk_absences(votes: list[RawVote], names: Iterable[str]) -> None:
    """Mark those of the named councilors who took part in no vote as absent."""
    voted = {name_token_key(r.councilor_name) for v in votes for r in v.records}
    absent = [
        CouncilorVote(name, "NEPRITOMNY", "Neprítomný")
        for name in names
        if name_token_key(name) not in voted
    ]
    for vote in votes:
        vote.records.extend(absent)


def drop_absences_before_oath(votes: list[RawVote], names: Iterable[str]) -> None:
    """Remove the absences of new councilors from the votes held before they could vote."""
    waiting = {name_token_key(name) for name in names}
    for vote in votes:
        waiting -= {
            name_token_key(r.councilor_name) for r in vote.records if r.status != "NEPRITOMNY"
        }
        vote.records[:] = [
            r for r in vote.records if name_token_key(r.councilor_name) not in waiting
        ]


def parse_tsk_date(text: str) -> str | None:
    m = _DATE_DMY_RE.search(text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m2 = _DATE_DASH_RE.search(text)
    if m2:
        d, mo, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m3 = _DATE_TEXT_RE.search(text)
    if m3 and (month := m3.group(2)[:4].casefold()) in _MONTHS:
        return f"{m3.group(3)}-{_MONTHS.index(month) + 1:02d}-{int(m3.group(1)):02d}"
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

    parser_version = 4

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, timeout=45.0, **kwargs)

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()

        for page in count(1):
            resp = client.get(TSK_LIST_URL if page == 1 else f"{TSK_LIST_URL}&page={page}")
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            new_links = False
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if "/zasadnutia-zastupitelstva-tsk/zasadnutia-zastupitelstva-tsk/" not in href:
                    continue
                title = " ".join(a.get_text(" ", strip=True).split())
                m_pid = _PAGE_ID_RE.search(href)
                if not title or not m_pid or m_pid.group(1) in seen:
                    continue
                seen.add(m_pid.group(1))
                # The list shows when an article was published, on the day of the session or later.
                item = a.find_parent(class_="list_item")
                meta = item.find(class_="list_item__meta-date") if item else None
                published = parse_tsk_date(meta.get_text()) if meta else None
                if published and published < _FIRST_TERM_START:
                    continue
                new_links = True
                if re.match(r"pozvánka|oznámenie", title, re.I):
                    continue
                stubs.append(
                    SessionStub(
                        session_id=m_pid.group(1),
                        title=title,
                        session_date=None,
                        source_url=urljoin(TSK_HOST, href),
                    )
                )

            if not new_links:
                break

        return stubs

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        voting_pdf_url: str | None = None
        minutes_url: str | None = None
        resolutions_url: str | None = None
        attendance_url: str | None = None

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
            elif not resolutions_url and "uznes" in low and "oprav" not in low:
                resolutions_url = full_u
            elif not attendance_url and "prezencna" in low:
                attendance_url = full_u

        label = soup.find("th", string=re.compile("Dátum konania"))
        date_cell = label.find_next_sibling("td") if label else None
        published = soup.find(class_="index-metadata__date")
        sdate = next(
            filter(
                None,
                map(
                    parse_tsk_date,
                    (
                        date_cell.get_text() if date_cell else "",
                        voting_pdf_url or "",
                        minutes_url or "",
                        published.get_text() if published else "",
                    ),
                ),
            ),
            None,
        )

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
            drop_absences_before_oath(votes, _SWORN_IN.get(sdate or "", ()))
            # The voting PDF lists only those present. Nobody may be reported as absent when a
            # name could not be read, or before taking the oath in the constituent session.
            if votes and not warnings and "ustanovujúce" not in stub.title.casefold():
                if attendance_url:
                    attendance_resp = client.get(attendance_url)
                    attendance_resp.raise_for_status()
                    members = parse_tsk_attendance(attendance_resp.content)
                    voted = {name_token_key(r.councilor_name) for v in votes for r in v.records}
                    if unknown := voted - {name_token_key(name) for name in members}:
                        warnings.append(
                            "Not used, because these councilors are not in the attendance list: "
                            + ", ".join(sorted(unknown))
                        )
                    else:
                        add_tsk_absences(votes, members)
                else:
                    add_tsk_absences(votes, _EXCUSED_IN_MINUTES.get(sdate or "", ()))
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
