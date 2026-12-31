from __future__ import annotations

import logging
import re
import statistics
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from difflib import SequenceMatcher
from functools import cache
from urllib.parse import quote

import httpx
import pymupdf

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from ..processing import name_token_key
from .base import BaseScraper, SessionStub
from .pdf_voting import is_valid_person_name, parse_slovak_voting_pdfs, parse_vote_table_pdf

logger = logging.getLogger(__name__)

OSAM_HOST = "https://osam.trnava-vuc.sk"
API_BASE = f"{OSAM_HOST}/OSamApi"
PORTAL_BASE = f"{OSAM_HOST}/eSluzby/zastupitelstvo/#sk/view-zastupitelstvo-zasadnutia"
ORG_HASH = "vuctrnava"
COUNCILORS_MENU_ID = 100

_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")
_PERSONAL_NUMBER_RE = re.compile(r",?\s*Osobné číslo:\s*\d+", re.I)
# "Érsek - do 30.09.2016": the portal writes the end or start of a mandate into the surname
_MANDATE_NOTE_RE = re.compile(r"\s+-\s+(?:od|do)\s+[\d. ]+$", re.I)
_ATTENDANCE_RE = re.compile(r"\s*\b((?:ne)?prítomn|(?:ne)?ospravedln)\w*.*$", re.I)
_HONORARY_TITLE_RE = re.compile(r"\bDr\.\s?h\.\s?c\.|,?\s*\bDrSc\.?")


def parse_iso_date(value: str | None) -> str | None:
    if not value:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(value).strip())
    return m.group(1) if m else None


def normalize_ttsk_vote_status(row: dict[str, object]) -> tuple[VoteStatus | None, str]:
    """Map TTSK GetDZHlas boolean flags to the unified VoteStatus."""
    if row.get("za"):
        return "ZA", "Za"
    if row.get("proti"):
        return "PROTI", "Proti"
    if row.get("zdrzalSa"):
        return "ZDRZAL_SA", "Zdržal sa"
    if row.get("nehlasoval"):
        return "NEHLASOVAL", "Nehlasoval"
    if row.get("nepritomny"):
        return "NEPRITOMNY", "Neprítomný"
    return None, "unknown"


def _file_url(href: str | None) -> str | None:
    if not href:
        return None
    href = str(href).strip()
    if href.startswith("http"):
        return href
    return f"{OSAM_HOST}/{href.lstrip('/')}"


# Names of older minutes: "7.riadne ZTTSK - 07.11.2018-01.pdf"
_MINUTES_RE = re.compile(r"\d+\. ?(?:riadne|mimoriadne|ustanovujúce) zttsk\b")


def parse_session_detail_tree(
    detail_payload: dict[str, object],
) -> tuple[list[dict[str, object]], str | None, str | None]:
    """Extract vote descriptors, minutes URL, and resolutions URL from GetDZZaKoDet."""
    vote_specs: list[dict[str, object]] = []
    minutes_url: str | None = None
    resolutions_url: str | None = None

    for top in detail_payload.get("children") or []:
        if not isinstance(top, dict):
            continue
        top_name = str(top.get("name") or "").strip().casefold()

        if top_name == "program":
            for item in top.get("children") or []:
                if not isinstance(item, dict):
                    continue
                agenda_item = " ".join(str(item.get("name") or "").split())
                bod_route = str(item.get("route") or "")

                material_url: str | None = None
                vote_nodes: list[dict[str, object]] = []

                for sub in item.get("children") or []:
                    if not isinstance(sub, dict):
                        continue
                    route = str(sub.get("route") or "").casefold()
                    if route == "materialy":
                        for doc in sub.get("children") or []:
                            if isinstance(doc, dict) and doc.get("href"):
                                material_url = _file_url(str(doc["href"]))
                                break
                    elif route == "hlasovania":
                        for vnode in sub.get("children") or []:
                            if isinstance(vnode, dict) and vnode.get("idBodProgramu"):
                                vote_nodes.append(vnode)

                for vnode in vote_nodes:
                    vote_specs.append(
                        {
                            "id_bod": str(vnode["idBodProgramu"]),
                            "vote_name": str(vnode.get("name") or ""),
                            "note": " ".join(str(vnode.get("note") or "").split()),
                            "bod_route": bod_route,
                            "vote_route": str(vnode.get("route") or vnode.get("name") or ""),
                            "agenda_item": agenda_item or None,
                            "material_url": material_url,
                            "totals": tuple(
                                vnode.get(k)
                                for k in ("votedFor", "votedAgainst", "abstain", "absentMembers")
                            ),
                        }
                    )

        elif "príloh" in top_name or "priloh" in top_name:
            for att in top.get("children") or []:
                if not isinstance(att, dict) or not att.get("href"):
                    continue
                aname = str(att.get("name") or "").casefold()
                url = _file_url(str(att["href"]))
                if not minutes_url and (
                    "zápisnic" in aname or "zapisnic" in aname or _MINUTES_RE.match(aname)
                ):
                    minutes_url = url
                elif not resolutions_url and "uznesen" in aname:
                    resolutions_url = url

    return vote_specs, minutes_url, resolutions_url


def find_attachments(detail_payload: dict[str, object], *words: str) -> list[str]:
    """Return PDFs attached to a session whose name contains one of the words."""
    urls: list[str] = []
    for top in detail_payload.get("children") or []:
        if "priloh" not in str(top.get("name") or "").casefold().replace("í", "i"):
            continue
        for att in top.get("children") or []:
            name = str(att.get("name") or "").casefold()
            if att.get("href") and any(w in name for w in words) and name.endswith(".pdf"):
                urls.append(_file_url(str(att["href"])))
    return urls


def official_vote_numbers(vote_specs: list[dict[str, object]]) -> list[int] | None:
    """Return the vote numbers used by the portal, minutes and voting reports.

    The agenda lists votes in another order than they were held and may omit some. Sessions held
    by video number the votes of each agenda item from 1; those have no session-wide numbers.
    """
    names = [str(spec["vote_name"]) for spec in vote_specs]
    if names.count("1") > 1 or not all(n.isdecimal() for n in names):
        return None
    return [int(n) for n in names]


def parse_attendance_list(text: str) -> dict[str, tuple[str, bool]]:
    """Parse the attendance list of a session: name key -> (name, was present)."""
    out: dict[str, tuple[str, bool]] = {}
    name = ""
    for line in text.splitlines():
        line = " ".join(line.split())
        mark = _ATTENDANCE_RE.search(line)
        candidate = _HONORARY_TITLE_RE.sub("", line[: mark.start()] if mark else line).strip()
        if is_valid_person_name(candidate):
            name = candidate
        if mark and name:
            out[name_token_key(name)] = (name, mark[1].casefold() == "prítomn")
            name = ""
    return out


def apply_attendance_list(
    votes: list[RawVote], attendance: dict[str, tuple[str, bool]], *, skip_vote_ids: set[str]
) -> tuple[list[RawVote], list[str]]:
    """Complete votes that name only the councilors who took part with the attendance list.

    Councilors marked as absent are added. A name that is not on the list did not hold a mandate
    then, so its ballots, copied into the report by mistake, are left out. Not for constituent
    sessions, whose lists contain people elected but not sworn in yet.
    """
    warnings: list[str] = []
    listed = {name_token_key(r.councilor_name) for v in votes for r in v.records}
    if strangers := listed - attendance.keys():
        warnings.append(f"Ballots of names not on the attendance list left out: {strangers}")
    unnamed = {k for k, (_, present) in attendance.items() if present} - listed
    if unnamed:
        warnings.append(f"On the attendance list as present, but without a ballot: {unnamed}")
    absent = [
        CouncilorVote(name, "NEPRITOMNY", "Neprítomný")
        for key, (name, present) in attendance.items()
        if not present and key not in listed
    ]
    return [
        replace(
            v,
            records=[r for r in v.records if name_token_key(r.councilor_name) not in strangers]
            + ([] if v.vote_id in skip_vote_ids else absent),
        )
        for v in votes
    ], warnings


def match_roster_names(votes: list[RawVote], roster: list[str]) -> list[RawVote]:
    """Replace names read from drawn text, or misspelled in it, by their form in the roster.

    A name misread in one vote was taken for another person, absent from all the other votes.
    """
    by_key = {name_token_key(n): n for n in roster}

    @cache
    def official(name: str) -> str:
        key = name_token_key(name)
        if key in by_key:
            return by_key[key]
        close = [
            k
            for k in by_key
            if SequenceMatcher(None, key, k).ratio() >= 0.9 or {*k.split("-")} < {*key.split("-")}
        ]
        return by_key[close[0]] if len(close) == 1 else name

    out = []
    for v in votes:
        records = [replace(r, councilor_name=official(r.councilor_name)) for r in v.records]
        voted = {r.councilor_name for r in records if r.status != "NEPRITOMNY"}
        absent = {r.councilor_name: r for r in records if r.councilor_name not in voted}
        records = [r for r in records if r.councilor_name in voted and r.status != "NEPRITOMNY"]
        out.append(replace(v, records=[*records, *absent.values()]))
    return out


# Reports saved with "Microsoft Print to PDF" hold no text, only the outlines of the letters.
# The letters are always Arial, so each outline is compared with Helvetica drawn the same way.
_GLYPHS = (
    "aáäbcčdďeéfghiíjklľmnňoóôöőpqrsštťuúüvwxyýzž"
    "AÁBCČDĎEÉFGHÍJKLĽMNŇOÓPQRSŠTŤUÚVWXYÝZŽ0123456789.,:-–()/„“"
)
_GRID = 20
_PAGE_ZOOM = 8
_PRINT_MARGIN = 27  # the browser prints the date and file name there
_FONTS = {False: "helv", True: "hebo"}
_X_HEIGHT = 0.523  # of the font size


def _ink(pix: pymupdf.Pixmap, box: pymupdf.Rect, zoom: int) -> int:
    """Describe the drawing in the box by a grid of black and white fields, one bit per field."""
    samples, stride = pix.samples_mv, pix.stride

    def pixels(start: float, size: float, limit: int) -> list[tuple[int, int]]:
        step = size * zoom / _GRID
        at = [start * zoom + (i + part) * step for i in range(_GRID) for part in (0.25, 0.75)]
        near = [min(limit - 1, int(p)) for p in at]
        return list(zip(near[::2], near[1::2]))

    cols = pixels(box.x0, box.width, pix.width)
    bits = 0
    for y0, y1 in pixels(box.y0, box.height, pix.height):
        a, b = y0 * stride, y1 * stride
        for x0, x1 in cols:
            light = samples[a + x0] + samples[a + x1] + samples[b + x0] + samples[b + x1]
            bits = bits * 2 + (light < 510)
    return bits


@cache
def _glyph_templates() -> list[tuple[str, bool, float, float, float, int]]:
    """Return (letter, bold, width, height, bottom above the baseline, ink), sized in x-heights."""
    out = []
    zoom, size, base = 16, 20, 40
    x_height = size * _X_HEIGHT
    for bold, font_name in _FONTS.items():
        font = pymupdf.Font(font_name)
        for letter in _GLYPHS:
            with pymupdf.open() as doc:
                page = doc.new_page(width=60, height=60)
                writer = pymupdf.TextWriter(page.rect)
                writer.append((20, base), letter, font=font, fontsize=size)
                writer.write_text(page)
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace="gray")
            samples = pix.samples
            rows = [
                y
                for y in range(pix.height)
                if min(samples[y * pix.stride : y * pix.stride + pix.width]) < 128
            ]
            cols = [x for x in range(pix.width) if min(samples[x :: pix.stride]) < 128]
            box = pymupdf.Rect(cols[0], rows[0], cols[-1] + 1, rows[-1] + 1) / zoom
            out.append(
                (
                    letter,
                    bold,
                    box.width / x_height,
                    box.height / x_height,
                    (base - box.y1) / x_height,
                    _ink(pix, box, zoom),
                )
            )
    return out


@cache
def _read_glyph(width: float, height: float, ink: int) -> dict[bool, tuple[float, str, float]]:
    """Return the closest letter as {bold: (difference, letter, bottom above the baseline)}."""
    best: dict[bool, tuple[float, str, float]] = {}
    for letter, bold, t_width, t_height, bottom, t_ink in _glyph_templates():
        diff = (
            (ink ^ t_ink).bit_count() / _GRID**2
            + 0.4 * abs(width - t_width)
            + 0.4 * abs(height - t_height)
        )
        if bold not in best or diff < best[bold][0]:
            best[bold] = (diff, letter, bottom)
    for bold, (diff, letter, bottom) in best.items():
        rows = [ink >> (_GRID * i) for i in range(_GRID)]  # from the bottom, right to left
        if letter in "ft":  # "f" bends to the right at the top, "t" at the bottom
            top, foot = (sum((r & 0x3F).bit_count() for r in p) for p in (rows[-4:], rows[:4]))
            best[bold] = (diff, "f" if top > foot else "t", bottom)
        elif letter in "ľť":  # the stem of "ľ" fills the left edge, "ť" has only the bar there
            edge = sum(r >> (_GRID - 2) & 1 for r in rows)
            best[bold] = (diff, "ľ" if edge > _GRID / 2 else "ť", bottom)
    return best


def _glyph_boxes(drawing: dict) -> list[pymupdf.Rect]:
    """Split a drawn path into letters; dots and accents stay with their letter."""
    contours: list[list[pymupdf.Point]] = []
    for op, *points in drawing["items"]:
        if op in ("re", "qu"):
            shape = points[0].quad if op == "re" else points[0]
            contours.append([shape.ul, shape.ur, shape.ll, shape.lr])
            continue
        points = [p for p in points if isinstance(p, pymupdf.Point)]
        if not contours or abs(contours[-1][-1] - points[0]) > 0.01:
            contours.append([])
        contours[-1].extend(points)

    boxes: list[pymupdf.Rect] = []
    for x0, y0, x1, y1 in sorted(
        (
            min(p.x for p in c),
            min(p.y for p in c),
            max(p.x for p in c),
            max(p.y for p in c),
        )
        for c in contours
    ):
        for i, box in enumerate(boxes):
            stacked = x0 < box.x1 and max(y0, box.y0) - min(y1, box.y1) < 4.5
            caron = x0 - box.x1 < 1.5 and box.y0 - 3 < y0 and y1 < box.y0 + box.height / 2
            quotation = x0 - box.x1 < 1.5 and y1 - y0 < 4 and abs(y0 - box.y0) < 0.2
            quotation = quotation and abs(y1 - box.y1) < 0.2 and y1 - y0 > 1.4 * (x1 - x0)
            # The caron of "ď", "ľ" and "ť" stands beside the letter.
            if stacked or caron or quotation:
                boxes[i] = pymupdf.Rect(
                    min(box.x0, x0), min(box.y0, y0), max(box.x1, x1), max(box.y1, y1)
                )
                break
        else:
            boxes.append(pymupdf.Rect(x0, y0, x1, y1))
    return boxes


def _tell_i_from_l(word: str) -> str:
    """Arial draws "I" and "l" alike; decide by the letters around."""
    word = word.replace("I", "l")
    if re.search(r"[A-ZÁ-Ž]", word) and not re.search(r"[a-km-zá-ž]", word):
        return word.replace("l", "I")
    word = re.sub(r"(?<!\w)l+(?![^\W\d_])", lambda m: "I" * len(m[0]), word)
    return re.sub(r"(?<!\w)l(?=[^\W\d_aeiouyáéíóúýôäl])", "I", word)


def _read_box(
    pix: pymupdf.Pixmap, box: pymupdf.Rect, x_height: float
) -> dict[bool, tuple[float, str, float]]:
    return _read_glyph(
        round(box.width / x_height, 2),
        round(box.height / x_height, 2),
        _ink(pix, box, _PAGE_ZOOM),
    )


def _find_x_height(pix: pymupdf.Pixmap, boxes: list[pymupdf.Rect]) -> float:
    """Try the most frequent glyph heights as the height of "x"; the right one reads best."""
    heights = [box.height for box in boxes]
    usual = Counter(round(h * 4) / 4 for h in heights if h > 1.5).most_common(4)
    candidates = [statistics.mean(h for h in heights if abs(h - u) < 0.2) for u, _ in usual]
    sample = boxes[:: max(1, len(boxes) // 150)]
    return min(
        candidates,
        key=lambda x: sum(min(_read_box(pix, box, x).values())[0] for box in sample),
    )


def restore_drawn_text(content: bytes) -> bytes:
    """Turn a PDF whose letters are only drawn into one with text at the same places."""
    with pymupdf.open(stream=content, filetype="pdf") as src, pymupdf.open() as out:
        fonts = {bold: pymupdf.Font(name) for bold, name in _FONTS.items()}
        pages = [
            [
                box
                for drawing in page.get_drawings()
                if drawing.get("fill") and max(drawing["fill"]) < 0.05
                for box in _glyph_boxes(drawing)
                if 0.3 < box.width < 16
                and 0.3 < box.height < 16
                and _PRINT_MARGIN < box.y0
                and box.y1 < page.rect.height - _PRINT_MARGIN
            ]
            for page in src
        ]
        if not any(pages):
            return content
        zoom = pymupdf.Matrix(_PAGE_ZOOM, _PAGE_ZOOM)
        x_height = _find_x_height(src[0].get_pixmap(matrix=zoom, colorspace="gray"), pages[0])
        for page, boxes in zip(src, pages):
            target = out.new_page(width=page.rect.width, height=page.rect.height)
            pix = page.get_pixmap(matrix=zoom, colorspace="gray")

            glyphs = []
            for box in boxes:
                read = _read_box(pix, box, x_height)
                glyphs.append((box.y1 + min(read.values())[2] * x_height, box, read))
            lines: list[list[tuple]] = []
            for glyph in sorted(glyphs, key=lambda g: g[0]):
                if lines and glyph[0] - lines[-1][-1][0] < 0.2 * x_height:
                    lines[-1].append(glyph)
                else:
                    lines.append([glyph])

            writer = pymupdf.TextWriter(target.rect)
            for line in lines:
                baseline = statistics.median(g[0] for g in line)
                words: list[list[tuple]] = []
                for glyph in sorted(line, key=lambda g: g[1].x0):
                    if words and glyph[1].x0 - words[-1][-1][1].x1 < 0.46 * x_height:
                        words[-1].append(glyph)
                    else:
                        words.append([glyph])
                for word in words:
                    bold = sum(g[2][True][0] - g[2][False][0] for g in word) < 0
                    text = _tell_i_from_l("".join(g[2][bold][1] for g in word))
                    writer.append(
                        (word[0][1].x0, baseline),
                        text + " ",
                        font=fonts[bold],
                        fontsize=x_height / _X_HEIGHT,
                    )
            writer.write_text(target)
        return out.tobytes()


def _pdf_text(content: bytes) -> str:
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


def _has_text(content: bytes) -> bool:
    return bool(_pdf_text(content).strip())


def parse_vote_records(
    vote_payload: dict[str, object],
    *,
    vote_id: str,
) -> tuple[list[CouncilorVote], list[str]]:
    """Parse GetDZHlas JSON into unified CouncilorVote records + warnings."""
    records: list[CouncilorVote] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for row in vote_payload.get("children") or []:
        if not isinstance(row, dict):
            continue
        name = " ".join(_PERSONAL_NUMBER_RE.sub("", str(row.get("Name") or "")).split())
        if not name or name in seen:  # the API returns some votes twice
            continue
        seen.add(name)
        status, raw_label = normalize_ttsk_vote_status(row)
        if status is None:
            warnings.append(f"Vote {vote_id}: unrecognized status flags for '{name}'")
            continue
        records.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw_label))
    return records, warnings


def parse_councilors_payload(
    payload: dict[str, object],
    *,
    term_name: str,
) -> list[CouncilorMeta]:
    """Parse GetOSamWebPerson JSON into CouncilorMeta objects grouped by okres."""
    out: list[CouncilorMeta] = []
    for row in payload.get("Data") or []:
        if not isinstance(row, dict):
            continue
        first = str(row.get("meno") or "").strip()
        last = _MANDATE_NOTE_RE.sub("", str(row.get("priezvisko") or "").strip())
        full_name = " ".join(p for p in (first, last) if p)
        if not full_name:
            continue
        obvod = str(row.get("vObvod") or "").strip()
        group = f"Okres {obvod}" if obvod else None
        osoba_id = str(row.get("osobaId") or row.get("id") or "")
        out.append(
            CouncilorMeta(
                councilor_id=osoba_id,
                full_name=full_name,
                group=group,
                email=row.get("email") if isinstance(row.get("email"), str) else None,
                term_id=term_name,
                source_url=f"{OSAM_HOST}/eSluzby/zastupitelstvo/#sk/view-zastupitelstvo-poslanci/{term_name}",
            )
        )
    return out


class TtskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Trnavského samosprávneho kraja (osam.trnava-vuc.sk)."""

    parser_version = 5

    def __init__(self, *args, max_vote_workers: int = 6, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.max_vote_workers = max_vote_workers
        self._session_meta: dict[str, dict[str, str]] = {}
        self._rosters: dict[str, list[str]] = {}

    def _get_json(self, client: httpx.Client, path: str, params: dict[str, str] | None = None):
        resp = client.get(
            f"{API_BASE}/{path.lstrip('/')}",
            params=params,
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def _fetch_terms(self, client: httpx.Client) -> list[dict[str, str]]:
        data = self._get_json(client, f"GetOSamVolebneObdobia/{ORG_HASH}")
        return [
            {"id": str(t["id"]), "nazov": str(t["nazov"])}
            for t in (data.get("Data") or [])
            if t.get("id") and t.get("nazov")
        ]

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        terms = self._fetch_terms(client)
        seen_names: set[tuple[str, str]] = set()
        all_councilors: list[CouncilorMeta] = []

        for term in terms:
            payload = self._get_json(
                client,
                f"GetOSamWebPerson/{ORG_HASH}/{term['id']}/{COUNCILORS_MENU_ID}",
            )
            for c in parse_councilors_payload(payload, term_name=term["nazov"]):
                key = (c.full_name.casefold(), term["nazov"])
                if key in seen_names:
                    continue
                seen_names.add(key)
                all_councilors.append(c)
                self._rosters.setdefault(term["nazov"], []).append(c.full_name)

        return all_councilors

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        terms = self._fetch_terms(client)
        stubs: list[SessionStub] = []
        seen: set[str] = set()

        for term in terms:
            term_name = term["nazov"]
            tree = self._get_json(
                client,
                f"GetDZZasadnutie/mz/{ORG_HASH}",
                params={"VolebneObdobie": term_name},
            )
            for folder in tree.get("children") or []:
                for s in folder.get("children") or []:
                    sid = str(s.get("Id") or "").strip()
                    if not sid or sid in seen:
                        continue
                    seen.add(sid)
                    title = " ".join(str(s.get("name") or "").split())
                    sdate = parse_iso_date(s.get("termin"))
                    route = str(s.get("route") or sid)
                    source_url = f"{PORTAL_BASE}/{quote(term_name)}/{quote(route)}"
                    self._session_meta[sid] = {
                        "term_id": term_name,
                        "session_route": route,
                    }
                    stubs.append(
                        SessionStub(
                            session_id=sid,
                            title=title,
                            session_date=sdate,
                            source_url=source_url,
                        )
                    )

        return sorted(
            stubs,
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "unknown"
        session_route = meta.get("session_route") or stub.session_id

        detail = self._get_json(client, f"GetDZZaKoDet/{stub.session_id}")
        vote_specs, minutes_url, resolutions_url = parse_session_detail_tree(detail)

        def _load_one(spec: dict[str, object]) -> dict[str, object]:
            bod_id = quote(str(spec["id_bod"]), safe="")
            vname = quote(str(spec["vote_name"]), safe="")
            resp = client.get(
                f"{API_BASE}/GetDZHlas/{bod_id}/{vname}",
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            return resp.json()

        payloads: list[dict[str, object]] = []
        if vote_specs:
            with ThreadPoolExecutor(max_workers=self.max_vote_workers) as pool:
                payloads = list(pool.map(_load_one, vote_specs))

        votes: list[RawVote] = []
        warnings: list[str] = []
        numbers = official_vote_numbers(vote_specs)
        # The portal may list one vote under two agenda items, or two votes of one item under the
        # same name, for which it returns the same ballots.
        keys = numbers or [(spec["id_bod"], spec["vote_name"]) for spec in vote_specs]
        used: set[object] = set()
        for idx, (spec, vpayload) in enumerate(zip(vote_specs, payloads), start=1):
            vote_id = f"{self.jurisdiction.slug}-{stub.session_id}-{idx}"
            records, vwarn = parse_vote_records(vpayload, vote_id=vote_id)
            warnings.extend(vwarn)
            if not records:
                warnings.append(f"Vote {vote_id} had 0 parsed councilor records")
                continue
            totals = tuple(
                sum(r.status == status for r in records)
                for status in ("ZA", "PROTI", "ZDRZAL_SA", "NEPRITOMNY")
            )
            key = keys[idx - 1]
            if keys.count(key) > 1 and (key in used or totals != spec["totals"]):
                warnings.append(f"Vote {vote_id}: the portal has only the ballots of its namesake")
                continue
            used.add(key)
            if totals[:3] != spec["totals"][:3]:  # its number of absentees is often outdated
                warnings.append(f"Vote {vote_id}: {totals}, portal states {spec['totals']}")

            vtitle = (
                str(spec["note"])
                or (numbers is None and spec["agenda_item"])
                or f"Hlasovanie č. {spec['vote_name']}"
            )
            bod_route = quote(str(spec["bod_route"]), safe="")
            vote_route = quote(str(spec["vote_route"]), safe="")
            vote_url = (
                f"{PORTAL_BASE}/{quote(term_id)}/{quote(session_route)}"
                f"/{bod_route}/hlasovania/{vote_route}"
            )
            votes.append(
                RawVote(
                    vote_id=vote_id,
                    vote_number=numbers[idx - 1] if numbers else idx,
                    title=str(vtitle),
                    result=None,
                    source_url=vote_url,
                    agenda_item=spec["agenda_item"]
                    if isinstance(spec["agenda_item"], str)
                    else None,
                    material_url=(
                        spec["material_url"] if isinstance(spec["material_url"], str) else None
                    ),
                    records=records,
                )
            )

        absences_inferred = False
        if not vote_specs or numbers:
            documents = self._download(client, find_attachments(detail, "hlasovan"))
            if vote_specs:
                missing, more = self._votes_missing_on_portal(stub.session_id, votes, documents)
                votes = sorted([*votes, *missing], key=lambda v: v.vote_number)
                warnings.extend(more)
            elif documents:
                votes, warnings = self._parse_documents(stub.session_id, term_id, documents)
                lists = self._download(client, find_attachments(detail, "prezenčn", "účasť"))
                attendance = parse_attendance_list("\n".join(map(_pdf_text, lists.values())))
                absences_inferred = not attendance
                if votes and attendance and "ustanovujúce" not in stub.title:
                    incomplete = {
                        v.vote_id for v in votes if any(f"Vote {v.vote_id} " in w for w in warnings)
                    }
                    votes, more = apply_attendance_list(votes, attendance, skip_vote_ids=incomplete)
                    warnings.extend(more)

        m_num = _SESSION_NUM_RE.match(stub.title)
        session_number = m_num.group(1) if m_num else None

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=session_number,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_url,
            resolutions_url=resolutions_url,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=absences_inferred,
        )

    @staticmethod
    def _download(client: httpx.Client, urls: list[str]) -> dict[str, bytes]:
        documents: dict[str, bytes] = {}
        for url in urls:
            resp = client.get(url)
            resp.raise_for_status()
            documents[url] = resp.content
        return documents

    def _parse_documents(
        self, session_id: str, term_id: str, documents: dict[str, bytes]
    ) -> tuple[list[RawVote], list[str]]:
        """Read the votes of a session that has none in the API."""
        drawn = [url for url, content in documents.items() if not _has_text(content)]
        documents = {
            url: restore_drawn_text(content) if url in drawn else content
            for url, content in documents.items()
        }
        votes, warnings = parse_slovak_voting_pdfs(
            documents.items(), session_id=session_id, jurisdiction_slug=self.jurisdiction.slug
        )
        if drawn:
            votes = match_roster_names(votes, self._rosters.get(term_id, []))
        if not votes:
            votes = [
                vote
                for url, content in documents.items()
                for vote in parse_vote_table_pdf(
                    content,
                    session_id=session_id,
                    voting_pdf_url=url,
                    jurisdiction_slug=self.jurisdiction.slug,
                )
            ]
            warnings = [] if votes else warnings
        return votes, warnings

    def _votes_missing_on_portal(
        self, session_id: str, votes: list[RawVote], documents: dict[str, bytes]
    ) -> tuple[list[RawVote], list[str]]:
        """Read votes that only the attached report has, e.g. the approval of the agenda."""
        reports = {url: content for url, content in documents.items() if _has_text(content)}
        reported, warnings = parse_slovak_voting_pdfs(
            reports.items(), session_id=session_id, jurisdiction_slug=self.jurisdiction.slug
        )
        known = {v.vote_number for v in votes}
        missing = [v for v in reported if v.vote_number not in known]
        warnings = [w for w in warnings if any(f"Vote {v.vote_id} " in w for v in missing)]
        # The report names only those present; the portal lists every councilor in each vote.
        rosters = [{name_token_key(r.councilor_name): r for r in v.records} for v in votes]
        members = {
            key: record.councilor_name
            for key, record in (rosters[0] if rosters else {}).items()
            if all(key in roster for roster in rosters)
        }
        completed = []
        for vote in missing:
            named = {name_token_key(r.councilor_name) for r in vote.records}
            if not any(f"Vote {vote.vote_id} " in w for w in warnings):
                absent = [
                    CouncilorVote(name, "NEPRITOMNY", "Neprítomný")
                    for key, name in members.items()
                    if key not in named
                ]
                vote = replace(vote, records=[*vote.records, *absent])
            completed.append(vote)
        return completed, warnings
