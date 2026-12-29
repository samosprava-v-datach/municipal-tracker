from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

BBSK_HOST = "https://www.bbsk.sk"
BBSK_TERM_PAGES: tuple[tuple[str, str], ...] = (
    ("2026-2030", f"{BBSK_HOST}/zasadnutia-zastupitestva-bbsk-2026-2030"),
    ("2022-2026", f"{BBSK_HOST}/zasadnutia-zastupitestva-bbsk-2022-2026"),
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
_DATE_SK_RE = re.compile(
    r"(\d{1,2})\.\s*(januára|februára|marca|apríla|mája|júna|júla|augusta|septembra|októbra|novembra|decembra)\s*(\d{4})",
    re.I,
)
_DATE_DMY_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
# The header above the table, top to bottom: title, optional note, session. Title and note may wrap.
_VOTE_HEAD_RE = re.compile(
    r"Výsledok hlasovania\s*č\.\s*(\d+)\s*-\s*Bod\s*č\.\s*([^-]+?)\s*-\s*(.+?)"
    r"(?:\s*Poznámka:\s*(.*?))?\s*Zasadnutie \d+ - ",
    re.I,
)

_VOTE_MAP: dict[str, tuple[VoteStatus, str]] = {
    "za": ("ZA", "Za"),
    "proti": ("PROTI", "Proti"),
    "zdržal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "zdrzal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "nehlasoval": ("NEHLASOVAL", "Nehlasoval"),
    "neprítomný": ("NEPRITOMNY", "Neprítomný"),
    "nepritomny": ("NEPRITOMNY", "Neprítomný"),
}


def normalize_bbsk_vote(raw: str | None) -> tuple[VoteStatus | None, str]:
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


def parse_bbsk_date(text: str) -> str | None:
    m = _DATE_SK_RE.search(text)
    if m:
        d = int(m.group(1))
        mo = _SK_MONTHS[m.group(2).casefold()]
        y = int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m2 = _DATE_DMY_RE.search(text)
    if m2:
        d, mo, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def parse_bbsk_sessions_js(html: str) -> list[dict[str, str]]:
    """Extract session entries from the inline JS `const data = [...]` array on BBSK pages."""
    m = re.search(r"const\s+data\s*=\s*\[(.*?)\];", html, re.S)
    if not m:
        return []
    body = m.group(1)
    entries: list[dict[str, str]] = []
    for obj_m in re.finditer(r"\{([^{}]+)\}", body):
        chunk = obj_m.group(1)
        m_num = re.search(r'zasadnutie\s*:\s*"([^"]*)"', chunk)
        m_date = re.search(r'datum\s*:\s*"([^"]*)"', chunk)
        m_href = re.search(r"href=['\"]([^'\"]+)['\"]", chunk)
        if not m_href:
            continue
        entries.append(
            {
                "number": (m_num.group(1).strip() if m_num else ""),
                "date_raw": (m_date.group(1).strip() if m_date else ""),
                "href": m_href.group(1).strip(),
            }
        )
    return entries


def parse_bbsk_vote_pdf(
    pdf_bytes: bytes,
    *,
    vote_id: str,
    vote_number: int,
    source_url: str,
) -> tuple[RawVote | None, list[str]]:
    """Parse one BBSK 1-page voting PDF (Hlasoval(a) | Strana | Poslanec | Karta | Riadok)."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    if len(doc) == 0:
        return None, [f"Vote {vote_id}: empty PDF"]

    # Older files store the note before the title, so order the lines by their position on the page.
    # get_text("text", sort=True) would drop the lines of slightly tilted pages.
    lines = [
        (line["bbox"][1], line["bbox"][0], "".join(sp["text"] for sp in line["spans"]))
        for block in doc[0].get_text("dict")["blocks"]
        for line in block.get("lines", [])
    ]
    header = " ".join(" ".join(text for _y, _x, text in sorted(lines)).split())
    m_head = _VOTE_HEAD_RE.search(header)
    if m_head:
        try:
            vote_number = int(m_head.group(1))
        except ValueError:
            pass
        bod = " ".join(m_head.group(2).split()).rstrip(".")
        agenda_item = f"Bod {bod}" if bod else None
        title = m_head.group(3)
        note = m_head.group(4)
        if note and note.casefold() not in title.casefold():
            title = f"{title} — {note}"
    else:
        agenda_item = None
        title = f"Hlasovanie č. {vote_number}"

    records: list[CouncilorVote] = []
    seen_names: set[str] = set()

    for page in doc:
        spans: list[tuple[float, float, str]] = []
        for blk in page.get_text("dict").get("blocks", []):
            for line in blk.get("lines", []):
                for sp in line.get("spans", []):
                    t = " ".join(str(sp.get("text") or "").split())
                    if not t:
                        continue
                    bbox = sp.get("bbox", [0, 0, 0, 0])
                    spans.append((float(bbox[1]), float(bbox[0]), t))

        header_y = 0.0
        for y, _x, t in spans:
            if "hlasoval(a)" in t.casefold() or t.casefold() == "poslanec":
                header_y = max(header_y, y)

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
            # The footer row "Neprítomných: 17 | Proti: 0 | ..." is not a councilor
            if len(texts) < 3 or texts[0].endswith(":"):
                continue
            # Handle both left-to-right and right-to-left column orderings
            status, raw_label = normalize_bbsk_vote(texts[0])
            if status is not None:
                # Format: [Hlasoval(a), Strana, Poslanec, (Karta), Riadok]
                middle = texts[1:]
                while middle and middle[-1].isdigit():
                    middle = middle[:-1]
                while middle and middle[0].isdigit():
                    middle = middle[1:]
                name = " ".join(middle[0].split()) if middle else ""
            else:
                status, raw_label = normalize_bbsk_vote(texts[-1])
                if status is None:
                    continue
                middle = texts[:-1]
                while middle and middle[0].isdigit():
                    middle = middle[1:]
                name = " ".join(middle[0].split()) if middle else ""

            if not name or name.casefold() in seen_names:
                continue
            seen_names.add(name.casefold())
            records.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw_label))

    if not records:
        return None, [f"Vote {vote_id}: 0 parsed records"]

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
        [],
    )


_SHOW_OF_HANDS_RE = re.compile(
    r"HLASOVANIE Č\.:\s*\.*\s*(\d+)[\s.]*K bodu programu:\s*(.+?)\s*POČET PRÍTOMNÝCH:\s*(\d+)"
    r"\s*ZA HLASOVALO:\s*(\d+)\s*PROTI HLASOVALO:\s*(\d+)\s*ZDRŽALO SA:\s*(\d+)"
)
# A session may have all its votes by show of hands in one document instead.
_VOTE_LIST_RE = re.compile(
    r"Hlasovanie č\.\s*(\d+)\s*[-–]\s*(.+?)\s*Prítomných:\s*(\d+)\s*Za:?\s*(\d+)"
    r"\s*Proti:?\s*(\d+)\s*Zdržalo sa:?\s*(\d+)"
)
_VOTE_FILE_RE = re.compile(r"(hlasovanie-)\d+\.pdf$", re.I)
_VOTE_LABEL_RE = re.compile(r"hlasovania\s+č\.\s*(\d+)", re.I)
# "27 / Mgr. Elena Kaliská / O" on three lines: present, excused or unexcused
_ATTENDANCE_ROW_RE = re.compile(r"^(\d+)\s*\n(.+?)\s*\n([PON])\s*$", re.M)


def _pdf_text(pdf_bytes: bytes) -> str:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


def is_bbsk_show_of_hands(pdf_bytes: bytes) -> bool:
    return "HLASOVANIE ZDVIHNUTÍM RUKY" in _pdf_text(pdf_bytes)


def is_bbsk_vote_list(pdf_bytes: bytes) -> bool:
    return "ZOZNAMHLASOVANÍ" in "".join(_pdf_text(pdf_bytes).split())


def parse_bbsk_attendance_pdf(pdf_bytes: bytes) -> dict[str, bool]:
    """Return who was present at a session, or nothing when a row of the list was not read."""
    rows = _ATTENDANCE_ROW_RE.findall(_pdf_text(pdf_bytes))
    if [int(number) for number, _, _ in rows] != list(range(1, len(rows) + 1)):
        return {}
    return {" ".join(name.split()): mark == "P" for _, name, mark in rows}


def parse_bbsk_show_of_hands_pdf(
    pdf_bytes: bytes, attendance: dict[str, bool], *, vote_id: str, source_url: str
) -> tuple[RawVote | None, list[str]]:
    """Parse a vote by show of hands, which states only totals."""
    m = _SHOW_OF_HANDS_RE.search(" ".join(_pdf_text(pdf_bytes).split()))
    if not m:
        return None, [f"Vote {vote_id}: show of hands was not recognized"]
    return _show_of_hands_vote(m, attendance, vote_id=vote_id, source_url=source_url)


def parse_bbsk_vote_list_pdf(
    pdf_bytes: bytes, attendance: dict[str, bool], *, vote_id: str, source_url: str
) -> tuple[list[RawVote], list[str]]:
    """Parse a list of all votes of a session taken by show of hands."""
    matches = list(_VOTE_LIST_RE.finditer(" ".join(_pdf_text(pdf_bytes).split())))
    if not matches:
        return [], [f"Vote {vote_id}: list of votes was not recognized"]
    parsed = [
        _show_of_hands_vote(m, attendance, vote_id=f"{vote_id}-{m[1]}", source_url=source_url)
        for m in matches
    ]
    return [vote for vote, _ in parsed if vote], [w for _, warnings in parsed for w in warnings]


def _show_of_hands_vote(
    m: re.Match[str], attendance: dict[str, bool], *, vote_id: str, source_url: str
) -> tuple[RawVote | None, list[str]]:
    """Build a vote from its number, title and the present, for, against and abstained totals.

    Ballots of councilors are known only if everybody on the attendance list was in the room and
    voted for. Any other result is reported and left out.
    """
    present, za, proti, zdrzalo = (int(m[i]) for i in range(3, 7))
    if (za, proti, zdrzalo) != (present, 0, 0) or present != sum(attendance.values()):
        return None, [
            f"Vote {vote_id}: show of hands without ballots of councilors ({za} for, {proti} "
            f"against, {zdrzalo} abstained, {present} present, "
            f"{sum(attendance.values())} on the attendance list)"
        ]
    return (
        RawVote(
            vote_id=vote_id,
            vote_number=int(m[1]),
            title=m[2],
            result=None,
            source_url=source_url,
            records=[
                CouncilorVote(name, "ZA", "Za")
                if was_present
                else CouncilorVote(name, "NEPRITOMNY", "Neprítomný")
                for name, was_present in attendance.items()
            ],
        ),
        [],
    )


class BbskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Banskobystrického samosprávneho kraja (bbsk.sk)."""

    parser_version = 4

    def __init__(self, *args, max_vote_workers: int = 4, **kwargs) -> None:
        super().__init__(*args, timeout=45.0, **kwargs)
        self.max_vote_workers = max_vote_workers
        self._session_meta: dict[str, dict[str, str]] = {}

    def _get_with_retry(self, client: httpx.Client, url: str) -> httpx.Response:
        last_exc: Exception | None = None
        for _attempt in range(3):
            try:
                resp = client.get(url)
                resp.raise_for_status()
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        self._session_meta.clear()

        for term_id, page_url in BBSK_TERM_PAGES:
            resp = self._get_with_retry(client, page_url)
            for item in parse_bbsk_sessions_js(resp.text):
                href = item["href"]
                full_url = urljoin(BBSK_HOST, href)
                slug_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", href.strip("/")).strip("-")
                if not slug_id or slug_id in seen:
                    continue
                seen.add(slug_id)
                snum = item["number"]
                sdate = parse_bbsk_date(item["date_raw"])
                title = (
                    f"{snum}. zasadnutie Zastupiteľstva BBSK"
                    if snum
                    else f"Zasadnutie Zastupiteľstva BBSK ({slug_id})"
                )
                self._session_meta[slug_id] = {
                    "term_id": term_id,
                    "session_number": snum,
                }
                stubs.append(
                    SessionStub(
                        session_id=slug_id,
                        title=title,
                        session_date=sdate,
                        source_url=full_url,
                    )
                )

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "2022-2026"
        snum = meta.get("session_number") or None

        resp = self._get_with_retry(client, stub.source_url)
        soup = BeautifulSoup(resp.text, "html.parser")

        vote_pdf_urls: list[str] = []
        seen_pdfs: set[str] = set()
        minutes_url: str | None = None
        attendance_url: str | None = None
        listed_numbers: set[int] = set()

        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            low = href.casefold()
            if not low.endswith(".pdf"):
                continue
            full_u = urljoin(BBSK_HOST, href)
            if "hlasovani" in low:
                if label := _VOTE_LABEL_RE.search(a.get_text()):
                    listed_numbers.add(int(label[1]))
                if full_u not in seen_pdfs:
                    seen_pdfs.add(full_u)
                    vote_pdf_urls.append(full_u)
            elif not minutes_url and "zapisnica" in low:
                minutes_url = full_u
            elif not attendance_url and "dochadzka" in low:
                attendance_url = full_u

        def _download_pdf(u: str) -> tuple[str, bytes | None, str | None]:
            try:
                r = self._get_with_retry(client, u)
                return u, r.content, None
            except Exception as exc:
                return u, None, str(exc)

        downloaded: list[tuple[str, bytes | None, str | None]] = []
        if vote_pdf_urls:
            with ThreadPoolExecutor(max_workers=self.max_vote_workers) as pool:
                downloaded = list(pool.map(_download_pdf, vote_pdf_urls))

        votes: list[RawVote] = []
        warnings: list[str] = []
        attendance: dict[str, bool] | None = None
        vote_id_prefix = f"{self.jurisdiction.slug}-{stub.session_id}"
        for idx, (vurl, content, err) in enumerate(downloaded, start=1):
            vid = f"{vote_id_prefix}-{idx}"
            if err or not content:
                warnings.append(f"Vote {vid}: download failed ({err})")
                continue
            try:
                is_list = is_bbsk_vote_list(content)
                if is_list or is_bbsk_show_of_hands(content):
                    if attendance is None:
                        listing = _download_pdf(attendance_url)[1] if attendance_url else None
                        attendance = parse_bbsk_attendance_pdf(listing) if listing else {}
                    if is_list:
                        listed, vwarn = parse_bbsk_vote_list_pdf(
                            content, attendance, vote_id=vid, source_url=vurl
                        )
                        votes.extend(listed)
                        warnings.extend(vwarn)
                        continue
                    rv, vwarn = parse_bbsk_show_of_hands_pdf(
                        content, attendance, vote_id=vid, source_url=vurl
                    )
                else:
                    rv, vwarn = parse_bbsk_vote_pdf(
                        content,
                        vote_id=vid,
                        vote_number=idx,
                        source_url=vurl,
                    )
                warnings.extend(vwarn)
                if rv is not None:
                    votes.append(rv)
            except Exception as exc:
                warnings.append(f"Vote {vid}: parse error ({exc})")

        # The link of a listed vote may be broken or lead to another vote, although its document is
        # published. Files are named by vote number, so it can be found by its name. A number that
        # the page does not list is only reported: the council may have left out an invalid vote.
        sibling_url = next((v.source_url for v in votes if _VOTE_FILE_RE.search(v.source_url)), "")
        if sibling_url:
            numbers = {v.vote_number for v in votes}
            for number in sorted((listed_numbers | set(range(1, max(numbers)))) - numbers):
                if number not in listed_numbers:
                    warnings.append(f"{stub.source_url}: vote {number} is not listed")
                    continue
                vote = None
                for name in dict.fromkeys((str(number), f"{number:02d}")):
                    vurl = _VOTE_FILE_RE.sub(rf"\g<1>{name}.pdf", sibling_url)
                    content = _download_pdf(vurl)[1]
                    if content:
                        # Number 0 stays if the document does not print any
                        vote, _ = parse_bbsk_vote_pdf(
                            content,
                            vote_id=f"{vote_id_prefix}-unlinked-{number}",
                            vote_number=0,
                            source_url=vurl,
                        )
                        break
                if vote and vote.vote_number == number:
                    votes.append(vote)
                else:
                    warnings.append(f"{stub.source_url}: vote {number} has no valid document")
            votes.sort(key=lambda v: v.vote_number)

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=snum,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_url,
            resolutions_url=None,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
        )
