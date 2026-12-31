from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import count
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup, Tag

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

BASE_URL = "https://zastupitelstvo.bratislava.sk"
LISTING_URL = f"{BASE_URL}/zasadnutia/"

# Recent terms with structured electronic voting on zastupitelstvo.bratislava.sk
DEFAULT_TERM_IDS: list[tuple[str, str]] = [
    ("358929", "2026-2030"),
    ("297313", "2022-2026"),
    ("212569", "2018-2022"),
]

_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_DATE_SLUG_RE = re.compile(r"zasadnutie-(\d{2})(\d{2})(\d{4})")
_BOD_SLUG_RE = re.compile(r"/bod-([^/]+)/?$", re.I)
_BOD_IN_HEADING_RE = re.compile(r"\bBod:\s*([0-9]+[a-z]?|[a-z])\b", re.I)
_VOTE_NUM_RE = re.compile(r"Hlasovanie\s+číslo\s+(\d+)", re.I)
_HEADING_RESOLUTION_RE = re.compile(r"\bUznesenie:\s*(\S.*)", re.I)
_CLUB_ROLE_SUFFIX_RE = re.compile(
    r"\s*[-–]\s*(?:predseda|predsedníčka|podpredseda|podpredsedníčka|člen|členka)\b.*$",
    re.I,
)

_PANEL_CLASS_STATUS: list[tuple[str, VoteStatus, str]] = [
    ("hlasovanie-za", "ZA", "Za"),
    ("hlasovanie-proti", "PROTI", "Proti"),
    ("hlasovanie-zdrzali", "ZDRZAL_SA", "Zdržal sa"),
    ("hlasovanie-nehlasovali", "NEHLASOVAL", "Nehlasoval"),
    ("hlasovanie-nepritomni", "NEPRITOMNY", "Neprítomný"),
]


def parse_ba_date(text: str, url: str = "") -> str | None:
    m = _DATE_DOT_RE.search(text)
    if m:
        d, mo, y = (int(g) for g in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m2 = _DATE_SLUG_RE.search(url)
    if m2:
        d, mo, y = (int(g) for g in m2.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def _session_slug_id(url: str) -> str:
    path = urlparse(url).path.strip("/")
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", path).strip("-") or "session"


def _with_query_params(url: str, extra: dict[str, str]) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    for k, v in extra.items():
        qs[k] = [v]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def parse_listing_page(html_text: str) -> list[tuple[SessionStub, str | None]]:
    """Parse Bratislava /zasadnutia/ table into SessionStubs (with optional session number)."""
    soup = BeautifulSoup(html_text, "lxml")
    stubs: list[tuple[SessionStub, str | None]] = []
    seen_urls: set[str] = set()

    for row in soup.select("tr"):
        links = row.select("a[href*='zasadnutie']")
        if not links:
            continue
        href = urljoin(BASE_URL, str(links[0].get("href", "")))
        if href in seen_urls:
            continue
        seen_urls.add(href)

        row_text = " ".join(row.get_text(" ", strip=True).split())
        sdate = parse_ba_date(row_text, href)
        cells = [" ".join(td.get_text(" ", strip=True).split()) for td in row.select("td")]
        session_num = cells[-1] if cells and cells[-1].isdigit() else None
        title = (
            f"{session_num}. zasadnutie Mestského zastupiteľstva hl. m. SR Bratislavy"
            if session_num
            else "Zasadnutie Mestského zastupiteľstva hl. m. SR Bratislavy"
        )
        stubs.append(
            (
                SessionStub(
                    session_id=_session_slug_id(href),
                    title=title,
                    session_date=sdate,
                    source_url=href,
                ),
                session_num,
            )
        )

    return stubs


def _material_url(item: Tag) -> str | None:
    """Return the PDF of an agenda item, which the portal lists first among its materials.

    Appendices have a group of their own, only extracts from committee minutes ("výpis") may
    come before the material.
    """
    for group in item.select(".item-box"):
        heading = group.select_one(".item-grp-title")
        if not heading or heading.get_text(strip=True) != "Materiály":
            continue
        for a in group.select("a[href$='.pdf']"):
            if not a.get_text(strip=True).casefold().startswith(("výpis", "vypis")):
                return urljoin(BASE_URL, str(a["href"]))
    return None


def parse_session_overview(
    html_text: str,
) -> tuple[str | None, str | None, dict[str, tuple[str, str | None]]]:
    """Extract Hlasovania URL, Zápisnica PDF URL, and bod_code -> (agenda_title, material_url)."""
    soup = BeautifulSoup(html_text, "lxml")

    hlasovania_url: str | None = None
    minutes_url: str | None = None
    bod_map: dict[str, tuple[str, str | None]] = {}

    for a in soup.select("a[href]"):
        href = str(a.get("href", ""))
        txt = " ".join(a.get_text(" ", strip=True).split())
        if txt == "Hlasovania" and "rokovanie_tab_" in href:
            hlasovania_url = urljoin(BASE_URL, href)
        elif not minutes_url and href.lower().endswith(".pdf") and "zápisnic" in txt.casefold():
            minutes_url = urljoin(BASE_URL, href)

    # Map agenda items (bod-1/, bod-1b/, ...) and their material PDFs
    for a in soup.select("a[href*='/bod-']"):
        href = str(a.get("href", ""))
        if "?" in href or "#" in href:
            continue
        m = _BOD_SLUG_RE.search(urlparse(href).path)
        if not m:
            continue
        code = m.group(1).casefold()
        title = " ".join(a.get_text(" ", strip=True).split())
        if not title or code in bod_map:
            continue

        item = a.find_parent("li")
        mat_url = _material_url(item) if item else None
        bod_map[code] = (f"Bod {m.group(1)}: {title}", mat_url)

    return hlasovania_url, minutes_url, bod_map


def parse_votes_page(
    html_text: str,
    *,
    session_id: str,
    page_url: str,
    bod_map: dict[str, tuple[str, str | None]],
    jurisdiction_slug: str = "bratislava",
) -> tuple[list[RawVote], int]:
    """Parse one page of Bratislava's Hlasovania tab. Returns (votes, last page).

    The portal counts pages from 0, so a session on a single page has the last page 0.
    """
    soup = BeautifulSoup(html_text, "lxml")
    votes: list[RawVote] = []

    for panel in soup.select("div.panel.panel-window.hlasovania"):
        heading = panel.select_one(".panel-heading")
        if not isinstance(heading, Tag):
            continue
        heading_id = str(heading.get("id") or "")
        heading_text = " ".join(heading.get_text(" ", strip=True).split())

        m_vnum = _VOTE_NUM_RE.search(heading_text)
        vote_num = int(m_vnum.group(1)) if m_vnum else (len(votes) + 1)
        vid_suffix = heading_id.replace("hlasovanie-", "") if heading_id else str(vote_num)
        vote_id = f"{jurisdiction_slug}-{session_id}-{vid_suffix}"

        # "Hlasovanie číslo 5 Bod: 1 Uznesenie: Uznesenie 5/2026 Poznámka: ...", each part optional
        fields, _, note = heading_text.partition("Poznámka:")

        agenda_item: str | None = None
        material_url: str | None = None
        m_bod = _BOD_IN_HEADING_RE.search(fields)
        if m_bod:
            bod_code = m_bod.group(1).casefold()
            if bod_code in bod_map:
                agenda_item, material_url = bod_map[bod_code]

        if note.strip():
            vote_title = note.strip()
        elif m_resolution := _HEADING_RESOLUTION_RE.search(fields):
            vote_title = m_resolution.group(1).strip()
        else:
            # The site shows the agenda item for this word, and explains a bare number
            vote_title = "Hlasovanie" if agenda_item else str(vote_num)

        records: list[CouncilorVote] = []
        for cls_name, status_code, raw_label in _PANEL_CLASS_STATUS:
            sub = panel.select_one(f"div.{cls_name}")
            if not isinstance(sub, Tag):
                continue
            for li in sub.select("ul.poslanci > li"):
                name = " ".join(li.get_text(" ", strip=True).split())
                if not name:
                    continue
                records.append(
                    CouncilorVote(
                        councilor_name=name,
                        status=status_code,
                        raw_status=raw_label,
                    )
                )

        if not records:
            continue

        anchor = f"#{heading_id}" if heading_id else ""
        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=vote_num,
                title=vote_title,
                result=None,
                source_url=f"{page_url}{anchor}",
                agenda_item=agenda_item,
                material_url=material_url,
                records=records,
            )
        )

    max_page = 0
    for a in soup.select(".pagination a[href], .pager a[href]"):
        href = str(a.get("href", ""))
        qs = parse_qs(urlparse(href).query)
        for pval in qs.get("page", []):
            if pval.isdigit():
                max_page = max(max_page, int(pval))

    return votes, max_page


def parse_councilor_profile(
    html_text: str,
    profile_url: str,
    *,
    fallback_name: str | None = None,
) -> CouncilorMeta | None:
    """Extract the name and the club of a councilor, None for those without a club."""
    soup = BeautifulSoup(html_text, "lxml")
    name = (fallback_name or "").strip()
    if not name:
        for h in soup.select("h1, h2"):
            txt = " ".join(h.get_text(" ", strip=True).split())
            if txt and "zastupitelstvo.eu" not in txt.casefold():
                name = txt
                break
    if not name:
        return None

    full_text = " ".join(soup.get_text(" ", strip=True).split())
    group: str | None = None

    m_club = re.search(
        r"Poslanecký klub:\s*(.+?)"
        r"(?:\s+Informácie|\s+Hlasovania|\s+E-mail:|\s+Telefón:|\s+Volebný obvod:|$)",
        full_text,
    )
    if m_club:
        club = _CLUB_ROLE_SUFFIX_RE.sub("", m_club.group(1)).strip(" -–,;")
        if club and club.casefold() != "bez klubu":
            group = club

    cid = _session_slug_id(profile_url)
    return CouncilorMeta(
        councilor_id=cid,
        full_name=name,
        group=group,
        email=None,
        term_id="2026-2030",
        source_url=profile_url,
    )


class BratislavaScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo hl. m. SR Bratislavy (zastupitelstvo.bratislava.sk)."""

    parser_version = 3

    def __init__(self, *args, max_workers: int = 6, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.max_workers = max_workers
        self._session_meta: dict[str, dict[str, str | None]] = {}

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        resp = client.get(BASE_URL + "/")
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for a in soup.select("ul.poslanci-list a[href]"):
            u = urljoin(BASE_URL, str(a["href"]))
            if u not in seen:
                seen.add(u)
                label = " ".join(a.get_text(" ", strip=True).split())
                entries.append((u, label))

        def _fetch_one(item: tuple[str, str]) -> CouncilorMeta | None:
            u, label = item
            r = client.get(u)
            r.raise_for_status()
            return parse_councilor_profile(r.text, u, fallback_name=label)

        councilors: list[CouncilorMeta] = []
        if entries:
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                for meta in pool.map(_fetch_one, entries):
                    if meta:
                        councilors.append(meta)
        return councilors

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()

        for vol_obd_id, term_label in DEFAULT_TERM_IDS:
            # The portal lists 20 sessions per page and counts the pages from 0.
            for page in count():
                resp = client.get(
                    LISTING_URL, params={"organTab": "0", "volObd": vol_obd_id, "page": page}
                )
                resp.raise_for_status()
                new = [x for x in parse_listing_page(resp.text) if x[0].session_id not in seen]
                if not new:
                    break
                for stub, snum in new:
                    seen.add(stub.session_id)
                    self._session_meta[stub.session_id] = {
                        "term_id": term_label,
                        "session_number": snum,
                    }
                    stubs.append(stub)

        return sorted(
            stubs,
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = str(meta.get("term_id") or "unknown")
        session_num = meta.get("session_number")

        ov_resp = client.get(stub.source_url)
        ov_resp.raise_for_status()
        hlasovania_url, minutes_url, bod_map = parse_session_overview(ov_resp.text)

        all_votes: list[RawVote] = []
        seen_vote_ids: set[str] = set()

        if hlasovania_url:
            p1_resp = client.get(hlasovania_url)
            p1_resp.raise_for_status()
            p1_votes, max_page = parse_votes_page(
                p1_resp.text,
                session_id=stub.session_id,
                page_url=hlasovania_url,
                bod_map=bod_map,
                jurisdiction_slug=self.jurisdiction.slug,
            )
            for v in p1_votes:
                if v.vote_id not in seen_vote_ids:
                    seen_vote_ids.add(v.vote_id)
                    all_votes.append(v)

            # Session cookie now holds rokovanie_tab_*=2; fetch ?page=N without tab param
            # to avoid a 302 redirect that drops ?page=N.
            base_session_url = stub.source_url.split("?")[0]
            page = 1
            while page <= max_page:
                r = client.get(_with_query_params(base_session_url, {"page": str(page)}))
                r.raise_for_status()
                page_votes, last_page = parse_votes_page(
                    r.text,
                    session_id=stub.session_id,
                    page_url=hlasovania_url,
                    bod_map=bod_map,
                    jurisdiction_slug=self.jurisdiction.slug,
                )
                for v in page_votes:
                    if v.vote_id not in seen_vote_ids:
                        seen_vote_ids.add(v.vote_id)
                        all_votes.append(v)
                max_page = max(max_page, last_page)
                page += 1

        all_votes.sort(key=lambda v: v.vote_number)

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=session_num,
            session_date=stub.session_date,
            title=stub.title,
            source_url=hlasovania_url or stub.source_url,
            minutes_url=minutes_url,
            resolutions_url=None,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=all_votes,
            warnings=[],
        )
