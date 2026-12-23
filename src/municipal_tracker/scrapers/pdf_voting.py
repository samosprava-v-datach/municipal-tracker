from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, replace

import pymupdf

from ..models import CouncilorVote, RawVote, VoteStatus
from ..processing import TITLES_RE, name_token_key

_VOTE_NUM_RE = re.compile(r"^Číslo\s+hlasovania\s*:\s*(\d+)", re.I)
_BOD_RE = re.compile(r"^Číslo\s+bodu\s*:\s*(.*)", re.I)
_BODY_INTRO_RE = re.compile(r"^Poslanci\s+(?:mestského\s+)?zastupiteľstva\b", re.I)
_PAGE_FURNITURE_RE = re.compile(
    r"^(?:\d+(?:\s*/\s*\d+)?|strana\b.*|hlasovanie poslancov"
    r"|.*H\.E\.R\..*|.*A\.S\.Partner.*)$",
    re.I,
)
# "Za: 17" is a printed total; a bare "Za:" opens the list of councilors.
_TALLY_RE = re.compile(
    r"^(za|proti|zdr[žz]ali sa|nehlasovali|pr[íi]tomn[íi]|nepr[íi]tomn[íi])\s*:\s*(\d*)$", re.I
)

_SECTIONS: dict[str, tuple[VoteStatus, str]] = {
    "za": ("ZA", "Za"),
    "proti": ("PROTI", "Proti"),
    "zdržali sa": ("ZDRZAL_SA", "Zdržali sa"),
    "zdrzali sa": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasovali": ("NEHLASOVAL", "Nehlasovali"),
    "neprítomní": ("NEPRITOMNY", "Neprítomní"),
    "nepritomni": ("NEPRITOMNY", "Neprítomní"),
}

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

# Two cells in one string: a run of spaces, or an academic title that precedes a name.
_LEADING_TITLE = r"(?:Mgr|Ing|Bc|MUDr|MDDr|MVDr|JUDr|PhDr|PaedDr|RNDr|ThDr|doc|prof)\b"
_TITLE_START_RE = re.compile(_LEADING_TITLE)
_CELL_BOUNDARY_RE = re.compile(rf"(?=\s{{2,}}\S)|(?=\s{_LEADING_TITLE})")
_BAD_CHARS_RE = re.compile(r'["„“”\'():/\\–—]| - | -$|^-')


def is_valid_person_name(name: str) -> bool:
    s = " ".join(name.replace("\xa0", " ").split()).strip(" ,;:")
    if not s or len(s) < 5 or len(s) > 55:
        return False
    if any(ch.isdigit() for ch in s):
        return False
    if _BAD_CHARS_RE.search(s):
        return False
    low = s.casefold()
    if low in {"np", "za", "proti", "nehlasovali", "zdržali sa", "neprítomní"}:
        return False
    if any(pat in low for pat in _NOISE_PATTERNS):
        return False
    without_titles = TITLES_RE.sub(" ", s)
    words = [w for w in re.findall(r"[^\W\d_]+", without_titles, re.U) if len(w) >= 2]
    if len(words) < 2 or len(words) > 4:
        return False
    # Every Slovak first/last name token starts with an uppercase letter (not lowercase prose)
    return all(w[0].isupper() for w in words)


@dataclass(frozen=True)
class _Span:
    text: str
    bold: bool
    x0: float
    x1: float


@dataclass(frozen=True)
class _Line:
    page: int
    y: float
    text: str
    spans: list[_Span]  # inked spans only


@dataclass
class _Cell:
    text: str
    page: int
    y: float  # of the last line added so far
    x0: float
    x1: float
    has_surname: bool = False


def _name_words(text: str) -> int:
    return len([w for w in re.findall(r"[^\W\d_]+", TITLES_RE.sub(" ", text)) if len(w) >= 2])


def _read_lines(doc: pymupdf.Document) -> list[_Line]:
    """Return non-empty text lines in content-stream order, without page headers and footers."""
    lines: list[tuple[int, str, list[dict]]] = []
    for page_idx, page in enumerate(doc, start=1):
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                text = " ".join("".join(sp["text"] for sp in line["spans"]).split())
                if text and not _PAGE_FURNITURE_RE.match(text):
                    lines.append((page_idx, text, [s for s in line["spans"] if s["text"].strip()]))

    def is_bold(span: dict) -> bool:
        return "bold" in span["font"].lower() or bool(span["flags"] & 16)

    # Some exports drop the bold flag; there the vote heading reveals which font is the bold one.
    bold_fonts: set[str] = set()
    if not any(is_bold(sp) for _, _, spans in lines for sp in spans):
        bold_fonts = {
            sp["font"] for _, text, spans in lines if _VOTE_NUM_RE.match(text) for sp in spans
        }
    return [
        _Line(
            page,
            spans[0]["bbox"][1],
            text,
            [
                _Span(
                    sp["text"].replace("\xa0", " "),
                    is_bold(sp) or sp["font"] in bold_fonts,
                    sp["bbox"][0],
                    sp["bbox"][2],
                )
                for sp in spans
            ],
        )
        for page, text, spans in lines
    ]


def _cell_above(cells: list[_Cell], line: _Line) -> _Cell | None:
    """Find the table cell that a wrapped line continues, also across a page break."""
    span = line.spans[0]
    column = [c for c in cells if c.x0 < span.x1 and span.x0 < c.x1]
    if same_page := [c for c in column if c.page == line.page]:
        cell = max(same_page, key=lambda c: c.y)
        return cell if 0 < line.y - cell.y <= 20.0 else None
    return max((c for c in column if c.page == line.page - 1), key=lambda c: c.y, default=None)


def _split_unstyled(line: _Line) -> list[_Cell]:
    """Split a line without bold surnames into cells, which may share a single text span."""
    cells: list[_Cell] = []
    for sp in line.spans:
        width = (sp.x1 - sp.x0) / len(sp.text)
        x = sp.x0
        for piece in _CELL_BOUNDARY_RE.split(sp.text):
            end = x + width * len(piece)
            if cells and min(_name_words(cells[-1].text), _name_words(piece)) < 2:
                cells[-1].text += piece
                cells[-1].x1 = end
            else:
                cells.append(_Cell(piece, line.page, line.y, x, end))
            x = end
    return cells


def _extract_names(lines: list[_Line]) -> list[str]:
    """Split a section into names: regular "title + first name" followed by a bold surname.

    Cells wrap anywhere, even inside a surname or across pages, so a line that does not start a
    new name is joined to the cell above it. Text that belongs to no cell is dropped.
    """
    styled = len({sp.bold for line in lines for sp in line.spans}) == 2

    cells: list[_Cell] = []
    for line in lines:
        if line.text.isupper() and _name_words(line.text) >= 2:
            continue  # agenda heading such as "VECNÉ BREMENÁ" below the list
        above = _cell_above(cells, line)
        if above and not above.has_surname and _name_words(above.text) < 2:
            joins = True
        elif styled:
            # A longer bold text at the top of a page is a document title, not a wrapped surname.
            joins = line.spans[0].bold and _name_words(line.spans[0].text) <= 2
        else:
            joins = _name_words(line.text) < 2 and not _TITLE_START_RE.match(line.text)

        if not styled:
            parts = _split_unstyled(line)
            if above and joins:
                first = parts.pop(0)
                above.text += first.text
                above.page, above.y = line.page, line.y
                above.x0, above.x1 = min(above.x0, first.x0), max(above.x1, first.x1)
            cells.extend(parts)
            continue

        current = above if joins else None
        if current is None and line.spans[0].bold:
            continue
        for sp in line.spans:
            if current is None or (current.has_surname and not sp.bold):
                current = _Cell("", line.page, line.y, sp.x0, sp.x1)
                cells.append(current)
            current.text += sp.text
            current.has_surname |= sp.bold
            current.page, current.y = line.page, line.y
            current.x0, current.x1 = min(current.x0, sp.x0), max(current.x1, sp.x1)

    names = [" ".join(c.text.split()).strip(" ,;:") for c in cells]
    return [n for n in names if is_valid_person_name(n)]


def _parse_vote_block(
    block: list[_Line], *, vote_id: str, voting_pdf_url: str
) -> tuple[RawVote | None, list[str]]:
    head = block[0]
    vote_number = int(_VOTE_NUM_RE.match(head.text)[1])
    bod = ""
    result: str | None = None
    title_parts: list[str] = []
    in_title = True
    totals: dict[VoteStatus, int] = {}
    sections: dict[VoteStatus, list[_Line]] = {}
    labels: dict[VoteStatus, str] = {}
    current: VoteStatus | None = None

    for line in block[1:]:
        tally = _TALLY_RE.match(line.text)
        section = _SECTIONS.get(tally[1].casefold()) if tally else None
        if tally and tally[2]:
            in_title = False
            if section and current is None:
                totals[section[0]] = int(tally[2])
        elif section:
            in_title = False
            current, labels[section[0]] = section
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
        elif _BODY_INTRO_RE.match(line.text):
            in_title = False
        elif m_bod := _BOD_RE.match(line.text):
            bod = m_bod[1].strip()
        elif in_title:
            title_parts.append(line.text)
        if current is None:
            low = line.text.casefold()
            if "návrh bol schválený" in low:
                result = "PRIJATE"
            elif "návrh nebol schválený" in low:
                result = "NEPRIJATE"

    warnings: list[str] = []
    records: list[CouncilorVote] = []
    for status, lines in sections.items():
        names = _extract_names(lines)
        # Text between the last name and the next vote is not part of the list.
        names = names[: totals.get(status)]
        records.extend(CouncilorVote(n, status, labels[status]) for n in names)

    where = f"Vote {vote_id} (page {head.page})"
    if not records:
        return None, [f"{where} had 0 parsed councilor records"]
    for status, expected in totals.items():
        got = sum(r.status == status for r in records)
        if got != expected:
            warnings.append(f"{where}: parsed {got} x {status}, document states {expected}")

    title = " ".join(title_parts).strip(" -–") or bod or f"Hlasovanie č. {vote_number}"
    return (
        RawVote(
            vote_id=vote_id,
            vote_number=vote_number,
            title=title,
            result=result,
            source_url=f"{voting_pdf_url}#page={head.page}",
            agenda_item=f"Bod {bod}" if bod[:1].isdigit() else (bod or None),
            records=records,
        ),
        warnings,
    )


def parse_slovak_voting_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    jurisdiction_slug: str,
) -> tuple[list[RawVote], list[str]]:
    """Parse H.E.R. "HLASOVANIE POSLANCOV" PDFs, where votes flow freely across page breaks.

    Every list is checked against the totals printed in the document; mismatches become warnings.
    Councilors missing from a vote are added as absent, unless that vote has a mismatch: then
    somebody listed was not recognized and must not be reported as absent.
    """
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        lines = _read_lines(doc)

    starts = [i for i, line in enumerate(lines) if _VOTE_NUM_RE.match(line.text)]
    votes: list[RawVote] = []
    warnings: list[str] = []
    incomplete: set[str] = set()
    for idx, (start, end) in enumerate(zip(starts, [*starts[1:], len(lines)]), start=1):
        vote_number = _VOTE_NUM_RE.match(lines[start].text)[1]
        vote, vote_warnings = _parse_vote_block(
            lines[start:end],
            vote_id=f"{jurisdiction_slug}-{session_id}-{vote_number}-{idx}",
            voting_pdf_url=voting_pdf_url,
        )
        warnings.extend(vote_warnings)
        if vote:
            votes.append(vote)
            if vote_warnings:
                incomplete.add(vote.vote_id)
    return backfill_absent_councilors(votes, skip_vote_ids=incomplete), warnings


def backfill_absent_councilors(
    votes: list[RawVote], *, skip_vote_ids: Collection[str] = ()
) -> list[RawVote]:
    """Mark councilors present in other votes of the same session as NEPRITOMNY when missing."""
    roster: dict[str, str] = {}
    for v in votes:
        for r in v.records:
            roster.setdefault(name_token_key(r.councilor_name), r.councilor_name)
    enriched: list[RawVote] = []
    for v in votes:
        if v.vote_id in skip_vote_ids:
            enriched.append(v)
            continue
        present = {name_token_key(r.councilor_name) for r in v.records}
        extra = [
            CouncilorVote(councilor_name=name, status="NEPRITOMNY", raw_status="Neprítomný")
            for key, name in sorted(roster.items())
            if key not in present
        ]
        enriched.append(replace(v, records=[*v.records, *extra]))
    return enriched
