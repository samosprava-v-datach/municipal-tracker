from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote
from .base import BaseScraper, SessionStub
from .pdf_voting import (
    add_excused_councilors,
    backfill_absent_councilors,
    find_voting_pdf_urls,
    parse_slovak_voting_pdfs,
)
from .trnava import infer_municipal_term
from .tsk import drop_absences_before_oath

logger = logging.getLogger(__name__)

BASE_URL = "https://trencin.sk"
LISTING_URL = f"{BASE_URL}/samosprava/mestske-zastupitelstvo/zasadnutia-zastupitelstva/"
COUNCILORS_URL = f"{BASE_URL}/samosprava/mestske-zastupitelstvo/poslankyne-a-poslanci-trencina/"

_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
# A row of the attendance list: "HOŠTÁK Peter MBA, PhD." and below it "ospravedlnený".
_EXCUSED_RE = re.compile(
    r"^[ \t]*([^\W\d_]{2,})[ \t]+([^\W\d_]{2,})([^\n]*)\n\s*((?:ne)?ospravedlnen\w+|neprítomn\w+)",
    re.I | re.M,
)
_TITLE_BEFORE_NAME_RE = re.compile(r"\b(?:Mgr|Ing|Bc|[A-Z][A-Za-z]*Dr|doc|prof)\b")
# Councilors who took the oath later in the constituent session, according to its minutes.
_SWORN_IN: dict[str, tuple[str, ...]] = {
    "2026-11-18": ("Mgr. Zuzana Mišáková",),
}
# Ballots of councilors whose surname the voting PDF leaves out. Page 8 of
# https://trencin.sk/wp-content/uploads/2024/01/Hlasovanie-MsZ_2024_01_24.pdf lists 14 not voting,
# one of them only as "Eva". Eva Struhárová is the only Eva and is missing from the other lists.
_WITHOUT_SURNAME: dict[str, CouncilorVote] = {
    "trencin-1217-mestske-zastupitelstvo-datum-2024-01-24-8-8": CouncilorVote(
        "Eva Struhárová", "NEHLASOVAL", "Nehlasovali"
    ),
}


def parse_trencin_listing(html_text: str, *, min_date: str = "2022-11-01") -> list[SessionStub]:
    """Parse Trenčín MsZ session listing links into SessionStubs (default: 2022-present)."""
    soup = BeautifulSoup(html_text, "lxml")
    stubs: list[SessionStub] = []
    seen: set[str] = set()

    for a in soup.select("a[href*='detail-zasadnutia']"):
        href = urljoin(BASE_URL, str(a.get("href", "")))
        qs = parse_qs(urlparse(href).query)
        raw_id = (qs.get("id") or [""])[0].strip()
        if not raw_id or raw_id in seen:
            continue
        title = " ".join(a.get_text(" ", strip=True).split())
        m_date = _ISO_DATE_RE.search(raw_id) or _ISO_DATE_RE.search(title)
        sdate = m_date.group(1) if m_date else None
        if sdate and sdate < min_date:
            continue
        seen.add(raw_id)
        stubs.append(
            SessionStub(
                session_id=raw_id,
                title=title or f"Zasadnutie MsZ Trenčín ({sdate or raw_id})",
                session_date=sdate,
                source_url=href,
            )
        )

    return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)


def parse_trencin_session_links(
    html_text: str,
) -> tuple[list[str], str | None, list[str]]:
    """Extract (voting_pdfs, minutes_pdf_url, resolutions_pdf_urls) from a session detail page."""
    soup = BeautifulSoup(html_text, "lxml")
    voting_pdfs = find_voting_pdf_urls(soup, BASE_URL)
    minutes_pdf: str | None = None
    resolutions_pdfs: list[str] = []

    for a in soup.select("a[href$='.pdf']"):
        href = urljoin(BASE_URL, str(a["href"]))
        label = " ".join(a.get_text(" ", strip=True).split()).casefold()
        low_href = href.casefold()
        if href in voting_pdfs:
            continue
        if not minutes_pdf and (
            "zápisnic" in label or "zapisnic" in label or "zapisnic" in low_href
        ):
            minutes_pdf = href
        # Materials of agenda items ("bod-13-Navrh-na-zmenu-uznesenia") also name resolutions.
        elif low_href.rsplit("/", 1)[-1].startswith("uznesenia") and href not in resolutions_pdfs:
            resolutions_pdfs.append(href)

    return voting_pdfs, minutes_pdf, resolutions_pdfs


def find_attendance_pdf_url(html_text: str) -> str | None:
    """Return the attendance list ("Dochádzka") linked from a session detail page."""
    for a in BeautifulSoup(html_text, "lxml").select("a[href$='.pdf']"):
        href = str(a["href"])
        if href.rsplit("/", 1)[-1].casefold().startswith("dochadzka"):
            return urljoin(BASE_URL, href)
    return None


def parse_excused_councilors(pdf_bytes: bytes) -> list[CouncilorVote]:
    """Return the councilors whom the attendance list states as absent."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc).replace("\xa0", " ")
    # The mayor is listed above this heading.
    text = text.partition("Poslanci MsZ")[2]
    return [
        CouncilorVote(
            councilor_name=" ".join(
                [*(f"{t}." for t in _TITLE_BEFORE_NAME_RE.findall(rest)), first, surname.title()]
            ),
            status="NEPRITOMNY",
            raw_status=status,
        )
        for surname, first, rest, status in _EXCUSED_RE.findall(text)
    ]


def parse_trencin_councilors(html_text: str) -> list[CouncilorMeta]:
    """Extract current Trenčín councilors from poslankyne-a-poslanci-trencina/."""
    soup = BeautifulSoup(html_text, "lxml")
    out: list[CouncilorMeta] = []
    seen: set[str] = set()
    for a in soup.select("a[href^='mailto:']"):
        email = str(a.get("href", "")).replace("mailto:", "").strip()
        if not email.endswith("@trencin.sk"):
            continue
        card = a.find_parent(["div", "article", "li", "tr"])
        if not card:
            continue
        h = card.find(["h2", "h3", "h4", "strong"])
        name = " ".join(h.get_text(" ", strip=True).split()) if h else ""
        if not name or len(name) < 4:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        cid = re.sub(r"[^a-z0-9]+", "-", key).strip("-")
        out.append(
            CouncilorMeta(
                councilor_id=cid,
                full_name=name,
                group=None,
                email=email,
                term_id="2026-2030",
                source_url=COUNCILORS_URL,
            )
        )
    return out


def add_ballots_without_surname(
    votes: list[RawVote], warnings: list[str]
) -> tuple[list[RawVote], list[str]]:
    """Complete the votes in which the PDF does not print the surname of a councilor."""
    for vote in votes:
        ballot = _WITHOUT_SURNAME.get(vote.vote_id)
        reported = [w for w in warnings if w.startswith(f"Vote {vote.vote_id} ")]
        if ballot and reported:
            vote.records.append(ballot)
            warnings = [w for w in warnings if w not in reported]
            # The list is complete now, so whoever is still missing was absent.
            others = {v.vote_id for v in votes} - {vote.vote_id}
            votes = backfill_absent_councilors(votes, skip_vote_ids=others)
    return votes, warnings


class TrencinScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Trenčíne (trencin.sk HTML + voting PDFs)."""

    parser_version = 7

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        resp = client.get(LISTING_URL)
        resp.raise_for_status()
        return parse_trencin_listing(resp.text, min_date="2022-11-01")

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        resp = client.get(COUNCILORS_URL)
        resp.raise_for_status()
        return parse_trencin_councilors(resp.text)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        voting_pdfs, minutes_pdf, resolutions_pdfs = parse_trencin_session_links(resp.text)
        # Some resolutions are in parts or have an extract. The session page lists all files.
        resolutions_url = resolutions_pdfs[0] if resolutions_pdfs else None
        if len(resolutions_pdfs) > 1:
            resolutions_url = stub.source_url

        votes: list[RawVote] = []
        warnings: list[str] = []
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
            votes, warnings = add_ballots_without_surname(votes, warnings)
            drop_absences_before_oath(votes, _SWORN_IN.get(stub.session_date or "", ()))
            attendance_url = find_attendance_pdf_url(resp.text)
            # Those absent from the constituent session have not taken the oath of office yet.
            if attendance_url and "ustanovujúce" not in stub.title.casefold():
                attendance_resp = client.get(attendance_url)
                attendance_resp.raise_for_status()
                votes = add_excused_councilors(
                    votes, parse_excused_councilors(attendance_resp.content)
                )

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_pdf,
            resolutions_url=resolutions_url,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=True,
        )
