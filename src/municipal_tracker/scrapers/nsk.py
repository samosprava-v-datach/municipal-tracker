from __future__ import annotations

import logging
import re
from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from ..processing import TITLES_RE, name_token_key
from .base import BaseScraper, SessionStub
from .pdf_voting import backfill_absent_councilors, is_valid_person_name

logger = logging.getLogger(__name__)

NSK_HOST = "https://www.unsk.sk"
NSK_TERM_PAGES: tuple[tuple[str, str], ...] = (
    ("2026-2030", f"{NSK_HOST}/zobraz/sekciu/zasadnutia"),
    ("2022-2026", f"{NSK_HOST}/zobraz/sekciu/zasadnutia-2022-2026"),
)

_DATE_DMY_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_DATE_SK_MONTH_RE = re.compile(r"(\d{1,2})\.\s*([^\W\d_]+)\s*(\d{4})")
# Told apart by three letters, because the PDFs misspell the rest ("decemra").
_SK_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec"), 1
    )
}

# The PDFs misspell the word: "Hlasoveie č. 15", "Hlasoavanie č. 5", "Hlasovanieč č. 27"
_VOTE_START_RE = re.compile(r"Hlas\w+\s*č\.\s*(\d+)\b", re.I)
# The table below the title; after a long title each of its words may be on its own line
_VOTE_TABLE_RE = re.compile(
    r"^(?:tajné\s+hlasovanie|hlasovanie\s+uzavreté|výsledky\s+hlasovania)", re.I | re.M
)
# The agenda item above a vote: "Bod č. 12: Návrh ...", "Bod č.12 Návrh ..."
_AGENDA_ITEM_RE = re.compile(r"\bBod\s*č\.\s*(\d+)\s*:?\s*(.+)")
# Misspelled item numbers. The votes before and after them are on items 9 and 11, and on item 16.
# https://www.unsk.sk/files/showfile/103747#page=50
# https://www.unsk.sk/files/showfile/97275#page=59
_AGENDA_NUMBER_TYPOS = {
    "Bod č. 110 Návrh": "Bod č. 10 Návrh",
    "Bod č. 16 20: Návrh": "Bod č. 16: Návrh",
}
_SEATS_RE = re.compile(r"Počet osôb\s*(\d+)", re.I)
_ATTENDANCE_RE = re.compile(r"(?:(.*)\s)?(?:([PON])(\s*-\s*nastúpenie.*)?|zánik mandátu)", re.I)

# The voting software misspells a name that the attendance lists and the portal write correctly
_SURNAME_TYPOS = {
    "Aschengeschvanter": "Aschengeschvantner",
    "As.chengeschvanter": "Aschengeschvantner",
}

_SECTION_HEADERS: dict[str, tuple[VoteStatus, str]] = {
    "hlasy za:": ("ZA", "Za"),
    "hlasy proti:": ("PROTI", "Proti"),
    "zdržali sa:": ("ZDRZAL_SA", "Zdržali sa"),
    "zdrzali sa:": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasovali:": ("NEHLASOVAL", "Nehlasovali"),
    "nehasovali:": ("NEHLASOVAL", "Nehlasovali"),  # typo present in NSK PDFs
    "prázdne hlasy:": ("NEHLASOVAL", "Prázdne hlasy"),
    "neprítomní:": ("NEPRITOMNY", "Neprítomní"),
    "nepritomni:": ("NEPRITOMNY", "Neprítomní"),
}

_NAME_CLUB_RE = re.compile(r"^(.+?)\s*\(([^()]+)\)\s*$")


def parse_nsk_date(text: str) -> str | None:
    m = _DATE_DMY_RE.search(text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    for day, month, year in _DATE_SK_MONTH_RE.findall(text):
        if mo := _SK_MONTHS.get(month.casefold()[:3]):
            return f"{int(year):04d}-{mo:02d}-{int(day):02d}"
    return None


def _clean_nsk_councilor_entry(raw_entry: str) -> tuple[str | None, str | None]:
    """Parse 'Agócs Kőrösi Ildikó, Mgr. (SZÖVETSÉG - ALIANCIA)' -> (name, club)."""
    s = " ".join(raw_entry.replace("\xa0", " ").split()).strip(" ,;:")
    if not s or len(s) < 4 or len(s) > 120:
        return None, None
    club: str | None = None
    m = _NAME_CLUB_RE.match(s)
    if m:
        s = m.group(1).strip(" ,;:")
        club = " ".join(m.group(2).split()) or None
    s = re.sub(r"\([^)]*$", "", s).strip(" ,;:")
    # Strip trailing titles after comma for validation, keep clean name without titles
    name_base = s.split(",", 1)[0].strip()
    surname, _, first_name = name_base.partition(" ")
    name_base = f"{_SURNAME_TYPOS.get(surname, surname)} {first_name}"
    if not is_valid_person_name(name_base):
        return None, club
    return name_base, club


def _parse_agenda_item(lines_above_vote: list[str]) -> str | None:
    heading = " ".join(lines_above_vote)
    for typo, right in _AGENDA_NUMBER_TYPOS.items():
        heading = heading.replace(typo, right)
    m = _AGENDA_ITEM_RE.search(heading)
    return f"Bod {m[1]}: {m[2]}" if m else None


def parse_nsk_attendance(pdf_bytes: bytes) -> tuple[list[str], list[str]]:
    """Return who missed the session, and the replacements who took a seat during it.

    The names are written as in the voting PDFs, surname first.
    """
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        lines = [" ".join(ln.split()) for page in doc for ln in page.get_text("text").splitlines()]
    absent: list[str] = []
    replacements: list[str] = []
    entry: list[str] = []
    for line in filter(None, lines):
        if "ZNSK" in line or any(ch.isdigit() for ch in line):
            entry = []  # the table heading ends with the number and date of the session
            continue
        m = _ATTENDANCE_RE.fullmatch(line)
        if not m:
            entry.append(line)
            continue
        full_name = " ".join([*entry, m[1] or ""]).split(",", 1)[0]
        entry = []
        first_name, _, surname = " ".join(TITLES_RE.sub(" ", full_name).split()).partition(" ")
        name = f"{surname} {first_name}"
        if not is_valid_person_name(name):
            continue
        if m[3]:
            replacements.append(name)
        elif m[2] in ("O", "N"):
            absent.append(name)
    return absent, replacements


def _add_absences(
    votes: list[RawVote],
    seats: list[int | None],
    absent: Collection[str],
    replacements: Collection[str],
) -> list[RawVote]:
    """Record absent councilors, except in the votes held before they took their seat."""
    if not votes:
        return votes
    first_vote: dict[str, int] = {}
    for i, v in enumerate(votes):
        for r in v.records:
            first_vote.setdefault(name_token_key(r.councilor_name), i)
    whole_session = [
        CouncilorVote(councilor_name=name, status="NEPRITOMNY", raw_status="Neprítomný")
        for name in absent
        if name_token_key(name) not in first_vote
    ]
    head = replace(votes[0], records=[*votes[0].records, *whole_session])
    votes = backfill_absent_councilors([head, *votes[1:]])

    replacement_keys = {name_token_key(name) for name in replacements}
    for i in range(1, len(votes)):
        before, now = seats[i - 1], seats[i]
        if not before or not now or now <= before:
            continue
        # The number of seats grew, so new councilors took the oath just before this vote
        joined = {key for key, first in first_vote.items() if first == i}
        if len(joined) > now - before:  # others only came late
            joined &= replacement_keys
        if len(joined) != now - before:
            continue
        for j in range(i):
            records = [
                r for r in votes[j].records if name_token_key(r.councilor_name) not in joined
            ]
            votes[j] = replace(votes[j], records=records)
    return votes


def parse_nsk_voting_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    jurisdiction_slug: str = "nsk",
    absent: Collection[str] = (),
    replacements: Collection[str] = (),
) -> tuple[list[RawVote], dict[str, str], str | None, list[str]]:
    """Parse NSK multi-page voting PDF into RawVotes + discovered clubs + session date."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    full_pages = [page.get_text("text") for page in doc]
    session_date = parse_nsk_date(full_pages[0]) if full_pages else None

    # Split into per-vote blocks (a vote can span 1-2 pages)
    vote_blocks: list[tuple[int, int, str | None, str]] = []
    cur_vnum: int | None = None
    cur_page = 0
    cur_item: str | None = None
    cur_lines: list[str] = []

    for page_idx, ptext in enumerate(full_pages, start=1):
        if session_date is None:
            session_date = parse_nsk_date(ptext)
        # Each vote starts on a new page, headed by its agenda item
        page_top: list[str] = []
        for line in ptext.splitlines():
            s = " ".join(line.split())
            if not s:
                continue
            m_start = _VOTE_START_RE.match(s)
            if m_start:
                if cur_vnum is not None and cur_lines:
                    vote_blocks.append((cur_vnum, cur_page, cur_item, "\n".join(cur_lines)))
                # A second vote on one page has no certain item
                cur_item = _parse_agenda_item(page_top) if cur_page != page_idx else None
                cur_vnum = int(m_start.group(1))
                cur_page = page_idx
                cur_lines = [s]
                continue
            page_top.append(s)
            if cur_vnum is not None:
                cur_lines.append(s)

    if cur_vnum is not None and cur_lines:
        vote_blocks.append((cur_vnum, cur_page, cur_item, "\n".join(cur_lines)))

    votes: list[RawVote] = []
    seats: list[int | None] = []
    clubs: dict[str, str] = {}
    warnings: list[str] = []

    for idx, (vnum, page_idx, agenda_item, block_text) in enumerate(vote_blocks, start=1):
        lines = [ln.strip() for ln in block_text.splitlines() if ln.strip()]
        # Title is lines from "Hlasovanie č. N..." until "Tajné hlasovanie"
        vtitle = " ".join(_VOTE_TABLE_RE.split(block_text, maxsplit=1)[0].split())

        low_block = block_text.casefold()
        result: str | None = None
        if "návrh bol schválený" in low_block:
            result = "PRIJATE"
        elif "návrh bol zamietnutý" in low_block:
            result = "NEPRIJATE"

        # Parse vote sections; entries may wrap onto the next line when "(CLUB)" wraps
        current_status: VoteStatus | None = None
        current_raw = ""
        section_entries: list[tuple[VoteStatus, str, str]] = []
        pending_line: str | None = None

        def _flush_pending() -> None:
            nonlocal pending_line
            if pending_line and current_status is not None:
                section_entries.append((current_status, current_raw, pending_line))
            pending_line = None

        for ln in lines:
            low_ln = ln.casefold()
            if low_ln in _SECTION_HEADERS:
                _flush_pending()
                current_status, current_raw = _SECTION_HEADERS[low_ln]
                continue
            if current_status is None:
                continue
            # Skip page headers/footers or next agenda-item headings
            if low_ln.startswith(("bod č.", "bod č ", "tajné hlasovanie")):
                _flush_pending()
                current_status = None
                continue
            if (
                "zasadnutie zastupiteľstva nsk" in low_ln
                or low_ln.startswith(("strana ", "výsledok:", "počet "))
            ):
                continue
            # If pending_line has an unclosed '(' then this line is its continuation
            if pending_line and "(" in pending_line and ")" not in pending_line:
                pending_line = f"{pending_line} {ln}"
                if ")" in pending_line:
                    _flush_pending()
                continue
            # If current line starts with '(' it belongs to previous pending_line
            if pending_line and ln.startswith("("):
                pending_line = f"{pending_line} {ln}"
                if ")" in pending_line:
                    _flush_pending()
                continue
            _flush_pending()
            pending_line = ln
            if "(" in pending_line and ")" in pending_line:
                _flush_pending()
        _flush_pending()

        records: list[CouncilorVote] = []
        seen_names: set[str] = set()
        for st, raw_lbl, raw_entry in section_entries:
            cname, club = _clean_nsk_councilor_entry(raw_entry)
            if not cname:
                continue
            nkey = cname.casefold()
            if nkey in seen_names:
                continue
            seen_names.add(nkey)
            if club:
                clubs[cname] = club
            records.append(CouncilorVote(councilor_name=cname, status=st, raw_status=raw_lbl))

        vote_id = f"{jurisdiction_slug}-{session_id}-{vnum}-{idx}"
        if not records:
            warnings.append(f"Vote {vote_id} had 0 parsed records")
            continue

        m_seats = _SEATS_RE.search(block_text)
        seats.append(int(m_seats[1]) if m_seats else None)
        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=vnum,
                title=vtitle,
                result=result,
                source_url=f"{voting_pdf_url}#page={page_idx}",
                agenda_item=agenda_item,
                material_url=None,
                records=records,
            )
        )

    votes = _add_absences(votes, seats, absent, replacements)
    return votes, clubs, session_date, warnings


def _get_attachment(client: httpx.Client, page_url: str) -> tuple[str | None, bytes]:
    """Return the address and content of the document attached to a page of the portal."""
    resp = client.get(page_url)
    resp.raise_for_status()
    pdf_url: str | None = None
    for a in BeautifulSoup(resp.text, "html.parser").find_all("a", href=True):
        href = str(a["href"]).strip()
        if "/files/showfile/" in href.casefold():
            # Pick the attachment inside main content ("Príloha")
            txt = a.get_text(" ", strip=True).casefold()
            if "príloha" in txt or "priloha" in txt or "hlasovan" in txt or pdf_url is None:
                pdf_url = urljoin(NSK_HOST, href)
                if "príloha" in txt or "priloha" in txt:
                    break
    if not pdf_url:
        return None, b""
    pdf_resp = client.get(pdf_url)
    pdf_resp.raise_for_status()
    return pdf_url, pdf_resp.content


class NskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Nitrianskeho samosprávneho kraja (unsk.sk)."""

    parser_version = 6

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, timeout=45.0, **kwargs)
        self._session_meta: dict[str, dict[str, str]] = {}
        self._discovered_clubs: dict[tuple[str, str], str] = {}

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        self._session_meta.clear()

        for term_id, page_url in NSK_TERM_PAGES:
            resp = client.get(page_url)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            attendance_urls: dict[str, str] = {}
            term_sessions: list[str] = []
            for a in soup.find_all("a", href=True):
                txt = " ".join(a.get_text(" ", strip=True).split())
                href = str(a["href"]).strip()
                m_oid = re.search(r"/Zobraz/Obsah/(\d+)", href, re.I)
                if not m_oid:
                    continue
                full_url = urljoin(NSK_HOST, href)
                m_num = re.search(r"\d+", txt)
                snum = m_num.group() if m_num else ""
                if txt.casefold().startswith("dochádzka"):
                    attendance_urls[snum] = full_url
                    continue
                if not txt.casefold().startswith(("hlasovania", "hlasovanie")):
                    continue
                oid = m_oid.group(1)
                if oid in seen:
                    continue
                seen.add(oid)
                term_sessions.append(oid)
                self._session_meta[oid] = {"term_id": term_id, "session_number": snum}
                stubs.append(
                    SessionStub(
                        session_id=oid,
                        title=txt,
                        session_date=parse_nsk_date(txt),
                        source_url=full_url,
                    )
                )
            for oid in term_sessions:
                meta = self._session_meta[oid]
                meta["attendance_url"] = attendance_urls.get(meta["session_number"], "")

        return stubs

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "2022-2026"
        snum = meta.get("session_number") or None

        absent: list[str] = []
        replacements: list[str] = []
        if attendance_url := meta.get("attendance_url"):
            _, attendance_pdf = _get_attachment(client, attendance_url)
            if attendance_pdf[:4] == b"%PDF":
                absent, replacements = parse_nsk_attendance(attendance_pdf)

        votes: list[RawVote] = []
        warnings: list[str] = []
        sdate = stub.session_date

        pdf_url, voting_pdf = _get_attachment(client, stub.source_url)
        if pdf_url:
            if voting_pdf[:4] == b"%PDF":
                votes, clubs, pdf_date, warnings = parse_nsk_voting_pdf(
                    voting_pdf,
                    session_id=stub.session_id,
                    voting_pdf_url=pdf_url,
                    jurisdiction_slug=self.jurisdiction.slug,
                    absent=absent,
                    replacements=replacements,
                )
                if not sdate and pdf_date:
                    sdate = pdf_date
                for cname, club in clubs.items():
                    self._discovered_clubs.setdefault((cname, term_id), club)
            else:
                warnings.append(f"Attachment {pdf_url} is not a PDF")
        else:
            warnings.append("No voting PDF attachment found on content page")

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=snum,
            session_date=sdate,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=None,
            resolutions_url=None,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=not absent,
        )

    def collect(
        self,
        *,
        force: bool = False,
        limit: int | None = None,
        skip_future: bool = True,
    ) -> dict[str, int]:
        counts = super().collect(force=force, limit=limit, skip_future=skip_future)
        if self._discovered_clubs:
            councilors = [
                CouncilorMeta(
                    councilor_id=name,
                    full_name=name,
                    group=club,
                    email=None,
                    term_id=term_id,
                    source_url=f"{NSK_HOST}/zobraz/sekciu/poslanci-kraja-2026-2030",
                )
                for (name, term_id), club in sorted(self._discovered_clubs.items())
            ]
            self._save_councilors(councilors)
        return counts
