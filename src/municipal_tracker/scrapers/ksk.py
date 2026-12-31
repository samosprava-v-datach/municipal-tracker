from __future__ import annotations

import io
import logging
import re
import zipfile
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub
from .nsk import parse_nsk_date

logger = logging.getLogger(__name__)

KSK_HOST = "https://dz2fe.vucke.sk"
KSK_INDEX_URL = f"{KSK_HOST}/Home/Zasadnutia"

_DATE_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
# "Zápisnica zo 4. zasadnutia ... konaného dňa 21. apríla 2023 s pokračovaním 24. apríla 2023"
_MINUTES_HEAD_RE = re.compile(
    r"Zápisnica\s+zo?\s+(?:(\d+)\.|ustanovujúceho)\s.{0,150}?konaného\s+dňa\s+(.{0,20}?\d{4})",
    re.I | re.S,
)
# The header above the table, top to bottom: title, optional note, session and date. Title and
# note may wrap.
_VOTE_HEAD_RE = re.compile(
    r"Výsledok hlasovania\s*č\.\s*(\d+)\s*-\s*Bod\s*č\.\s*([^\-\n]+?)\s*-[\s-]*"
    r"(.+?)\s*(?:\(\s*Poznámka:\s*(.+?)\s*)?"
    r"(?:Zasadnutie\s*č\.\s*\d{6}|^(?-i:Dňa):?\s*\d{1,2}\.\d|^Riadok$|\Z)",
    re.I | re.S | re.M,
)

# Reports from 2022-2026 embed Arial without a Unicode map, so text extraction returns glyph
# indices. ASCII glyphs sit 29 below their code point; the rest follow Arial's glyph order.
# fmt: off
_ARIAL_GLYPHS: dict[int, str] = {
    98: "Ä", 101: "É", 103: "Ö", 104: "Ü", 105: "á", 108: "ä", 112: "é", 115: "ë",
    116: "í", 121: "ó", 123: "ô", 124: "ö", 126: "ú", 129: "ü", 134: "§", 139: "©",
    177: "–", 178: "—", 179: "“", 180: "”", 181: "‘", 182: "’", 196: "„", 200: "Á",
    203: "Í", 207: "Ó", 208: "Ô", 210: "Ú", 225: "ł", 226: "Š", 227: "š", 228: "Ž",
    229: "ž", 233: "Ý", 234: "ý", 253: "Č", 254: "č", 262: "Ď", 263: "ď", 267: "Ě",
    268: "ě", 269: "Ĺ", 270: "ĺ", 271: "Ľ", 272: "ľ", 277: "Ň", 278: "ň", 279: "Ő",
    280: "ő", 281: "Ŕ", 282: "ŕ", 283: "Ř", 284: "ř", 289: "Ť", 290: "ť", 291: "Ů",
    292: "ů", 293: "Ű", 294: "ű",
}
# fmt: on

_VOTE_MAP: dict[str, tuple[VoteStatus, str]] = {
    "za": ("ZA", "Za"),
    "proti": ("PROTI", "Proti"),
    "zdržal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "zdrzal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "nehlasoval": ("NEHLASOVAL", "Nehlasoval"),
    "neprítomný": ("NEPRITOMNY", "Neprítomný"),
    "nepritomny": ("NEPRITOMNY", "Neprítomný"),
    "ospravedlnený": ("NEPRITOMNY", "Ospravedlnený"),
}


def normalize_ksk_vote(raw: str | None) -> tuple[VoteStatus | None, str]:
    s = " ".join(str(raw or "").split())
    low = s.casefold()
    if low in _VOTE_MAP:
        return _VOTE_MAP[low]
    if "neprítomn" in low or "nepritomn" in low:
        return "NEPRITOMNY", "Neprítomný"
    if "nehlasov" in low:
        return "NEHLASOVAL", "Nehlasoval"
    if "zdržal" in low or "zdrzal" in low:
        return "ZDRZAL_SA", "Zdržal sa"
    if low == "proti":
        return "PROTI", "Proti"
    if low == "za":
        return "ZA", "Za"
    return None, s or "unknown"


def parse_ksk_date(text: str) -> str | None:
    m = _DATE_RE.search(text)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{y:04d}-{mo:02d}-{d:02d}"


def is_ksk_minutes(pdf_bytes: bytes, session_number: str | None, session_date: str | None) -> bool:
    """Tell whether the document is the minutes of the session.

    For minutes that are not published yet, the portal returns a PDF with an error message.
    """
    if pdf_bytes[:4] != b"%PDF":
        return False
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        m = _MINUTES_HEAD_RE.search(doc[0].get_text("text"))
    return (
        m is not None
        and (m[1] or "1") == session_number  # the constituent session is the first of the term
        and parse_nsk_date(m[2]) == session_date
    )


def decode_arial_glyphs(text: str) -> str:
    """Turn glyph indices of an Arial font without a Unicode map back into text."""
    return "".join(
        _ARIAL_GLYPHS.get(ord(ch)) or (chr(ord(ch) + 29) if 3 <= ord(ch) <= 97 else "\ufffd")
        for ch in text
    )


def _fonts_without_unicode(doc: pymupdf.Document, page: pymupdf.Page) -> set[str]:
    return {
        basefont.split("+")[-1]
        for xref, _ext, _type, basefont, _name, encoding in page.get_fonts()
        if encoding == "Identity-H" and "ToUnicode" not in doc.xref_object(xref)
    }


def _read_cells(doc: pymupdf.Document, page: pymupdf.Page) -> list[tuple[float, float, str]]:
    """Return (y, x, text) per text line; a line holds one table cell."""
    undecoded = _fonts_without_unicode(doc, page)
    cells: list[tuple[float, float, str]] = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = "".join(
                decode_arial_glyphs(sp["text"]) if sp["font"] in undecoded else sp["text"]
                for sp in line["spans"]
            )
            text = " ".join(text.split())
            if text:
                x, y = line["bbox"][:2]
                cells.append((float(y), float(x), text))
    return cells


def parse_ksk_vote_pdf(
    pdf_bytes: bytes,
    *,
    vote_id: str,
    vote_number: int,
    source_url: str,
) -> tuple[RawVote | None, list[str]]:
    """Parse one KSK 1-page voting PDF (from DownloadVotingList ZIP)."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    if len(doc) == 0:
        return None, [f"Vote {vote_id}: empty PDF"]

    pages = [_read_cells(doc, page) for page in doc]
    full_text = "\n".join(text for cells in pages for _y, _x, text in sorted(cells))
    m_head = _VOTE_HEAD_RE.search(full_text)
    if m_head:
        try:
            vote_number = int(m_head.group(1))
        except ValueError:
            pass
        bod = " ".join(m_head.group(2).split()).rstrip(".")
        agenda_item = f"Bod {bod}" if bod else None
        title = " ".join(m_head.group(3).split())
        # Votes on one agenda item differ only by the note
        if note := " ".join((m_head.group(4) or "").split()).removesuffix(")").strip():
            title = f"{title} — {note}"
    else:
        agenda_item = None
        title = f"Hlasovanie č. {vote_number}"

    # Extract rows by grouping spans on the same visual line (y coordinate)
    records: list[CouncilorVote] = []
    warnings: list[str] = []
    seen_names: set[str] = set()
    for spans in pages:
        # Find header row ("Titul Meno Priezvisko", "Strana", "Hlasoval(a)")
        header_y = 0.0
        name_min_x = 0.0
        strana_x = 9999.0
        for y, x, t in spans:
            low_t = t.casefold()
            if "hlasoval(a)" in low_t or "titul meno priezvisko" in low_t:
                header_y = max(header_y, y)
            if "titul meno" in low_t or "priezvisko" in low_t:
                name_min_x = x - 5.0
            if low_t == "strana":
                strana_x = x - 5.0

        # Group spans below header by y-bucket (tolerance ~6pt)
        rows_by_y: list[tuple[float, list[tuple[float, str]]]] = []
        for y, x, t in sorted(spans, key=lambda s: (s[0], s[1])):
            if y <= header_y + 3.0:
                continue
            if rows_by_y and abs(y - rows_by_y[-1][0]) <= 6.0:
                rows_by_y[-1][1].append((x, t))
            else:
                rows_by_y.append((y, [(x, t)]))

        for _y, row_items in rows_by_y:
            row_items.sort(key=lambda item: item[0])
            texts = [t for _x, t in row_items]
            if not texts or not texts[0].isdigit():
                continue
            status, raw_label = normalize_ksk_vote(texts[-1])
            if status is None:
                warnings.append(f"Vote {vote_id}: unknown vote in row {' | '.join(texts)}")
                continue
            # Use column x-boundaries when header was found, else join all middle non-digit spans
            if name_min_x > 0 and strana_x < 9999.0:
                name_parts = [
                    t for x, t in row_items[:-1] if name_min_x <= x < strana_x and not t.isdigit()
                ]
            else:
                middle = texts[1:-1]
                while middle and middle[0].isdigit():
                    middle = middle[1:]
                name_parts = middle
            name = " ".join(" ".join(name_parts).split()).strip(" ,;:")
            if not name or name.casefold() in seen_names:
                continue
            seen_names.add(name.casefold())
            records.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw_label))

    if not records:
        return None, [*warnings, f"Vote {vote_id}: 0 parsed records"]

    return (
        RawVote(
            vote_id=vote_id,
            vote_number=vote_number,
            title=title,
            result=None,
            source_url=source_url,
            agenda_item=agenda_item,
            material_url=None,
            records=records,
        ),
        warnings,
    )


class KskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Košického samosprávneho kraja (dz2fe.vucke.sk)."""

    parser_version = 5

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, timeout=60.0, **kwargs)
        self._session_meta: dict[str, dict[str, str]] = {}

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        self._session_meta.clear()

        # 1. Current term (7th: 2026-2030) listed directly on /Home/Zasadnutia
        resp = client.get(KSK_INDEX_URL)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        self._extract_sessions_from_table(soup, term_id="2026-2030", stubs=stubs, seen=seen)

        # 2. Previous term (6th: 2022-2026) via id_voting=20 for years 2026..2022
        for yr in (2026, 2025, 2024, 2023, 2022):
            r_yr = client.get(
                f"{KSK_HOST}/Home/ZasadnutiaRok",
                params={"id_voting": "20", "zyear": str(yr)},
            )
            if r_yr.status_code != 200:
                continue
            self._extract_sessions_from_table(
                BeautifulSoup(r_yr.text, "html.parser"),
                term_id="2022-2026",
                stubs=stubs,
                seen=seen,
            )

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def _extract_sessions_from_table(
        self,
        soup: BeautifulSoup,
        *,
        term_id: str,
        stubs: list[SessionStub],
        seen: set[str],
    ) -> None:
        by_id: dict[str, dict[str, str]] = {}
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            m = re.search(r"ZasadnutiaDetail\?id_session=(\d+)", href, re.I)
            if not m:
                continue
            sid = m.group(1)
            txt = " ".join(a.get_text(" ", strip=True).split())
            info = by_id.setdefault(
                sid,
                {"url": urljoin(KSK_HOST, href), "label": "", "date": ""},
            )
            dt = parse_ksk_date(txt)
            if dt:
                # The day of a continuation follows in the next column
                info["date"] = info["date"] or dt
            elif txt and not info["label"]:
                info["label"] = txt

        for sid, info in by_id.items():
            if sid in seen:
                continue
            seen.add(sid)
            label = info["label"] or sid
            snum = label.split("-")[0] if "-" in label else label
            self._session_meta[sid] = {"term_id": term_id, "session_number": snum}
            stubs.append(
                SessionStub(
                    session_id=sid,
                    title=f"{snum}. zasadnutie Zastupiteľstva KSK ({label})",
                    session_date=info["date"] or None,
                    source_url=info["url"],
                )
            )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "2022-2026"
        snum = meta.get("session_number") or None

        zip_url = f"{KSK_HOST}/Home/DownloadVotingList?id_session={stub.session_id}"
        resp = client.get(zip_url)
        votes: list[RawVote] = []
        warnings: list[str] = []

        if resp.status_code == 200 and resp.content[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                # index.pdf is a summary of the session, not a vote
                pdf_names = sorted(n for n in zf.namelist() if re.fullmatch(r"\d+\.pdf", n, re.I))
                for idx, fname in enumerate(pdf_names, start=1):
                    vid = f"{self.jurisdiction.slug}-{stub.session_id}-{idx}"
                    try:
                        rv, vwarn = parse_ksk_vote_pdf(
                            zf.read(fname),
                            vote_id=vid,
                            vote_number=idx,
                            source_url=stub.source_url,
                        )
                        warnings.extend(vwarn)
                        if rv is not None:
                            votes.append(rv)
                    except Exception as exc:
                        warnings.append(f"Vote {vid} ({fname}): parse error {exc}")
        else:
            warnings.append(f"DownloadVotingList returned HTTP {resp.status_code} (not a ZIP)")

        minutes_url = f"{KSK_HOST}/downloadZapisnica.ashx?ID={stub.session_id}"
        minutes = client.get(minutes_url)
        has_minutes = minutes.status_code == 200 and is_ksk_minutes(
            minutes.content, snum, stub.session_date
        )

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=snum,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_url if has_minutes else None,
            resolutions_url=f"{KSK_HOST}/Home/DownloadResolution?id_session={stub.session_id}",
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
        )
