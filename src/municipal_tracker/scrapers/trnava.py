from __future__ import annotations

import logging
import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

BASE_URL = "https://www.trnava.sk"
LISTING_URL = f"{BASE_URL}/zasadnutia/msz"
COUNCILORS_URL = f"{BASE_URL}/stranka/mestske-zastupitelstvo"

_DATE_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_SESSION_ID_RE = re.compile(r"/zasadnutie/(\d+)")
_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.\s*(riadne|mimoriadne|ustanovuj)", re.I)
_VOTE_ID_RE = re.compile(r"accordion-hlasovanie-body-(\d+)")

_STATUS_CLASS_MAP: dict[str, VoteStatus] = {
    "status-aye": "ZA",
    "status-no": "PROTI",
    "status-abstained": "ZDRZAL_SA",
    "status-not": "NEHLASOVAL",
    "status-missing": "NEPRITOMNY",
}

_STATUS_TEXT_MAP: dict[str, VoteStatus] = {
    "za": "ZA",
    "proti": "PROTI",
    "zdrzal(a) sa": "ZDRZAL_SA",
    "zdrzal sa": "ZDRZAL_SA",
    "zdrzala sa": "ZDRZAL_SA",
    "nehlasoval(a)": "NEHLASOVAL",
    "nehlasoval": "NEHLASOVAL",
    "nehlasovala": "NEHLASOVAL",
    "chybal(a)": "NEPRITOMNY",
    "chybal": "NEPRITOMNY",
    "chybala": "NEPRITOMNY",
    "nepritomny": "NEPRITOMNY",
    "nepritomna": "NEPRITOMNY",
}


def _strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def parse_sk_date(value: str) -> str | None:
    match = _DATE_RE.search(value)
    if not match:
        return None
    day, month, year = (int(g) for g in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}"


def infer_municipal_term(session_date: str | None) -> str:
    """Map an ISO date to a Slovak 4-year municipal electoral term."""
    if not session_date:
        return "unknown"
    if session_date >= "2026-11-15":
        return "2026-2030"
    if session_date >= "2022-11-15":
        return "2022-2026"
    if session_date >= "2018-11-15":
        return "2018-2022"
    if session_date >= "2014-11-15":
        return "2014-2018"
    if session_date >= "2010-11-15":
        return "2010-2014"
    return "older"


def _normalize_status(classes: list[str], raw_text: str) -> VoteStatus | None:
    for cls in classes:
        if cls in _STATUS_CLASS_MAP:
            return _STATUS_CLASS_MAP[cls]
    cleaned = _strip_diacritics(raw_text).strip().strip("[]").casefold()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return _STATUS_TEXT_MAP.get(cleaned)


def parse_listing_page(html_text: str) -> tuple[list[SessionStub], list[str]]:
    """Parse a Trnava MsZ listing page into SessionStubs and pagination URLs."""
    soup = BeautifulSoup(html_text, "lxml")
    stubs: list[SessionStub] = []
    seen_ids: set[str] = set()

    for row in soup.select("tr"):
        link = row.find("a", href=_SESSION_ID_RE)
        if not link:
            continue
        href = str(link.get("href", ""))
        m = _SESSION_ID_RE.search(href)
        if not m:
            continue
        session_id = m.group(1)
        if session_id in seen_ids:
            continue
        seen_ids.add(session_id)

        title = " ".join(link.get_text(" ", strip=True).split())
        row_text = " ".join(row.get_text(" ", strip=True).split())
        session_date = parse_sk_date(row_text)
        stubs.append(
            SessionStub(
                session_id=session_id,
                title=title,
                session_date=session_date,
                source_url=urljoin(BASE_URL, href),
            )
        )

    next_pages: list[str] = []
    for a in soup.select("a[href*='/zasadnutia/msz?page=']"):
        href = str(a.get("href", ""))
        m_page = re.search(r"page=(\d+)", href)
        if not m_page:
            continue
        full = f"{LISTING_URL}?page={m_page.group(1)}"
        if full not in next_pages:
            next_pages.append(full)

    return stubs, next_pages


_AGENDA_CODE_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)\b")


def _normalize_agenda_code(text: str | None) -> str | None:
    if not text:
        return None
    m = _AGENDA_CODE_RE.match(text)
    if not m:
        return None
    parts = [str(int(p)) for p in m.group(1).split(".")]
    return ".".join(parts)


def _extract_materials_map(soup: BeautifulSoup) -> dict[str, str]:
    panel = soup.find(id=re.compile(r"--materialy$", re.I))
    if not isinstance(panel, Tag):
        return {}
    mapping: dict[str, str] = {}
    for link in panel.find_all("a", href=True):
        label = " ".join(link.get_text(" ", strip=True).split())
        code = _normalize_agenda_code(label)
        if code and code not in mapping:
            mapping[code] = urljoin(BASE_URL + "/", str(link["href"]).lstrip("/"))
    return mapping


def _find_agenda_heading(panel: Tag) -> str | None:
    card = panel.parent
    if not isinstance(card, Tag):
        return None
    for sib in card.previous_siblings:
        if isinstance(sib, Tag) and sib.name in {"h2", "h3", "h4"}:
            txt = " ".join(sib.get_text(" ", strip=True).split())
            if txt:
                return txt
    return None


def _extract_first_download_url(soup: BeautifulSoup, tab_pattern: str) -> str | None:
    panel = soup.find(id=re.compile(rf"--{tab_pattern}$", re.I))
    if not isinstance(panel, Tag):
        return None
    link = panel.find("a", href=True)
    if not link:
        return None
    return urljoin(BASE_URL + "/", str(link["href"]).lstrip("/"))


def _extract_video_url(soup: BeautifulSoup) -> str | None:
    panel = soup.find(id=re.compile(r"--video$", re.I))
    if not isinstance(panel, Tag):
        return None
    iframe = panel.find("iframe", src=True)
    if iframe:
        return str(iframe["src"])
    link = panel.find("a", href=True)
    if link:
        return str(link["href"])
    return None


def parse_session_page(
    html_text: str,
    stub: SessionStub,
    *,
    jurisdiction_slug: str = "trnava",
    fetched_at_utc: str | None = None,
) -> RawSession:
    """Parse a Trnava MsZ session detail page into a unified RawSession."""
    soup = BeautifulSoup(html_text, "lxml")
    warnings: list[str] = []

    h1 = soup.select_one("#skiplink-content h1") or soup.find("h1")
    title = " ".join(h1.get_text(" ", strip=True).split()) if h1 else stub.title
    if not title or title == "Oficiálne stránky mesta Trnava":
        title = stub.title

    session_number: str | None = None
    m_num = _SESSION_NUM_RE.match(title)
    if m_num:
        session_number = m_num.group(1)

    materials_by_code = _extract_materials_map(soup)
    votes: list[RawVote] = []
    vote_panels = soup.find_all(id=_VOTE_ID_RE)
    for idx, panel in enumerate(vote_panels, start=1):
        panel_id = str(panel.get("id", ""))
        m_vid = _VOTE_ID_RE.search(panel_id)
        vid_num = m_vid.group(1) if m_vid else str(idx)
        vote_id = f"{jurisdiction_slug}-{stub.session_id}-{vid_num}"

        # Heading sits inside sibling header or referenced by aria-labelledby
        heading_id = panel.get("aria-labelledby")
        heading_el = soup.find(id=str(heading_id)) if heading_id else None
        vote_title = (
            " ".join(heading_el.get_text(" ", strip=True).split())
            if isinstance(heading_el, Tag)
            else f"Hlasovanie #{idx}"
        )
        agenda_item = _find_agenda_heading(panel)
        agenda_code = _normalize_agenda_code(agenda_item)
        material_url = materials_by_code.get(agenda_code) if agenda_code else None

        records: list[CouncilorVote] = []
        for entry in panel.select(".row > div"):
            name_el = entry.select_one(".name")
            vote_el = entry.select_one(".vote")
            if not name_el or not vote_el:
                continue
            name = " ".join(name_el.get_text(" ", strip=True).split())
            raw_vote_text = " ".join(vote_el.get_text(" ", strip=True).split())
            icon = entry.select_one("i.status")
            classes = list(icon.get("class", [])) if isinstance(icon, Tag) else []
            status = _normalize_status(classes, raw_vote_text)
            if status is None:
                warnings.append(
                    f"Vote {vote_id}: unrecognized status '{raw_vote_text}' for '{name}'"
                )
                continue
            records.append(
                CouncilorVote(
                    councilor_name=name,
                    status=status,
                    raw_status=raw_vote_text,
                )
            )

        if not records:
            warnings.append(f"Vote {vote_id} ('{vote_title}') had 0 parsed councilor records")
            continue

        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=idx,
                title=vote_title,
                result=None,
                source_url=f"{stub.source_url}#{panel_id}",
                agenda_item=agenda_item,
                material_url=material_url,
                records=records,
            )
        )

    return RawSession(
        jurisdiction_slug=jurisdiction_slug,
        session_id=stub.session_id,
        term_id=infer_municipal_term(stub.session_date),
        session_number=session_number,
        session_date=stub.session_date,
        title=title,
        source_url=stub.source_url,
        minutes_url=_extract_first_download_url(soup, r"zapi?snica"),
        resolutions_url=_extract_first_download_url(soup, r"uznesenia"),
        video_url=_extract_video_url(soup),
        fetched_at_utc=fetched_at_utc or datetime.now(UTC).isoformat(),
        votes=votes,
        warnings=warnings,
    )


def parse_councilors_page(html_text: str, *, term_id: str) -> list[CouncilorMeta]:
    """Parse current Trnava councilors and their electoral districts (volebné obvody)."""
    soup = BeautifulSoup(html_text, "lxml")
    content = soup.select_one("#skiplink-content") or soup
    councilors: list[CouncilorMeta] = []
    seen: set[str] = set()
    current_district: str | None = None

    for el in content.find_all(["h2", "h3", "h4", "p", "li", "strong"]):
        text = " ".join(el.get_text(" ", strip=True).split())
        if re.match(r"^Volebný obvod č\.\s*\d+", text, re.I):
            # Keep compact label e.g. "Obvod č. 1: Trnava – stred"
            short = re.sub(r"\s*\([^)]*\)", "", text).strip()
            current_district = short
            continue

        if current_district and el.name in {"p", "li"}:
            for mail_a in el.select("a[href^='mailto:']"):
                email = str(mail_a.get("href", "")).replace("mailto:", "").strip()
                if not email.endswith("@trnava.sk"):
                    continue
                # Extract name immediately preceding the email link
                prev_text = ""
                for sib in mail_a.previous_siblings:
                    if isinstance(sib, Tag) and sib.name == "br":
                        break
                    if isinstance(sib, Tag) and sib.name == "a":
                        break
                    prev_text = (
                        sib.get_text(" ") if isinstance(sib, Tag) else str(sib)
                    ) + prev_text
                name = re.sub(r"[,:\-\s]+$", "", " ".join(prev_text.split())).strip()
                if not name or len(name) < 4:
                    continue
                key = _strip_diacritics(name).casefold()
                if key in seen:
                    continue
                seen.add(key)
                councilor_id = re.sub(r"[^a-z0-9]+", "-", key).strip("-")
                councilors.append(
                    CouncilorMeta(
                        councilor_id=councilor_id,
                        full_name=name,
                        group=current_district,
                        email=email,
                        term_id=term_id,
                        source_url=COUNCILORS_URL,
                    )
                )

    return councilors


class TrnavaScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo mesta Trnava (trnava.sk/zasadnutia/msz)."""

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        visited: set[str] = set()
        queue: list[str] = [LISTING_URL]
        stubs_by_id: dict[str, SessionStub] = {}

        while queue:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            resp = client.get(url)
            resp.raise_for_status()
            stubs, next_pages = parse_listing_page(resp.text)
            for s in stubs:
                stubs_by_id.setdefault(s.session_id, s)
            for nxt in next_pages:
                if nxt not in visited:
                    queue.append(nxt)

        # Sort newest first
        return sorted(
            stubs_by_id.values(),
            key=lambda s: (s.session_date or "", int(s.session_id)),
            reverse=True,
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        return parse_session_page(
            resp.text,
            stub,
            jurisdiction_slug=self.jurisdiction.slug,
        )

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        resp = client.get(COUNCILORS_URL)
        resp.raise_for_status()
        today = datetime.now(UTC).date().isoformat()
        return parse_councilors_page(resp.text, term_id=infer_municipal_term(today))
