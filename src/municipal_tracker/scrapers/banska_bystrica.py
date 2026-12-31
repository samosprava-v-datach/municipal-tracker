from __future__ import annotations

import io
import logging
import re
import zipfile
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession, RawVote, VoteStatus
from ..processing import name_token_key
from .base import BaseScraper, SessionStub
from .ksk import decode_arial_glyphs
from .pdf_voting import is_valid_person_name, parse_row_status, parse_slovak_voting_pdf
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

EGOV_BASE = "https://egov.banskabystrica.sk"
LISTING_URL = f"{EGOV_BASE}/Default.aspx?NavigationState=261:0:&F144112005=1"
# The list shows 50 rows and its "next page" link loses the filter, so it is read year by year.
YEAR_URL = LISTING_URL + "&F144112001={year}"
FIRST_DATE = "2018-11-15"  # start of the oldest term collected

_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_ATTENDANCE_RE = re.compile(r"účasť|ucast|doch[áa]dzka", re.I)
_EXTRAORDINARY_RE = re.compile(r"\bmim\b|mimoriadn", re.I)
# File names "UZNESENIA MSZ BB 24.6.2025.PDF" and "UZN.MSZ - MIM.MAREC - NA INTERNET.PDF". The same
# column has annexes ("PRÍLOHA K UZN. Č. 643-2025") and corrections ("OPRAVA UZNESENIA MSZ.PDF").
_RESOLUTIONS_RE = re.compile(r'súbor "uzn', re.I)

_HEADING_RE = re.compile(
    r"VÝSLEDOK HLASOVANIA\s*č\s*\.\s*(\d[\d ]*?)\s*[-–]\s*BOD\s*č\s*\.\s*([^-–]*?)\s*[-–]\s*(.*)",
    re.I | re.S,
)
_NOTE_RE = re.compile(r"\(?Poznámka:\s*(.*?)\)?\s*$", re.I | re.S)
_TOTAL_RE = re.compile(
    r"(?:POČET )?(PR[ÍI]TOMN[ÝY]CH|NEPR[ÍI]TOMN[ÝY]CH)\s*:"
    r"|(ZA|PROTI)(?: HLASOVALO)?\s*:|(ZDR[ŽZ]ALO SA|NEHLASOVALO)\s*:",
    re.I,
)
# Some files are scans turned into text, with these misread letters.
_MISREAD = {
    "ţ": "ž",
    "Ţ": "Ž",
    "Mailing": "Majling",
    "Inq": "Ing",
    "árch.": "arch.",
    "NE HLASOVAL": "NEHLASOVAL",
}


def parse_bb_egov_table(
    html_text: str,
    *,
    min_date: str = FIRST_DATE,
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
        voting_url: str | None = None
        attendance_url: str | None = None
        extraordinary = False

        for idx, td in enumerate(tds[4:], start=4):
            for a in td.select("a[href*='FileOutputHttpHandler']"):
                img = a.find("img")
                ttl = (a.get("title") or (img.get("title") if img else "") or "").casefold()
                href = urljoin(EGOV_BASE + "/", str(a["href"]).lstrip("/"))
                extraordinary |= bool(_EXTRAORDINARY_RE.search(ttl))
                if _ATTENDANCE_RE.search(ttl):
                    attendance_url = attendance_url or href
                elif idx == 5 and not minutes_url:
                    minutes_url = href
                elif idx == 6:
                    if not resolutions_url and _RESOLUTIONS_RE.search(ttl):
                        resolutions_url = href
                elif not voting_url and "hlasovani" in ttl and re.search(r"\.(?:pdf|zip)", ttl):
                    voting_url = href

        # Without published votes: sessions that did not take place, and inaugural sessions,
        # which vote by show of hands without names.
        if not voting_url:
            continue

        kind = "mimoriadne zasadnutie" if extraordinary else "zasadnutie"
        title = f"{snum}. {kind} Mestského zastupiteľstva v Banskej Bystrici ({year})"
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
                    "voting_pdf_url": voting_url,
                    "minutes_url": minutes_url,
                    "resolutions_url": resolutions_url,
                    "attendance_url": attendance_url,
                },
            )
        )

    return sorted(results, key=lambda x: (x[0].session_date or "", x[0].session_id), reverse=True)


@dataclass
class _ResultTable:
    """One "VÝSLEDOK HLASOVANIA" report: a row per councilor, totals below."""

    heading: str
    note: str
    page: int | None
    rows: list[tuple[str, str]] = field(default_factory=list)  # (name, ballot)
    totals: dict[VoteStatus | str, int] = field(default_factory=dict)


def _fix_misread(text: str) -> str:
    for wrong, right in _MISREAD.items():
        text = text.replace(wrong, right)
    return re.sub(r"\s+(?=[.,])", "", " ".join(text.split()))


def _total_key(label: re.Match[str]) -> VoteStatus | str:
    word = (label[1] or label[2] or label[3]).upper()
    if word.startswith("PR") and label[1]:
        return "present"
    status = parse_row_status(word)
    assert status is not None
    return status


def _read_cells(doc: pymupdf.Document, page: pymupdf.Page) -> list[tuple[float, float, str]]:
    """Return (y, x, text) per table cell; decodes Arial fonts that have no Unicode map.

    A page may also use the same font with a map, so fonts need their full names, see the caller.
    """
    undecoded = {
        basefont
        for xref, ext, _type, basefont, _name, encoding in page.get_fonts()
        if encoding == "Identity-H" and ext != "n/a" and "ToUnicode" not in doc.xref_object(xref)
    }
    cells = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = "".join(
                decode_arial_glyphs(sp["text"]) if sp["font"] in undecoded else sp["text"]
                for sp in line["spans"]
            )
            if text := " ".join(text.split()):
                cells.append((line["bbox"][1], line["bbox"][0], text))
    return sorted(cells)


def _read_pdf_tables(pdf_bytes: bytes) -> list[_ResultTable]:
    tables: list[_ResultTable] = []
    pymupdf.TOOLS.set_subset_fontnames(True)
    try:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            pages = [_read_cells(doc, page) for page in doc]
    finally:
        pymupdf.TOOLS.set_subset_fontnames(False)
    for number, cells in enumerate(pages, start=1):
        columns = {
            low: (x, y)
            for y, x, text in cells
            if (low := text.casefold())
            in {"titul meno priezvisko", "poslanec", "strana", "hlasoval(a)"}
        }
        name_col = columns.get("titul meno priezvisko") or columns.get("poslanec")
        if not name_col or "strana" not in columns or "hlasoval(a)" not in columns:
            continue
        name_x, header_y = name_col
        party_x, ballot_x = columns["strana"][0], columns["hlasoval(a)"][0]

        top = [(y, text) for y, _x, text in cells if y < header_y - 4]
        start = next((y for y, t in top if t.upper().startswith("VÝSLEDOK HLASOVANIA")), None)
        if start is None:
            continue
        heading: list[str] = []
        note = ""
        for y, text in top:
            if y < start - 1:
                continue
            if m := _NOTE_RE.match(text):
                note = m[1]
                break
            if text.startswith("Zasadnutie"):
                break
            heading.append(text)
        table = _ResultTable(" ".join(heading), note, number)

        for y, x, text in cells:
            if y <= header_y + 4:
                continue
            if x >= ballot_x - 8 and parse_row_status(text):
                name = " ".join(
                    t
                    for ny, nx, t in cells
                    if abs(ny - y) <= 4.5 and name_x - 8 <= nx < party_x - 8
                )
                if name:
                    table.rows.append((name, text))
            if m := _TOTAL_RE.match(text):
                values = [text[m.end() :].strip()] + [
                    t
                    for ny, nx, t in sorted(cells, key=lambda c: c[1])
                    if nx > x and abs(ny - y) <= 5
                ]
                if value := next((v for v in values if v.isdigit()), None):
                    table.totals[_total_key(m)] = int(value)
        tables.append(table)
    return tables


def _read_docx_table(docx_bytes: bytes) -> _ResultTable:
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as archive:
        xml = BeautifulSoup(archive.read("word/document.xml"), "xml")
    lines = [" ".join(p.get_text().split()) for p in xml.find_all("p")]
    lines = [line for line in lines if line]
    heading = next((t for t in lines if t.upper().startswith("VÝSLEDOK HLASOVANIA")), "")
    note = next((m[1] for t in lines if (m := _NOTE_RE.match(t))), "")
    table = _ResultTable(heading, note, None)
    for tr in xml.find_all("tr"):
        cells = [" ".join(tc.get_text(" ").split()) for tc in tr.find_all("tc")]
        if len(cells) == 5 and cells[0].isdigit():
            table.rows.append((cells[2], cells[4]))
    for label, value in zip(lines, lines[1:]):
        if (m := _TOTAL_RE.match(label)) and value.isdigit():
            table.totals[_total_key(m)] = int(value)
    return table


def parse_bb_result_tables(
    content: bytes, *, session_id: str, voting_url: str, jurisdiction_slug: str
) -> tuple[list[RawVote], list[str]]:
    """Parse "VÝSLEDOK HLASOVANIA" reports: a PDF with a vote per page or a ZIP of DOCX files."""
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = sorted(n for n in archive.namelist() if n.lower().endswith(".docx"))
            tables = [_read_docx_table(archive.read(n)) for n in names]
    else:
        tables = _read_pdf_tables(content)

    votes: list[RawVote] = []
    warnings: list[str] = []
    for idx, table in enumerate(tables, start=1):
        head = _HEADING_RE.match(_fix_misread(table.heading))
        if not head:
            warnings.append(f"{voting_url}: report {idx} has no readable heading")
            continue
        number, bod, title = int(head[1].replace(" ", "")), head[2].strip(" ."), head[3].strip(" -")
        note = re.sub(r"^Uznesenie\b", "", _fix_misread(table.note)).strip(" -")
        vote_id = f"{jurisdiction_slug}-{session_id}-{number}-{idx}"
        records = []
        for raw_name, label in table.rows:
            name, status = _fix_misread(raw_name), parse_row_status(_fix_misread(label))
            if status and is_valid_person_name(name):
                records.append(CouncilorVote(name, status, label))
            else:
                warnings.append(f"Vote {vote_id}: unreadable row {raw_name!r} {label!r}")
        counts = {s: sum(r.status == s for r in records) for s in ("ZA", "PROTI", "ZDRZAL_SA")}
        counts["NEHLASOVAL"] = sum(r.status == "NEHLASOVAL" for r in records)
        counts["present"] = sum(counts.values())
        counts["NEPRITOMNY"] = len(records) - counts["present"]
        for key, got in counts.items():
            if got != table.totals.get(key):
                stated = table.totals.get(key)
                warnings.append(f"Vote {vote_id}: parsed {got} x {key}, document states {stated}")
        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=number,
                title=" - ".join(t for t in (title, note) if t) or f"Hlasovanie č. {number}",
                result=None,
                source_url=f"{voting_url}#page={table.page}" if table.page else voting_url,
                agenda_item=f"Bod {bod}." if bod else None,
                records=records,
            )
        )
    return votes, warnings


def _without_page_clip(pdf_bytes: bytes) -> bytes:
    """Make text that runs off the right edge of a page readable; a name would be cut there."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page in doc:
            box = page.mediabox
            page.set_mediabox(pymupdf.Rect(box.x0, box.y0, box.x1 + 300, box.y1))
            for xref in page.get_contents():
                stream = re.sub(rb"\bW\*?\s+n\b", b"n", doc.xref_stream(xref))
                doc.update_stream(xref, stream)
        return doc.tobytes()


def parse_bb_votes(
    content: bytes, *, session_id: str, voting_url: str, jurisdiction_slug: str
) -> tuple[list[RawVote], list[str]]:
    """Parse the published votes of a session, whichever of the two layouts the city used."""
    context = {"session_id": session_id, "jurisdiction_slug": jurisdiction_slug}
    votes, warnings = parse_bb_result_tables(content, voting_url=voting_url, **context)
    if votes or content[:2] == b"PK":
        return votes, warnings
    return parse_slovak_voting_pdf(
        _without_page_clip(content), voting_pdf_url=voting_url, **context
    )


def parse_excused_councilors(content: bytes) -> list[str] | None:
    """Return councilors excused from a whole session, None if the document is not readable.

    Those listed as present are ignored: the city reuses the document, so it sometimes still
    names a councilor who has already been replaced.
    """
    filetype = "docx" if content[:2] == b"PK" else "pdf"
    with pymupdf.open(stream=content, filetype=filetype) as doc:
        lines = [_fix_misread(line) for page in doc for line in page.get_text().splitlines()]
    if not any(is_valid_person_name(line) for line in lines):
        return None
    absent: list[str] = []
    in_absent = False
    for line in lines:
        if re.match(r"(?:ne)?ospravedln|nepr[íi]tomn", line, re.I):
            in_absent = True
        elif in_absent and is_valid_person_name(line) and not line.isupper():
            absent.append(line.strip(" ,;:"))
    return absent


def add_excused_councilors(
    votes: list[RawVote], absent: list[str]
) -> tuple[list[RawVote], list[str]]:
    """Record councilors excused from the whole session, whom list-style documents leave out."""
    warnings: list[str] = []
    voted = {
        name_token_key(r.councilor_name)
        for v in votes
        for r in v.records
        if r.status != "NEPRITOMNY"
    }
    missing = []
    for name in absent:
        if name_token_key(name) in voted:
            warnings.append(f"{name} is excused in the attendance list, but the votes list them")
        else:
            missing.append(name)
    result = []
    for vote in votes:
        listed = {name_token_key(r.councilor_name) for r in vote.records}
        extra = [
            CouncilorVote(name, "NEPRITOMNY", "Ospravedlnený")
            for name in missing
            if name_token_key(name) not in listed
        ]
        result.append(replace(vote, records=[*vote.records, *extra]))
    return result, warnings


class BanskaBystricaScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Banskej Bystrici (CG eGOV + voting PDFs)."""

    parser_version = 8

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, timeout=90.0, **kwargs)
        self._meta: dict[str, dict[str, str | None]] = {}

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        for year in range(date.today().year, int(FIRST_DATE[:4]) - 1, -1):
            resp = client.get(YEAR_URL.format(year=year))
            resp.raise_for_status()
            for stub, meta in parse_bb_egov_table(resp.text):
                self._meta[stub.session_id] = meta
                stubs.append(stub)
        return stubs

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._meta[stub.session_id]
        voting_url = str(meta["voting_pdf_url"])
        resp = client.get(voting_url)
        resp.raise_for_status()
        votes, warnings = parse_bb_votes(
            resp.content,
            session_id=stub.session_id,
            voting_url=voting_url,
            jurisdiction_slug=self.jurisdiction.slug,
        )

        absent: list[str] | None = None
        if attendance_url := meta.get("attendance_url"):
            resp = client.get(attendance_url)
            resp.raise_for_status()
            absent = parse_excused_councilors(resp.content)
        if absent is None:
            warnings.append("No readable attendance list, whole-session absences are derived")
        else:
            votes, absent_warnings = add_excused_councilors(votes, absent)
            warnings.extend(absent_warnings)

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=meta.get("session_number"),
            session_date=stub.session_date,
            title=stub.title,
            source_url=voting_url,
            minutes_url=meta.get("minutes_url"),
            resolutions_url=meta.get("resolutions_url"),
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=absent is None,
        )
