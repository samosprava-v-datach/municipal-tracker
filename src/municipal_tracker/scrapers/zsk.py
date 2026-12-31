from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub
from .pdf_voting import backfill_absent_councilors, parse_vote_table_pdf

logger = logging.getLogger(__name__)

ZSK_HOST = "https://www.zilinskazupa.sk"
ZSK_TERM_PAGES: tuple[tuple[str, str], ...] = (
    (
        "2026-2030",
        f"{ZSK_HOST}/samosprava/zastupitelstvo-zsk/hlasovania-7-volebne-obdobie/",
    ),
    (
        "2022-2026",
        f"{ZSK_HOST}/samosprava/zastupitelstvo-zsk/zasadnutie-zastupitelstva-zsk/zasadnutia-zastupitelstva-zsk-6-volebne-obdobie-2022-2026/hlasovania/",
    ),
)

_DATE_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_SESS_NUM_RE = re.compile(r"zasadnut[íi]\s*č\.\s*(\d+)", re.I)
_HELD_ON_RE = re.compile(r"Konaného dňa\s+(\d{1,2}\.\s*\d{1,2}\.\s*\d{4})", re.I)

_VOTE_MAP: dict[str, tuple[VoteStatus, str]] = {
    "za": ("ZA", "Za"),
    "aye": ("ZA", "Za"),
    "proti": ("PROTI", "Proti"),
    "no": ("PROTI", "Proti"),
    "zdržal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "zdrzal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "abstained": ("ZDRZAL_SA", "Zdržal sa"),
    "nehlasoval": ("NEHLASOVAL", "Nehlasoval"),
    "not_voting": ("NEHLASOVAL", "Nehlasoval"),
    "neprítomný": ("NEPRITOMNY", "Neprítomný"),
    "nepritomny": ("NEPRITOMNY", "Neprítomný"),
    "missing": ("NEPRITOMNY", "Neprítomný"),
}


def normalize_zsk_vote(raw: str | None) -> tuple[VoteStatus | None, str]:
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


def parse_zsk_date(text: str) -> str | None:
    m = _DATE_RE.search(text)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_zsk_vote_html(
    html: str,
    *,
    vote_id: str,
    vote_number: int,
    source_url: str,
) -> tuple[RawVote | None, dict[str, str], list[str]]:
    """Parse one ŽSK HTML vote report (e.g. 001.html) into RawVote + councilor club map."""
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text(" ", strip=True)

    # Extract title from header lines
    m_head = re.search(
        r"Výsledok hlasovania\s*č\.\s*(\d+)\s*-\s*bod\s*č\.\s*([^\-]+?)\s*-\s*"
        r"(.+?)(?:Zasadnutie\s*č\.|Dňa\s+\d|$)",
        full_text,
        re.I,
    )
    if m_head:
        try:
            vote_number = int(m_head.group(1))
        except ValueError:
            pass
        bod = " ".join(m_head.group(2).split()).rstrip(".")
        desc = " ".join(m_head.group(3).split())
        agenda_item = f"Bod {bod}" if bod else None
        title = desc or f"Hlasovanie č. {vote_number}"
    else:
        agenda_item = None
        title = f"Hlasovanie č. {vote_number}"

    records: list[CouncilorVote] = []
    clubs: dict[str, str] = {}
    warnings: list[str] = []

    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) < 4:
            continue
        if not tds[0].isdigit():
            continue
        # Typical columns: [Riadok, Karta, Meno Priezvisko, Strana, Hlasoval(a)]
        # Sometimes Title+First+Last are split across cells or combined
        vote_cell = tds[-1]
        status, raw_label = normalize_zsk_vote(vote_cell)
        if status is None:
            continue
        if len(tds) >= 5:
            # Check if name is split into 2 cells (6+ cols) or 1 cell (5 cols)
            if len(tds) == 5:
                name = " ".join(tds[2].split())
                club = " ".join(tds[3].split())
            else:
                name = " ".join(" ".join(tds[2:-2]).split())
                club = " ".join(tds[-2].split())
        else:
            name = " ".join(tds[2].split())
            club = ""

        if not name:
            continue
        if club:
            clubs[name] = club
        records.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw_label))

    if not records:
        return None, clubs, [f"Vote {vote_id}: 0 parsed records"]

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
        clubs,
        warnings,
    )


def parse_zsk_vote_xml(
    xml_text: str,
    *,
    vote_id: str,
    vote_number: int,
    source_url: str,
) -> tuple[RawVote | None, dict[str, str], list[str]]:
    """Parse one ŽSK XML vote report (e.g. 001.xml) into RawVote + councilor club map."""
    try:
        root = ET.fromstring(xml_text.lstrip("\ufeff").strip())
    except ET.ParseError as exc:
        return None, {}, [f"Vote {vote_id}: XML parse error {exc}"]

    if root.attrib.get("number") and root.attrib["number"].isdigit():
        vote_number = int(root.attrib["number"])

    topic_el = root.find("Topic")
    topic_num = (
        (topic_el.attrib.get("number") or "").strip().rstrip(".") if topic_el is not None else ""
    )
    topic_text = " ".join((topic_el.text or "").split()) if topic_el is not None else ""
    comment_el = root.find("Comment")
    comment_text = " ".join((comment_el.text or "").split()) if comment_el is not None else ""

    agenda_item = f"Bod {topic_num}" if topic_num else None
    if topic_text and comment_text and comment_text.casefold() not in topic_text.casefold():
        title = f"{topic_text} — {comment_text}"
    else:
        title = topic_text or comment_text or f"Hlasovanie č. {vote_number}"

    records: list[CouncilorVote] = []
    clubs: dict[str, str] = {}
    warnings: list[str] = []

    for dep in root.findall("Deputy"):
        fn = " ".join((dep.attrib.get("first_name") or "").split())
        ln = " ".join((dep.attrib.get("name") or "").split())
        full_name = " ".join(p for p in (fn, ln) if p)
        if not full_name:
            continue
        status, raw_label = normalize_zsk_vote(dep.attrib.get("vote"))
        if status is None:
            warnings.append(f"Vote {vote_id}: unrecognized vote '{raw_label}' for '{full_name}'")
            continue
        party = " ".join((dep.attrib.get("party") or "").split())
        if party and party != ".":  # a dot stands for no club
            clubs[full_name] = party
        records.append(CouncilorVote(councilor_name=full_name, status=status, raw_status=raw_label))

    if not records:
        return None, clubs, [f"Vote {vote_id}: 0 parsed XML records"]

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
        clubs,
        warnings,
    )


class ZskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Žilinského samosprávneho kraja (zilinskazupa.sk)."""

    parser_version = 4

    def __init__(self, *args, max_vote_workers: int = 8, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.max_vote_workers = max_vote_workers
        self._session_meta: dict[str, dict[str, str]] = {}
        self._discovered_clubs: dict[tuple[str, str], str | None] = {}

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        self._session_meta.clear()

        for term_id, page_url in ZSK_TERM_PAGES:
            resp = client.get(page_url)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            main = soup.find("main") or soup
            for a in main.find_all("a", href=True):
                href = str(a["href"]).strip()
                if "fullindex.html" not in href.casefold():
                    continue
                full_url = urljoin(page_url, href)
                text = " ".join(a.get_text(" ", strip=True).split())
                sdate = parse_zsk_date(text)
                m_num = _SESS_NUM_RE.search(text)
                snum = m_num.group(1) if m_num else None
                sid = f"{term_id}-{snum or (sdate or len(stubs) + 1)}"
                if sid in seen:
                    continue
                seen.add(sid)
                self._session_meta[sid] = {
                    "term_id": term_id,
                    "session_number": snum or "",
                }
                stubs.append(
                    SessionStub(
                        session_id=sid,
                        title=text or f"Zasadnutie Zastupiteľstva ŽSK ({sid})",
                        session_date=sdate,
                        source_url=full_url,
                    )
                )

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "2022-2026"
        snum = meta.get("session_number") or None

        idx_resp = client.get(stub.source_url)
        idx_resp.raise_for_status()
        soup = BeautifulSoup(idx_resp.text, "html.parser")
        # The voting system prints the real date; the link on the portal is typed by hand.
        held_on = _HELD_ON_RE.search(soup.get_text(" "))
        session_date = (parse_zsk_date(held_on[1]) if held_on else None) or stub.session_date
        vote_urls: list[str] = []
        seen_urls: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if not re.match(r"^\d+\.(?:html?|xml)$", href, re.I):
                continue
            u = urljoin(stub.source_url, href)
            if u not in seen_urls:
                seen_urls.add(u)
                vote_urls.append(u)

        # Session 5/2023 was published as PDFs; the index links them on the retired zask.sk host
        pdf_urls = [
            re.sub(r"^https?://[^/]+", ZSK_HOST, urljoin(stub.source_url, str(a["href"])))
            for a in soup.find_all("a", href=re.compile(r"hlasovanie-\d+\.pdf$", re.I))
        ]

        def _fetch_one(u: str) -> tuple[str, str]:
            r = client.get(u)
            r.raise_for_status()
            return u, r.text

        pages: list[tuple[str, str]] = []
        if vote_urls:
            with ThreadPoolExecutor(max_workers=self.max_vote_workers) as pool:
                pages = list(pool.map(_fetch_one, vote_urls))

        votes: list[RawVote] = []
        warnings: list[str] = []
        session_clubs: dict[str, str | None] = {}
        for idx, (vurl, vtext) in enumerate(pages, start=1):
            vid = f"{self.jurisdiction.slug}-{stub.session_id}-{idx}"
            if vurl.casefold().endswith(".xml") or vtext.lstrip("\ufeff").startswith("<?xml"):
                raw_vote, clubs, vwarn = parse_zsk_vote_xml(
                    vtext,
                    vote_id=vid,
                    vote_number=idx,
                    source_url=vurl,
                )
            else:
                raw_vote, clubs, vwarn = parse_zsk_vote_html(
                    vtext,
                    vote_id=vid,
                    vote_number=idx,
                    source_url=vurl,
                )
            warnings.extend(vwarn)
            if raw_vote is not None:
                votes.append(raw_vote)
                for r in raw_vote.records:
                    session_clubs[r.councilor_name] = clubs.get(r.councilor_name)
        # Session 2/2022 was exported without any clubs, which does not mean that everybody left.
        if any(session_clubs.values()):
            for cname, club in session_clubs.items():
                # Sessions are read from the newest, so the first club found is the current one
                self._discovered_clubs.setdefault((cname, term_id), club)
        pdf_votes: list[RawVote] = []
        for url in dict.fromkeys(pdf_urls):
            resp = client.get(url)
            resp.raise_for_status()
            pdf_votes.extend(
                parse_vote_table_pdf(
                    resp.content,
                    session_id=stub.session_id,
                    voting_pdf_url=url,
                    jurisdiction_slug=self.jurisdiction.slug,
                )
            )
        votes.extend(backfill_absent_councilors(pdf_votes))

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=snum,
            session_date=session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=None,
            resolutions_url=None,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=bool(pdf_votes),
        )

    def collect(
        self,
        *,
        force: bool = False,
        limit: int | None = None,
        skip_future: bool = True,
    ) -> dict[str, int]:
        counts = super().collect(force=force, limit=limit, skip_future=skip_future)
        # Persist clubs discovered directly from voting tables into councilors.json
        if self._discovered_clubs:
            councilors = [
                CouncilorMeta(
                    councilor_id=name,
                    full_name=name,
                    group=club,
                    email=None,
                    term_id=term_id,
                    source_url=f"{ZSK_HOST}/samosprava/zastupitelstvo-zsk/poslanci-zastupitelstva-zsk/",
                )
                for (name, term_id), club in sorted(self._discovered_clubs.items())
            ]
            self._save_councilors(councilors)
        return counts
