from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import UTC, datetime
from html import unescape
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawSession, RawVote
from ..processing import name_token_key
from .base import BaseScraper, SessionStub
from .pdf_voting import (
    add_excused_councilors,
    find_voting_pdf_urls,
    is_valid_person_name,
    parse_slovak_voting_pdfs,
)
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

WP_API_BASE = "https://zilina.sk/wp-json/wp/v2"
MSZ_CATEGORY_ID = 406

_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")
_ABSENT_HEADING_RE = re.compile(r"(Ospravedlnení|Neprítomní)\s+poslanci\s*:")
# Misspelled names in attendance lists, which would otherwise become another person.
_ATTENDANCE_TYPOS = {"Cibulkap": "Cibulka"}  # 28 September 2026
# Councilors who left the constituent session after the oath, before its votes: session -> names.
# The attendance list has them as present, because they came for the oath. The minutes of
# 22 November 2022 say: "na zasadnutí je prítomných 29 poslancov [...]. Z pracovnej časti
# ustanovujúceho zasadnutia [...] ospravedlnili svoju neúčasť poslanci Durmis a Turčányiová."
# https://zilina.sk/wp-content/uploads/2022/12/Zapisnica-UMZ-22.11.2022-–-v.-r..pdf
_EXCUSED_AFTER_OATH = {"38736": ("MUDr. Peter Durmis", "Mgr. Ing. Soňa Turčányiová")}


def parse_zilina_session_links(html_text: str) -> tuple[list[str], str | None, str | None]:
    """Extract (voting_pdfs, minutes_pdf, resolutions_pdf) from a Žilina MsZ session page."""
    soup = BeautifulSoup(html_text, "lxml")
    voting_pdfs = find_voting_pdf_urls(soup, "https://zilina.sk/")
    minutes_pdf: str | None = None
    resolutions_pdf: str | None = None
    links = [
        (
            urljoin("https://zilina.sk/", str(a["href"])),
            " ".join(a.get_text(" ", strip=True).split()).casefold(),
        )
        for a in soup.select("a[href$='.pdf']")
    ]
    if not voting_pdfs:
        # "7. MZ 12.12.2023 – spracované" holds processed votes, but does not say so.
        voting_pdfs = list(dict.fromkeys(h for h, _ in links if "spracovan" in h.casefold()))

    for href, txt in links:
        low_href = href.casefold()
        if href in voting_pdfs:
            continue
        if not minutes_pdf and ("zapisnic" in low_href or "zápisnic" in txt or "zapisnic" in txt):
            minutes_pdf = href
        elif not resolutions_pdf and txt.startswith("uzneseni"):
            # Other labels with this word are agenda materials, e.g. a report on past resolutions.
            resolutions_pdf = href

    return voting_pdfs, minutes_pdf, resolutions_pdf


def find_attendance_pdf_url(html_text: str) -> str | None:
    """Return the attendance list ("Dochádzka") linked from a session page."""
    for a in BeautifulSoup(html_text, "lxml").select("a[href$='.pdf']"):
        if "dochadzka" in str(a["href"]).rsplit("/", 1)[-1].casefold():
            return urljoin("https://zilina.sk/", str(a["href"]))
    return None


def parse_absent_councilors(pdf_bytes: bytes) -> list[CouncilorVote]:
    """Return the councilors whom the attendance list names as excused or absent."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        text = " ".join(" ".join(page.get_text() for page in doc).split())
    for typo, name in _ATTENDANCE_TYPOS.items():
        text = text.replace(typo, name)
    parts = _ABSENT_HEADING_RE.split(text)
    return [
        CouncilorVote(name.strip(), "NEPRITOMNY", heading)
        for heading, names in zip(parts[1::2], parts[2::2])
        for name in names.split(",")  # also splits off titles such as "MBA"
        if is_valid_person_name(name)
    ]


def drop_contradicted_non_votes(votes: list[RawVote]) -> tuple[list[RawVote], list[str]]:
    """Keep the cast vote of a councilor who is also listed as not voting in the same vote.

    When the voting device fails, the clerk adds the councilor to the list of a cast vote and
    sometimes forgets to remove the name from "Nehlasovali".
    """
    fixed: list[RawVote] = []
    warnings: list[str] = []
    for vote in votes:
        cast = {
            name_token_key(r.councilor_name)
            for r in vote.records
            if r.status in ("ZA", "PROTI", "ZDRZAL_SA")
        }
        contradicted = [
            r
            for r in vote.records
            if r.status == "NEHLASOVAL" and name_token_key(r.councilor_name) in cast
        ]
        if contradicted:
            vote = replace(vote, records=[r for r in vote.records if r not in contradicted])
            warnings.extend(
                f"Vote {vote.vote_id}: {r.councilor_name} is listed as voting and as not voting,"
                " the cast vote is kept"
                for r in contradicted
            )
        fixed.append(vote)
    return fixed, warnings


class ZilinaScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Žiline (WP REST API + voting PDFs)."""

    parser_version = 7

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        page = 1

        while page <= 5:
            resp = client.get(
                f"{WP_API_BASE}/council_meeting",
                params={
                    "council_meeting__category": str(MSZ_CATEGORY_ID),
                    "per_page": "50",
                    "page": str(page),
                },
            )
            if resp.status_code == 400:
                break
            resp.raise_for_status()
            rows = resp.json()
            if not rows:
                break

            reached_old = False
            for row in rows:
                sid = str(row.get("id") or "")
                if not sid or sid in seen:
                    continue
                title = " ".join(unescape(str(row.get("title", {}).get("rendered") or "")).split())
                m_date = _DATE_DOT_RE.search(title)
                if m_date:
                    d, mo, y = (int(g) for g in m_date.groups())
                    sdate = f"{y:04d}-{mo:02d}-{d:02d}"
                else:
                    sdate = str(row.get("date") or "")[:10] or None

                if sdate and sdate < "2022-11-01":
                    reached_old = True
                    continue

                seen.add(sid)
                stubs.append(
                    SessionStub(
                        session_id=sid,
                        title=title,
                        session_date=sdate,
                        source_url=str(row.get("link") or ""),
                    )
                )

            if reached_old or len(rows) < 50:
                break
            page += 1

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        resp = client.get(stub.source_url)
        resp.raise_for_status()
        voting_pdfs, minutes_pdf, resolutions_pdf = parse_zilina_session_links(resp.text)

        votes = []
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
            votes, contradictions = drop_contradicted_non_votes(votes)
            warnings.extend(contradictions)
            attendance_url = find_attendance_pdf_url(resp.text)
            if not attendance_url:
                warnings.append(f"{stub.source_url}: no attendance list was found")
            # Those absent from the constituent session may not have taken the oath yet.
            elif "ustanovujúce" not in stub.title.casefold():
                attendance_resp = client.get(attendance_url)
                attendance_resp.raise_for_status()
                votes = add_excused_councilors(
                    votes, parse_absent_councilors(attendance_resp.content)
                )
            excused = [
                CouncilorVote(name, "NEPRITOMNY", "Ospravedlnení")
                for name in _EXCUSED_AFTER_OATH.get(stub.session_id, ())
            ]
            votes = add_excused_councilors(votes, excused)
        elif minutes_pdf:
            warnings.append(f"{stub.source_url}: has minutes, but no voting document was found")

        m_num = _SESSION_NUM_RE.match(stub.title)
        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=m_num.group(1) if m_num else None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_pdf,
            resolutions_url=resolutions_pdf,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=True,
        )
