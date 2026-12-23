from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub
from .pdf_voting import backfill_absent_councilors, is_valid_person_name

logger = logging.getLogger(__name__)

NSK_HOST = "https://www.unsk.sk"
NSK_TERM_PAGES: tuple[tuple[str, str], ...] = (
    ("2026-2030", f"{NSK_HOST}/zobraz/sekciu/zasadnutia"),
    ("2022-2026", f"{NSK_HOST}/zobraz/sekciu/zasadnutia-2022-2026"),
)

_DATE_DMY_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_DATE_SK_MONTH_RE = re.compile(
    r"(\d{1,2})\.\s*(januára|februára|marca|apríla|mája|júna|júla|augusta|septembra|októbra|novembra|decembra)\s*(\d{4})",
    re.I,
)
_SK_MONTHS = {
    "januára": 1,
    "februára": 2,
    "marca": 3,
    "apríla": 4,
    "mája": 5,
    "júna": 6,
    "júla": 7,
    "augusta": 8,
    "septembra": 9,
    "októbra": 10,
    "novembra": 11,
    "decembra": 12,
}

_VOTE_START_RE = re.compile(r"Hlasovanie\s*č\.\s*(\d+)\b", re.I)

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
    m2 = _DATE_SK_MONTH_RE.search(text)
    if m2:
        d = int(m2.group(1))
        mo = _SK_MONTHS[m2.group(2).casefold()]
        y = int(m2.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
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
    if not is_valid_person_name(name_base):
        return None, club
    return name_base, club


def parse_nsk_voting_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    jurisdiction_slug: str = "nsk",
) -> tuple[list[RawVote], dict[str, str], str | None, list[str]]:
    """Parse NSK multi-page voting PDF into RawVotes + discovered clubs + session date."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    full_pages = [page.get_text("text") for page in doc]
    session_date = parse_nsk_date(full_pages[0]) if full_pages else None

    # Split into per-vote blocks (a vote can span 1-2 pages)
    vote_blocks: list[tuple[int, int, str]] = []
    cur_vnum: int | None = None
    cur_page = 1
    cur_lines: list[str] = []

    for page_idx, ptext in enumerate(full_pages, start=1):
        if session_date is None:
            session_date = parse_nsk_date(ptext)
        for line in ptext.splitlines():
            s = " ".join(line.split())
            if not s:
                continue
            m_start = _VOTE_START_RE.match(s)
            if m_start:
                if cur_vnum is not None and cur_lines:
                    vote_blocks.append((cur_vnum, cur_page, "\n".join(cur_lines)))
                cur_vnum = int(m_start.group(1))
                cur_page = page_idx
                cur_lines = [s]
            elif cur_vnum is not None:
                cur_lines.append(s)

    if cur_vnum is not None and cur_lines:
        vote_blocks.append((cur_vnum, cur_page, "\n".join(cur_lines)))

    votes: list[RawVote] = []
    clubs: dict[str, str] = {}
    warnings: list[str] = []

    for idx, (vnum, page_idx, block_text) in enumerate(vote_blocks, start=1):
        lines = [ln.strip() for ln in block_text.splitlines() if ln.strip()]
        # Title is lines from "Hlasovanie č. N..." until "Tajné hlasovanie"
        title_parts: list[str] = []
        for ln in lines:
            if ln.casefold().startswith(
                ("tajné hlasovanie", "hlasovanie uzavreté", "výsledky hlasovania")
            ):
                break
            title_parts.append(ln)
        vtitle = " ".join(title_parts) or f"Hlasovanie č. {vnum}"

        low_block = block_text.casefold()
        result: str | None = None
        if "návrh bol schválený" in low_block:
            result = "PRIJATE"
        elif "návrh nebol schválený" in low_block:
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

        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=vnum,
                title=vtitle,
                result=result,
                source_url=f"{voting_pdf_url}#page={page_idx}",
                agenda_item=None,
                material_url=None,
                records=records,
            )
        )

    votes = backfill_absent_councilors(votes)
    return votes, clubs, session_date, warnings


class NskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Nitrianskeho samosprávneho kraja (unsk.sk)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, timeout=45.0, **kwargs)
        self._session_meta: dict[str, dict[str, str]] = {}
        self._discovered_clubs: dict[str, tuple[str, str]] = {}

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        self._session_meta.clear()

        for term_id, page_url in NSK_TERM_PAGES:
            resp = client.get(page_url)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                txt = " ".join(a.get_text(" ", strip=True).split())
                href = str(a["href"]).strip()
                if not txt.casefold().startswith("hlasovania"):
                    continue
                m_oid = re.search(r"/Zobraz/Obsah/(\d+)", href, re.I)
                if not m_oid:
                    continue
                oid = m_oid.group(1)
                if oid in seen:
                    continue
                seen.add(oid)
                full_url = urljoin(NSK_HOST, href)
                m_num = re.search(r"(\d+)\.", txt)
                snum = m_num.group(1) if m_num else None
                self._session_meta[oid] = {
                    "term_id": term_id,
                    "session_number": snum or "",
                }
                stubs.append(
                    SessionStub(
                        session_id=oid,
                        title=txt,
                        session_date=parse_nsk_date(txt),
                        source_url=full_url,
                    )
                )

        return stubs

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "2022-2026"
        snum = meta.get("session_number") or None

        resp = client.get(stub.source_url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        pdf_url: str | None = None
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if "/files/showfile/" in href.casefold():
                # Pick the attachment inside main content ("Príloha")
                txt = a.get_text(" ", strip=True).casefold()
                if "príloha" in txt or "priloha" in txt or "hlasovan" in txt or pdf_url is None:
                    pdf_url = urljoin(NSK_HOST, href)
                    if "príloha" in txt or "priloha" in txt:
                        break

        votes: list[RawVote] = []
        warnings: list[str] = []
        sdate = stub.session_date

        if pdf_url:
            pdf_resp = client.get(pdf_url)
            pdf_resp.raise_for_status()
            if pdf_resp.content[:4] == b"%PDF":
                votes, clubs, pdf_date, warnings = parse_nsk_voting_pdf(
                    pdf_resp.content,
                    session_id=stub.session_id,
                    voting_pdf_url=pdf_url,
                    jurisdiction_slug=self.jurisdiction.slug,
                )
                if not sdate and pdf_date:
                    sdate = pdf_date
                for cname, club in clubs.items():
                    self._discovered_clubs.setdefault(cname, (club, term_id))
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
                ).as_dict()
                for name, (club, term_id) in sorted(self._discovered_clubs.items())
            ]
            self._write_json(
                self.raw_dir / "councilors.json",
                {
                    "jurisdiction_slug": self.jurisdiction.slug,
                    "fetched_at_utc": datetime.now(UTC).isoformat(),
                    "councilors": councilors,
                },
            )
        return counts
