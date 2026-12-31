from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection
from datetime import UTC, datetime
from urllib.parse import urljoin, urlparse

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession
from ..processing import name_token_key, strip_diacritics
from .base import BaseScraper, SessionStub
from .pdf_voting import add_excused_councilors, find_voting_pdf_urls, parse_slovak_voting_pdfs
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

# The city adds new sessions here; the pages of the terms are not always updated.
NITRA_OVERVIEW_PAGE = "https://nitra.sk/mestske-zastupitelstvo/"
NITRA_TERM_PAGES: list[str] = [
    "https://nitra.sk/mestske-zastupitelstvo-2026-2030/",
    "https://nitra.sk/mestske-zastupitelstvo-2022-2026-2/",
]
# The city corrected the year in the address of a published session. The old address still
# appears on the pages of the terms and redirects to the new one; the session keeps its ID.
_RENAMED_PAGES: dict[str, str] = {
    "ustanovujuce-riadne-zasadnutie-mestskeho-zastupitelstva-v-nitre-zvolane-na-19-11-2026": (
        "ustanovujuce-riadne-zasadnutie-mestskeho-zastupitelstva-v-nitre-zvolane-na-19-11-2022"
    ),
}

_DATE_DASH_RE = re.compile(r"(?<!\d)(\d{1,2})-(\d{1,2})-(\d{4})")
_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")
_MINUTES_NUM_RE = re.compile(r"\bzo?\s+(\d+)\s*\.?\s+zasadnutia")
# Printed in the minutes at the start of every day of the session
_EXCUSED_RE = re.compile(r"Ospravedlnení\s*:(.{0,400}?)Neskorší\s+príchod", re.S)
# Files called "Zápisnica" that are linked beside the minutes of a session: a working meeting,
# a public hearing of candidates
_OTHER_MINUTES_RE = re.compile(r"pracovneho-stretnutia|verejne-vypocutie")
# Heading of the columns of a session in the attendance list: "47.MZ", "46.MMZ", "42..MZ"
_ATTENDANCE_HEAD_RE = re.compile(r"(\d+)\s*\.+\s*M?MZ")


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

        sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", _RENAMED_PAGES.get(path, path)).strip("-")
        stubs.append(
            SessionStub(
                session_id=sid,
                title=title,
                session_date=sdate,
                source_url=full_url,
            )
        )

    return stubs


def parse_nitra_session_links(html_text: str) -> tuple[list[str], str | None, str | None]:
    """Extract (voting_pdfs, minutes_pdf, resolutions_pdf) from a Nitra MsZ session page."""
    soup = BeautifulSoup(html_text, "lxml")
    content = soup.select_one("main, article, .entry-content") or soup
    voting_pdfs = find_voting_pdf_urls(content, "https://nitra.sk/")
    minutes_pdf: str | None = None
    resolutions_pdf: str | None = None

    for a in content.select("a[href$='.pdf']"):
        href = urljoin("https://nitra.sk/", str(a["href"]))
        txt = " ".join(a.get_text(" ", strip=True).split()).casefold()
        low_href = href.casefold()
        if href in voting_pdfs:
            continue
        if not minutes_pdf and (
            ("zapisnic" in low_href or "zápisnic" in txt or "zapisnic" in txt)
            and not _OTHER_MINUTES_RE.search(low_href)
        ):
            minutes_pdf = href
        elif not resolutions_pdf and ("uzneseni" in low_href or "uzneseni" in txt):
            resolutions_pdf = href

    return voting_pdfs, minutes_pdf, resolutions_pdf


def find_attendance_pdf_urls(html_text: str) -> list[str]:
    """Return the attendance lists ("Dochádzka") of a session page, one for each day."""
    soup = BeautifulSoup(html_text, "lxml")
    content = soup.select_one("main, article, .entry-content") or soup
    urls = [urljoin("https://nitra.sk/", str(a["href"])) for a in content.select("a[href$='.pdf']")]
    return list(dict.fromkeys(u for u in urls if "dochadzka" in u.rsplit("/", 1)[-1].casefold()))


def parse_attendance(pdf_bytes: bytes, session_number: str) -> list[tuple[str, str]]:
    """Return (name, mark) pairs of a session, empty if the list does not have it.

    A list covers all sessions of the year. Each has two columns for every day, morning and
    afternoon, below a merged heading with its number.
    """
    marks: list[tuple[str, str]] = []
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        tables = [table.extract() for page in doc for table in page.find_tables().tables]
    for rows in tables:
        columns: list[int] = []
        names: list[str] = []
        for row in rows:
            heads = [_ATTENDANCE_HEAD_RE.fullmatch((cell or "").strip()) for cell in row]
            if any(heads):
                columns, number = [], None
                for i, cell in enumerate(row):
                    if cell is not None:  # None continues a merged cell
                        number = heads[i][1] if heads[i] else None
                    if number == session_number:
                        columns.append(i)
            elif columns and (row[0] or "").strip().isdigit():
                # Where a line of the table is missing, the names of two rows share the first cell.
                if row[1]:
                    names = row[1].split("\n")
                name = names.pop(0) if names else ""
                marks.extend((name, mark) for i in columns if (mark := (row[i] or "").strip()))
    return marks


def parse_printed_dates(pdf_bytes: bytes) -> list[str]:
    """Return the session dates printed in the heading of a voting PDF."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        heading = doc[0].get_text("text").split("Číslo hlasovania", 1)[0]
    return [
        f"{int(y):04d}-{int(mo):02d}-{int(d):02d}" for d, mo, y in _DATE_DOT_RE.findall(heading)
    ]


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", strip_diacritics(text).casefold())


def find_excused(minutes: str, session_number: str, members: Collection[str]) -> list[str] | None:
    """Return the members excused in the minutes, None if these are not minutes of the session.

    The minutes state surnames only; one shared by two members is not resolved.
    """
    heading = _MINUTES_NUM_RE.search(minutes)
    if not heading or heading[1] != session_number:
        return None
    excused = {word for block in _EXCUSED_RE.findall(minutes) for word in _words(block)}
    by_surname: dict[str, list[str]] = {}
    for name in members:
        by_surname.setdefault(_words(name)[-1], []).append(name)
    return [
        names[0]
        for surname, names in sorted(by_surname.items())
        if surname in excused and len(names) == 1
    ]


def find_absent(marks: list[tuple[str, str]], members: Collection[str]) -> list[CouncilorVote]:
    """Return the members marked only "O" (excused) or "N" (not excused) in the attendance list.

    The list adds degrees and spells middle names differently than the votes, so the first name
    and the surname decide.
    """
    listed = [(set(_words(name)), mark) for name, mark in marks]
    absent: list[CouncilorVote] = []
    for member in members:
        words = _words(member)
        own = {mark for name, mark in listed if {words[0], words[-1]} <= name}
        if own and own <= {"O", "N"}:
            raw_status = "Ospravedlnený" if "O" in own else "Neospravedlnený"
            absent.append(CouncilorVote(member, "NEPRITOMNY", raw_status))
    return absent


class NitraScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Nitre (nitra.sk + voting PDFs)."""

    parser_version = 10

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._rosters: dict[str, tuple[str, str, dict[str, str]]] = {}

    def _members_before(self, term_id: str, day: str) -> list[str]:
        """Return who appears in the votes of earlier sessions of the term.

        Only they are known to have taken the oath. Someone excused from the constituent
        session takes it later, and must not be reported absent until then.
        """
        members: dict[str, str] = {}
        for path in self.sessions_dir.glob("*.json"):
            if path.name not in self._rosters:
                data = json.loads(path.read_text(encoding="utf-8"))
                names = {
                    name_token_key(r["councilor_name"]): r["councilor_name"]
                    for v in data["votes"]
                    for r in v["records"]
                }
                self._rosters[path.name] = (data["term_id"], data["session_date"] or "", names)
            term, session_day, names = self._rosters[path.name]
            if term == term_id and session_day < day:
                members.update(names)
        return list(members.values())

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs_by_id: dict[str, SessionStub] = {}
        # The overview goes first: its links are current where a page of a term has an old one.
        for url in [NITRA_OVERVIEW_PAGE, *NITRA_TERM_PAGES]:
            resp = client.get(url)
            if resp.status_code == 404 and url != NITRA_OVERVIEW_PAGE:
                continue
            resp.raise_for_status()
            for stub in parse_nitra_term_page(resp.text):
                if stub.session_date and stub.session_date < "2022-11-01":
                    continue
                stubs_by_id.setdefault(stub.session_id, stub)

        return sorted(
            stubs_by_id.values(),
            # Oldest first: absences are recorded for those who appear in earlier sessions.
            key=lambda s: (s.session_date or "", s.session_id),
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        voting_pdfs, minutes_pdf, resolutions_pdf = parse_nitra_session_links(resp.text)

        votes = []
        warnings: list[str] = []
        session_date = stub.session_date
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
            # The city mistypes years in page titles (19.11.2026 published as 19.11.2022).
            # A continued session has a PDF per day, not always listed from the first day.
            printed = [day for _, content in documents for day in parse_printed_dates(content)]
            if printed and session_date not in printed:
                first_day = min(printed)
                warnings.append(f"Page states {session_date}, voting PDF states {first_day}")
                session_date = first_day

        m_num = _SESSION_NUM_RE.match(stub.title)
        term_id = infer_municipal_term(session_date)
        # The constituent session has no number.
        if votes and m_num and session_date:
            members = self._members_before(term_id, session_date)
            absent: list[CouncilorVote] | None = None
            if minutes_pdf:
                minutes_resp = client.get(minutes_pdf)
                minutes_resp.raise_for_status()
                with pymupdf.open(stream=minutes_resp.content, filetype="pdf") as doc:
                    minutes = "\n".join(page.get_text() for page in doc)
                excused = find_excused(minutes, m_num[1], members)
                if excused is None:
                    warnings.append(f"{minutes_pdf} are not minutes of session {m_num[1]}")
                    if _MINUTES_NUM_RE.search(minutes):  # they state another session
                        minutes_pdf = None
                else:
                    absent = [CouncilorVote(n, "NEPRITOMNY", "Ospravedlnený") for n in excused]
            if absent is None:
                # The minutes are published weeks after the votes, the attendance list with them.
                marks: list[tuple[str, str]] = []
                for url in find_attendance_pdf_urls(resp.text):
                    attendance_resp = client.get(url)
                    attendance_resp.raise_for_status()
                    marks += parse_attendance(attendance_resp.content, m_num[1])
                if not marks:
                    warnings.append(f"No readable attendance of session {m_num[1]}")
                absent = find_absent(marks, members)
            votes = add_excused_councilors(votes, absent)

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=m_num.group(1) if m_num else None,
            session_date=session_date,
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
