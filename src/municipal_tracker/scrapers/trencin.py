from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub
from .trnava import infer_municipal_term

logger = logging.getLogger(__name__)

BASE_URL = "https://trencin.sk"
LISTING_URL = f"{BASE_URL}/samosprava/mestske-zastupitelstvo/zasadnutia-zastupitelstva/"
COUNCILORS_URL = f"{BASE_URL}/samosprava/mestske-zastupitelstvo/poslankyne-a-poslanci-trencina/"

_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_VOTE_NUM_RE = re.compile(r"Číslo hlasovania:\s*(\d+)", re.I)
_BOD_RE = re.compile(r"Číslo bodu:\s*(.+)", re.I)

_SECTION_HEADERS: dict[str, tuple[VoteStatus, str]] = {
    "za:": ("ZA", "Za"),
    "proti:": ("PROTI", "Proti"),
    "zdržali sa:": ("ZDRZAL_SA", "Zdržali sa"),
    "zdrzali sa:": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasovali:": ("NEHLASOVAL", "Nehlasovali"),
    "neprítomní:": ("NEPRITOMNY", "Neprítomní"),
    "nepritomni:": ("NEPRITOMNY", "Neprítomní"),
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
) -> tuple[str | None, str | None, str | None]:
    """Extract (voting_pdf_url, minutes_pdf_url, resolutions_pdf_url) from a session detail page."""
    soup = BeautifulSoup(html_text, "lxml")
    voting_pdf: str | None = None
    minutes_pdf: str | None = None
    resolutions_pdf: str | None = None

    for a in soup.select("a[href$='.pdf']"):
        href = urljoin(BASE_URL, str(a["href"]))
        label = " ".join(a.get_text(" ", strip=True).split()).casefold()
        low_href = href.casefold()
        if not voting_pdf and ("hlasovani" in label or "hlasovani" in low_href):
            voting_pdf = href
        elif not minutes_pdf and (
            "zápisnic" in label or "zapisnic" in label or "zapisnic" in low_href
        ):
            minutes_pdf = href
        elif not resolutions_pdf and ("uzneseni" in label or "uzneseni" in low_href):
            resolutions_pdf = href

    return voting_pdf, minutes_pdf, resolutions_pdf


_NOISE_PATTERNS = (
    "pozn.",
    "pozn:",
    "np-",
    "nebol prítomný",
    "nebola prítomná",
    "v rokovacej",
    "zaprezentovaný",
    "hlasovacom",
    "strana ",
)
_TITLES_STRIP_RE = re.compile(
    r"\b(?:mgr|ing|phd|mudr|judr|rndr|phdr|paeddr|bc|doc|prof|dr|csc|mba|mph|arch|art)\b\.?",
    re.I,
)


def _is_valid_person_name(name: str) -> bool:
    s = " ".join(name.split()).strip(" ,;:-")
    if not s or len(s) < 5 or len(s) > 55:
        return False
    if any(ch.isdigit() for ch in s):
        return False
    low = s.casefold()
    if low in {"np", "za", "proti", "nehlasovali", "zdržali sa", "neprítomní"}:
        return False
    if any(pat in low for pat in _NOISE_PATTERNS):
        return False
    # Must contain at least 2 real name words after stripping academic titles
    without_titles = _TITLES_STRIP_RE.sub(" ", s)
    words = [w for w in re.findall(r"[^\W\d_]+", without_titles, re.U) if len(w) >= 2]
    return len(words) >= 2


def _extract_names_from_spans(spans: list[dict[str, object]]) -> list[str]:
    """Group bold-surname + regular-firstname adjacent PDF spans into validated full names."""
    ordered = sorted(
        spans,
        key=lambda s: (round(float(s["y"]) / 8.0), float(s["x"])),
    )
    names: list[str] = []
    i = 0
    while i < len(ordered):
        cur = ordered[i]
        txt = str(cur["text"]).strip()
        if not txt:
            i += 1
            continue
        low = txt.casefold()
        if any(pat in low for pat in _NOISE_PATTERNS):
            break
        if i + 1 < len(ordered):
            nxt = ordered[i + 1]
            same_row = abs(float(nxt["y"]) - float(cur["y"])) <= 10.0
            wrapped_below = (
                abs(float(nxt["x"]) - float(cur["x"])) <= 18.0
                and 0.0 < (float(nxt["y"]) - float(cur["y"])) <= 16.0
            )
            nxt_is_bold = bool(nxt["is_bold"])
            cur_is_bold = bool(cur["is_bold"])
            if (same_row or wrapped_below) and not cur_is_bold and nxt_is_bold:
                candidate = f"{txt} {str(nxt['text']).strip()}"
                if _is_valid_person_name(candidate):
                    names.append(candidate)
                i += 2
                continue
        if _is_valid_person_name(txt):
            names.append(txt)
        i += 1
    return names


def parse_trencin_voting_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    jurisdiction_slug: str = "trencin",
) -> tuple[list[RawVote], list[str]]:
    """Parse a Trenčín MsZ voting PDF (1 vote per page) into unified RawVotes."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    votes: list[RawVote] = []
    warnings: list[str] = []

    for page_idx, page in enumerate(doc, start=1):
        full_text = page.get_text("text")
        m_vnum = _VOTE_NUM_RE.search(full_text)
        if not m_vnum:
            continue
        vote_num = int(m_vnum.group(1))
        vote_id = f"{jurisdiction_slug}-{session_id}-{vote_num}"

        m_bod = _BOD_RE.search(full_text)
        bod_line = m_bod.group(1).strip() if m_bod else ""

        # Extract the descriptive title line immediately following "Číslo bodu:"
        lines_plain = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
        vtitle = bod_line or f"Hlasovanie č. {vote_num}"
        for li, ln in enumerate(lines_plain):
            if ln.lower().startswith("číslo bodu:") and li + 1 < len(lines_plain):
                nxt_ln = lines_plain[li + 1]
                if not nxt_ln.lower().startswith("poslanci mestského"):
                    vtitle = nxt_ln
                break

        result: str | None = None
        if "Návrh bol schválený" in full_text:
            result = "PRIJATE"
        elif "Návrh nebol schválený" in full_text:
            result = "NEPRIJATE"

        # Walk visual spans below the summary block ("Návrh ..." / "Prítomní:")
        all_spans: list[dict[str, object]] = []
        for blk in page.get_text("dict").get("blocks", []):
            for line in blk.get("lines", []):
                for sp in line.get("spans", []):
                    t = str(sp.get("text") or "").strip()
                    if not t:
                        continue
                    bbox = sp.get("bbox", [0, 0, 0, 0])
                    font = str(sp.get("font") or "").lower()
                    flags = int(sp.get("flags") or 0)
                    all_spans.append(
                        {
                            "x": float(bbox[0]),
                            "y": float(bbox[1]),
                            "text": t,
                            "is_bold": ("bold" in font) or bool(flags & 16),
                        }
                    )

        # Find the y-coordinate where the summary ends ("Návrh bol" / "Návrh nebol" / "Prítomní:")
        summary_end_y = 0.0
        for sp in all_spans:
            low = str(sp["text"]).casefold()
            if low.startswith("návrh ") or low.startswith("prítomní:"):
                summary_end_y = max(summary_end_y, float(sp["y"]))

        # Partition spans below summary_end_y by section headers (Za:, Proti:, Zdržali sa:, ...)
        body_spans = sorted(
            [sp for sp in all_spans if float(sp["y"]) > summary_end_y + 4.0],
            key=lambda s: (round(float(s["y"]) / 6.0), float(s["x"])),
        )

        section_spans: dict[VoteStatus, list[dict[str, object]]] = {}
        section_raw: dict[VoteStatus, str] = {}
        current_status: VoteStatus | None = None

        for sp in body_spans:
            low = str(sp["text"]).casefold()
            if any(pat in low for pat in _NOISE_PATTERNS) or float(sp["y"]) > 770.0:
                break
            if low in _SECTION_HEADERS:
                current_status, raw_lbl = _SECTION_HEADERS[low]
                section_spans.setdefault(current_status, [])
                section_raw[current_status] = raw_lbl
                continue
            if current_status is not None:
                section_spans[current_status].append(sp)

        records: list[CouncilorVote] = []
        for status_code, sp_list in section_spans.items():
            names = _extract_names_from_spans(sp_list)
            for name in names:
                records.append(
                    CouncilorVote(
                        councilor_name=name,
                        status=status_code,
                        raw_status=section_raw[status_code],
                    )
                )

        if not records:
            warnings.append(f"Vote {vote_id} (page {page_idx}) had 0 parsed councilor records")
            continue

        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=vote_num,
                title=vtitle,
                result=result,
                source_url=f"{voting_pdf_url}#page={page_idx}",
                agenda_item=f"Bod {bod_line}"
                if bod_line and bod_line[0].isdigit()
                else (bod_line or None),
                material_url=None,
                records=records,
            )
        )

    return votes, warnings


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


class TrencinScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Trenčíne (trencin.sk HTML + voting PDFs)."""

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
        voting_pdf, minutes_pdf, resolutions_pdf = parse_trencin_session_links(resp.text)

        votes: list[RawVote] = []
        warnings: list[str] = []
        if voting_pdf:
            pdf_resp = client.get(voting_pdf)
            pdf_resp.raise_for_status()
            votes, warnings = parse_trencin_voting_pdf(
                pdf_resp.content,
                session_id=stub.session_id,
                voting_pdf_url=voting_pdf,
                jurisdiction_slug=self.jurisdiction.slug,
            )

            # Backfill absent councilors (those present in other votes of the same session)
            all_names_in_session = sorted({r.councilor_name for v in votes for r in v.records})
            if all_names_in_session:
                enriched: list[RawVote] = []
                for v in votes:
                    present_names = {r.councilor_name for r in v.records}
                    extra = [
                        CouncilorVote(
                            councilor_name=nm,
                            status="NEPRITOMNY",
                            raw_status="Neprítomný",
                        )
                        for nm in all_names_in_session
                        if nm not in present_names
                    ]
                    enriched.append(
                        RawVote(
                            vote_id=v.vote_id,
                            vote_number=v.vote_number,
                            title=v.title,
                            result=v.result,
                            source_url=v.source_url,
                            agenda_item=v.agenda_item,
                            material_url=v.material_url,
                            records=list(v.records) + extra,
                        )
                    )
                votes = enriched

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=infer_municipal_term(stub.session_date),
            session_number=None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_pdf,
            resolutions_url=resolutions_pdf,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
        )
