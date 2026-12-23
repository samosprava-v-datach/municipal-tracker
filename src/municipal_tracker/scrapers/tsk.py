from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub
from .pdf_voting import backfill_absent_councilors, is_valid_person_name

logger = logging.getLogger(__name__)

TSK_HOST = "https://www.tsk.sk"
TSK_LIST_URL = (
    f"{TSK_HOST}/uradna-tabula/zasadnutia-zastupitelstva-tsk/"
    "zasadnutia-zastupitelstva-tsk.html?page_id=172"
)

_DATE_DMY_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_DATE_DASH_RE = re.compile(r"(\d{2})-(\d{2})-(\d{4})")
_PAGE_ID_RE = re.compile(r"page_id=(\d+)")
_VOTE_NUM_RE = re.compile(r"^Číslo hlasovania:\s*(\d+)", re.I)
_BOD_RE = re.compile(r"^Číslo bodu:\s*(.+)", re.I)

_SECTION_HEADERS: dict[str, tuple[VoteStatus, str]] = {
    "za:": ("ZA", "Za"),
    "proti:": ("PROTI", "Proti"),
    "zdržali sa:": ("ZDRZAL_SA", "Zdržali sa"),
    "zdrzali sa:": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasovali:": ("NEHLASOVAL", "Nehlasovali"),
    "neprítomní:": ("NEPRITOMNY", "Neprítomní"),
    "nepritomni:": ("NEPRITOMNY", "Neprítomní"),
}

_SUMMARY_PREFIXES = (
    "za:",
    "proti:",
    "zdržali sa:",
    "zdrzali sa:",
    "nehlasovali:",
    "neprítomní:",
    "nepritomni:",
    "prítomní:",
    "pritomni:",
)

_FOOTER_PATTERNS = (
    "h.e.r.",
    "a.s.partner",
    "strana ",
    "pozn.",
    "hlasovanie poslancov",
)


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


def parse_tsk_voting_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    jurisdiction_slug: str = "tsk",
) -> tuple[list[RawVote], list[str]]:
    """Parse continuous multi-page TSK voting PDFs where votes flow across page breaks."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")

    # Collect visual items (page_idx, y, x0, x1, text) in reading order
    items: list[tuple[int, float, float, float, str]] = []
    for page_idx, page in enumerate(doc, start=1):
        for blk in page.get_text("dict").get("blocks", []):
            for line in blk.get("lines", []):
                # Split spans on large horizontal gaps (>14pt) so 2 columns never merge
                line_spans = [
                    sp for sp in line.get("spans", []) if str(sp.get("text") or "").strip()
                ]
                if not line_spans:
                    continue
                groups: list[list[dict[str, object]]] = [[line_spans[0]]]
                for sp in line_spans[1:]:
                    prev_x1 = float(groups[-1][-1]["bbox"][2])
                    cur_x0 = float(sp["bbox"][0])
                    if cur_x0 - prev_x1 > 14.0:
                        groups.append([sp])
                    else:
                        groups[-1].append(sp)
                for grp in groups:
                    txt = " ".join(str(sp["text"]).strip() for sp in grp)
                    txt = " ".join(txt.replace("\xa0", " ").split())
                    if not txt:
                        continue
                    x0 = min(float(sp["bbox"][0]) for sp in grp)
                    x1 = max(float(sp["bbox"][2]) for sp in grp)
                    y0 = min(float(sp["bbox"][1]) for sp in grp)
                    items.append((page_idx, y0, x0, x1, txt))

    items.sort(key=lambda it: (it[0], round(it[1] / 6.0), it[2]))

    votes_acc: list[dict[str, object]] = []
    cur: dict[str, object] | None = None
    in_header = False
    in_summary = False
    current_status: VoteStatus | None = None
    current_raw = ""

    for page_idx, y0, x0, _x1, txt in items:
        low = txt.casefold()
        if any(pat in low for pat in _FOOTER_PATTERNS):
            continue

        m_vnum = _VOTE_NUM_RE.match(txt)
        if m_vnum:
            cur = {
                "vote_number": int(m_vnum.group(1)),
                "page": page_idx,
                "agenda_item": None,
                "title_parts": [],
                "result": None,
                "records": [],
                "seen": set(),
            }
            votes_acc.append(cur)
            in_header = True
            in_summary = False
            current_status = None
            continue

        if cur is None:
            continue

        if low.startswith("poslanci zastupiteľstva") or low.startswith("poslanci mestského"):
            in_header = False
            in_summary = True
            current_status = None
            continue

        if in_header:
            m_bod = _BOD_RE.match(txt)
            if m_bod:
                bod = m_bod.group(1).strip()
                cur["agenda_item"] = f"Bod {bod}" if bod and bod[0].isdigit() else (bod or None)
            else:
                cur["title_parts"].append(txt)
            continue

        if "návrh bol schválený" in low:
            cur["result"] = "PRIJATE"
            continue
        if "návrh nebol schválený" in low:
            cur["result"] = "NEPRIJATE"
            continue

        # Summary block has lines like "Za: 36", "Proti: 0", "Prítomní: 37"
        if in_summary:
            if low.startswith(_SUMMARY_PREFIXES) and any(ch.isdigit() for ch in txt):
                if low.startswith(("prítomní:", "pritomni:")):
                    in_summary = False
                continue
            if low in _SECTION_HEADERS:
                in_summary = False
                current_status, current_raw = _SECTION_HEADERS[low]
                continue

        if low in _SECTION_HEADERS:
            current_status, current_raw = _SECTION_HEADERS[low]
            continue

        if current_status is not None:
            # Strip trailing comma + post-nominal degrees (e.g. "MUDr. Zuzana Baková,")
            clean = txt.split(",", 1)[0].strip(" ,;:")
            if is_valid_person_name(clean):
                ckey = clean.casefold()
                if ckey not in cur["seen"]:
                    cur["seen"].add(ckey)
                    cur["records"].append(
                        CouncilorVote(
                            councilor_name=clean,
                            status=current_status,
                            raw_status=current_raw,
                        )
                    )

    votes: list[RawVote] = []
    warnings: list[str] = []
    for idx, acc in enumerate(votes_acc, start=1):
        vnum = int(acc["vote_number"])
        vid = f"{jurisdiction_slug}-{session_id}-{vnum}-{idx}"
        records: list[CouncilorVote] = acc["records"]  # type: ignore[assignment]
        if not records:
            warnings.append(f"Vote {vid} had 0 parsed records")
            continue
        tparts: list[str] = acc["title_parts"]  # type: ignore[assignment]
        vtitle = " ".join(tparts).strip(" -") or f"Hlasovanie č. {vnum}"
        votes.append(
            RawVote(
                vote_id=vid,
                vote_number=vnum,
                title=vtitle,
                result=acc["result"] if isinstance(acc["result"], str) else None,
                source_url=f"{voting_pdf_url}#page={acc['page']}",
                agenda_item=(
                    acc["agenda_item"] if isinstance(acc["agenda_item"], str) else None
                ),
                material_url=None,
                records=records,
            )
        )

    votes = backfill_absent_councilors(votes)
    return votes, warnings


class TskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Trenčianskeho samosprávneho kraja (tsk.sk)."""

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
            votes, warnings = parse_tsk_voting_pdf(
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
        )
