from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from urllib.parse import urljoin

import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorVote, RawVote, VoteStatus
from ..processing import TITLES_RE, name_token_key

_VOTE_NUM_RE = re.compile(
    r"^(?:Číslo\s+(?:aklamačného\s+)?hlasovania|Hlasovanie\s+číslo)\s*:\s*(\d+)\s*(.*)", re.I
)
_BOD_RE = re.compile(r"^(?:Číslo\s+bodu|Bod\s+číslo)\s*:\s*(.*)", re.I)
_BODY_INTRO_RE = re.compile(
    r"^Poslanci\s+(?:samosprávneho kraja|(?:mestského\s+)?zastupiteľstva)\b", re.I
)
_NOTE_RE = re.compile(r"^Poznámka\s*:\s*(.*)", re.I)
# Below a list, a bold "3." or "3. Title" opens the next agenda item, whose votes follow.
_ITEM_NUM_RE = re.compile(r"^\d+\.(?:\s+(.*))?$")
# Councilors connected by video are listed separately as "name - status".
_REMOTE_HEADING_RE = re.compile(r"^Hlasovanie poslancov vo videokonferencii", re.I)
_REMOTE_VOTE_RE = re.compile(
    r"(.+?)\s+[-–−]\s*(za|proti|zdr[žz]ala?\s+sa|nehlasovala?|nepr[íi]tomn[ýyáa])(?!\w)[\s,;]*",
    re.I,
)
_PAGE_FURNITURE_RE = re.compile(
    r"^(?:\d+(?:\s*/\s*\d+)?|strana\b.*|hlasovanie poslancov"
    r"|Page \d+ z \d+|Výsledky hlasovania|\d+\.\s?\d+\.\s?\d{4}|file:///.*"
    r"|.*H\.E\.R\..*|.*A\.S\.Partner.*)$",
    re.I,
)
# Printed at the edge of a page: its number or the date of printing. Elsewhere in a title such a
# line is text: the end of a wrapped title, or a cell of a table quoted in it.
_NUMBER_OR_DATE_RE = re.compile(r"^(?:\d+(?:\s*/\s*\d+)?|\d+\.\s?\d+\.\s?\d{4})$")
# "Za: 17" is a printed total; a bare "Za:" opens the list of councilors.
_TALLY_RE = re.compile(
    r"^((?:hlasovali\s+)?(?:za|proti)|zdr[žz]al[io]? sa|nehlasoval[io]?|pr[íi]tomn[íi]|celkom|spolu"
    r"|nepr[íi]tomn(?:[íi]|ých)|chýbali na hlasovaní)\s*:\s*(\d*)$",
    re.I,
)

# Printed at the end of a title, often wrapped. "položka" is a single item of a budget.
_RESULT_RE = re.compile(
    r"\b(?:návrh|položka)\s+(ne)?bola?\s+(?:schválen|prijat)[ýá](?!\w)", re.IGNORECASE
)

_SECTIONS: dict[str, tuple[VoteStatus, str]] = {
    "za": ("ZA", "Za"),
    "proti": ("PROTI", "Proti"),
    "zdržali sa": ("ZDRZAL_SA", "Zdržali sa"),
    "zdrzali sa": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasovali": ("NEHLASOVAL", "Nehlasovali"),
    "neprítomní": ("NEPRITOMNY", "Neprítomní"),
    "nepritomni": ("NEPRITOMNY", "Neprítomní"),
    "hlasovali za": ("ZA", "Hlasovali za"),
    "hlasovali proti": ("PROTI", "Hlasovali proti"),
    "zdržal sa": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasoval": ("NEHLASOVAL", "Nehlasovali"),
    "zdržalo sa": ("ZDRZAL_SA", "Zdržali sa"),
    "nehlasovalo": ("NEHLASOVAL", "Nehlasovali"),
    "neprítomných": ("NEPRITOMNY", "Neprítomní"),
    "chýbali na hlasovaní": ("NEPRITOMNY", "Chýbali na hlasovaní"),
}
_ROW_STATUSES: tuple[tuple[str, VoteStatus], ...] = (
    ("za", "ZA"),
    ("proti", "PROTI"),
    ("zdržal", "ZDRZAL_SA"),
    ("zdrzal", "ZDRZAL_SA"),
    ("nehlasoval", "NEHLASOVAL"),
    ("neprítomn", "NEPRITOMNY"),
    ("nepritomn", "NEPRITOMNY"),
)


def parse_row_status(text: str) -> VoteStatus | None:
    low = " ".join(text.split()).casefold()
    for prefix, status in _ROW_STATUSES:
        if low == prefix or (len(prefix) > 5 and low.startswith(prefix)):
            return status
    return None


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
# Degrees written after a name, unlike those above, or the comma before them
_TRAILING_DEGREES_RE = re.compile(
    r"\s*,\s*$|[\s,]*(?:(?:Ph\.?\s?D|CSc|DrSc|MBA|DBA|MPH|MHA|MPA|MSc|LL\.?(?:\s?M)?|M(?=\.\s*$)|Dis\.?\s?art"
    r"|B\.S\.B\.A)\b[\s.,]*)+",
    re.I,
)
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
    y: float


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


def _ends_title(text: str) -> bool:
    """Tell whether the results of a vote start here. A bare "Spolu:" may be part of a title."""
    tally = _TALLY_RE.match(text)
    if tally:
        return bool(tally[2]) or tally[1].casefold() in _SECTIONS
    return bool(_BODY_INTRO_RE.match(text))


# Some reports leave a space out and only move the next word, by 0.13 to 0.15 of the font size.
# Letters of one word are never this far apart.
_WORD_GAP = 0.1


def _span_text(span: dict) -> str:
    """Return the text of a span with the spaces that are only seen as gaps between letters."""
    text = ""
    end = None
    for char in span["chars"]:
        letter, box = char["c"], char["bbox"]
        if end is not None and not letter.isspace() and not text[-1].isspace():
            if box[0] - end > _WORD_GAP * span["size"]:
                text += " "
        text += letter
        end = box[2]
    return text


def _read_lines(doc: pymupdf.Document, *, visual_order: bool = False) -> list[_Line]:
    """Return non-empty text lines without page headers and footers.

    By default lines keep the order in which they are stored, which is normally the reading order.
    `visual_order` sorts them from the top of the page instead.
    """

    def is_bold(span: dict) -> bool:
        return "bold" in span["font"].lower() or bool(span["flags"] & 16)

    found: list[tuple[int, str, list[dict], bool]] = []
    for page_idx, page in enumerate(doc, start=1):
        for block in page.get_text("rawdict")["blocks"]:
            for line in block.get("lines", []):
                for sp in line["spans"]:
                    sp["text"] = _span_text(sp)
                text = " ".join("".join(sp["text"] for sp in line["spans"]).split())
                if text:
                    spans = [s for s in line["spans"] if s["text"].strip()]
                    in_margin = not 0.04 < spans[0]["bbox"][1] / page.rect.height < 0.91
                    found.append((page_idx, text, spans, in_margin))
    if visual_order:
        found.sort(key=lambda ln: (ln[0], round(ln[2][0]["bbox"][1]), ln[2][0]["bbox"][0]))

    lines: list[tuple[int, str, list[dict]]] = []
    in_title = False
    for page_idx, text, spans, in_margin in found:
        if _VOTE_NUM_RE.match(text) or (_ITEM_NUM_RE.match(text) and is_bold(spans[0])):
            in_title = True
        elif _ends_title(text):
            in_title = False
        elif _PAGE_FURNITURE_RE.match(text):
            if in_margin or not in_title or not _NUMBER_OR_DATE_RE.match(text):
                continue
        lines.append((page_idx, text, spans))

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
                    sp["bbox"][1],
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


def _take_degrees(cell: _Cell, sp: _Span) -> _Span | None:
    """Add the degrees that a span starts with to the complete name before it, return the rest."""
    m = _TRAILING_DEGREES_RE.match(sp.text)
    if not m or not (cell.has_surname or _name_words(cell.text) >= 2):
        return sp
    rest = sp.text[m.end() :]
    # Some lists print "MBA Peter Hošták", so only a comma tells whose degree it is.
    if rest and not cell.text.rstrip().endswith(",") and not m[0].lstrip().startswith(","):
        return sp
    x = sp.x0 + (sp.x1 - sp.x0) * m.end() / len(sp.text)
    cell.text += f" {m[0]}"
    cell.x0, cell.x1 = min(cell.x0, sp.x0), max(cell.x1, x)
    return replace(sp, text=rest, x0=x) if rest else None


def _split_unstyled(line: _Line) -> list[_Cell]:
    """Split a line without bold surnames into cells, which may share a single text span."""
    cells: list[_Cell] = []
    for sp in line.spans:
        width = (sp.x1 - sp.x0) / len(sp.text)
        x = sp.x0
        for piece in _CELL_BOUNDARY_RE.split(sp.text):
            end = x + width * len(piece)
            previous = cells[-1].text if cells else ""
            # "JUDr." after a complete name belongs to the next one, except in "Sova Roman, Ing."
            starts_name = _name_words(piece) >= 2 or (
                _TITLE_START_RE.match(piece.lstrip()) and not previous.rstrip().endswith(",")
            )
            if cells and not (starts_name and _name_words(previous) >= 2):
                cells[-1].text += piece
                cells[-1].x1 = end
            else:
                cells.append(_Cell(piece, line.page, line.y, x, end))
            x = end
    return cells


def _split_unstyled_names(spans: list[_Span]) -> list[_Span]:
    """Separate a name whose surname is not bold from the next cell in the same span."""
    parts: list[_Span] = []
    for sp in spans:
        if not sp.bold:
            for m in _TITLE_START_RE.finditer(sp.text):
                if _name_words(sp.text[: m.start()]) >= 2:
                    x = sp.x0 + (sp.x1 - sp.x0) * m.start() / len(sp.text)
                    parts.append(replace(sp, text=sp.text[: m.start()], x1=x))
                    sp = replace(sp, text=sp.text[m.start() :], x0=x)
                    break
        parts.append(sp)
    return parts


def _extract_names(lines: list[_Line]) -> list[str]:
    """Split a section into names: regular "title + first name" followed by a bold surname.

    Cells wrap anywhere, even inside a surname or across pages, so a line that does not start a
    new name is joined to the cell above it. Text that belongs to no cell is dropped.
    """
    regular = [line for line in lines if not line.spans[0].bold]
    if regular and all(_name_words(line.text) >= 2 for line in regular):
        if not any(sp.bold for line in regular for sp in line.spans):
            lines = regular  # names are not styled here, so bold text is the next agenda item
    styled = len({sp.bold for line in lines for sp in line.spans}) == 2

    cells: list[_Cell] = []
    for line in lines:
        if line.text.isupper() and _name_words(line.text) >= 2:
            continue  # agenda heading such as "VECNÉ BREMENÁ" below the list
        if line.text in {"-", "–"}:
            continue  # left over below the list from the next title
        above = _cell_above(cells, line)
        if above and (rest := _take_degrees(above, line.spans[0])) is not line.spans[0]:
            above.page, above.y = line.page, line.y
            spans = [rest, *line.spans[1:]] if rest else line.spans[1:]
            if not spans:
                continue
            line = replace(line, spans=spans, text=" ".join("".join(s.text for s in spans).split()))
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
        for sp in _split_unstyled_names(line.spans):
            if current and not sp.bold and (sp := _take_degrees(current, sp)) is None:
                continue
            if current is None or (current.has_surname and not sp.bold):
                current = _Cell("", line.page, sp.y, sp.x0, sp.x1)
                cells.append(current)
            current.text += sp.text
            current.has_surname |= sp.bold or _name_words(sp.text) >= 2
            current.page, current.y = line.page, sp.y
            current.x0, current.x1 = min(current.x0, sp.x0), max(current.x1, sp.x1)

    names = [" ".join(c.text.split()).replace(" ,", ",").strip(" ,;:") for c in cells]
    return [n for n in names if is_valid_person_name(n)]


def _parse_vote_block(
    block: list[_Line], *, vote_id: str, voting_pdf_url: str, item_title: str = ""
) -> tuple[RawVote | None, list[str]]:
    head = block[0]
    vote_number = int(_VOTE_NUM_RE.match(head.text)[1])
    bod = ""
    head_lines: list[str] = []
    note = ""
    remote: list[str] | None = None
    heading_rest = _VOTE_NUM_RE.match(head.text)[2].strip(" -–")
    title_parts = [heading_rest] if " " in heading_rest else []
    in_title = True
    totals: dict[VoteStatus, int] = {}
    sections: dict[VoteStatus, list[_Line]] = {}
    labels: dict[VoteStatus, str] = {}
    current: VoteStatus | None = None

    for line in block[1:]:
        tally = _TALLY_RE.match(line.text)
        section = _SECTIONS.get(tally[1].casefold()) if tally else None
        if _REMOTE_HEADING_RE.match(line.text):
            remote = []
        elif remote is not None:
            remote.append(line.text)
        elif tally and tally[2]:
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
        elif m_note := _NOTE_RE.match(line.text):
            note = m_note[1].strip()
        elif in_title:
            title_parts.append(line.text)
        if current is None:
            head_lines.append(line.text)

    result: str | None = None
    for m_result in _RESULT_RE.finditer(" ".join(head_lines)):
        result = "NEPRIJATE" if m_result[1] else "PRIJATE"

    warnings: list[str] = []
    records: list[CouncilorVote] = []
    for status, lines in sections.items():
        names = _extract_names(lines)
        # Text between the last name and the next vote is not part of the list.
        names = names[: totals.get(status)]
        records.extend(CouncilorVote(n, status, labels[status]) for n in names)

    for name, label in _REMOTE_VOTE_RE.findall(" ".join(remote or [])):
        name, status = name.strip(" ,;:"), parse_row_status(label)
        if not status or not is_valid_person_name(name):
            continue
        key = name_token_key(name)
        # The voting system lists some remote councilors as not voting; the stated vote is valid.
        listed = len(records)
        records = [
            r
            for r in records
            if r.status != "NEHLASOVAL" or name_token_key(r.councilor_name) != key
        ]
        if "NEHLASOVAL" in totals:
            totals["NEHLASOVAL"] -= listed - len(records)
        if key not in {name_token_key(r.councilor_name) for r in records}:
            records.append(CouncilorVote(name, status, label))

    where = f"Vote {vote_id} (page {head.page})"
    if not records:
        return None, [f"{where} had 0 parsed councilor records"]
    for status, expected in totals.items():
        got = sum(r.status == status for r in records)
        if got != expected:
            warnings.append(f"{where}: parsed {got} x {status}, document states {expected}")

    if item_title and note:
        item_title = f"{item_title} — {note}"
    title = (
        " ".join(title_parts).strip(" -–") or item_title or bod or f"Hlasovanie č. {vote_number}"
    )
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


def _split_votes(lines: list[_Line]) -> list[tuple[str, list[_Line]]]:
    """Cut a document into (agenda item title, lines of one vote)."""
    starts = [i for i, line in enumerate(lines) if _VOTE_NUM_RE.match(line.text)]
    item = ""
    blocks: list[tuple[str, list[_Line]]] = []
    for start, end in zip([0, *starts], [*starts, len(lines)]):
        chunk = lines[start:end]
        listing = next(
            (
                i
                for i, ln in enumerate(chunk)
                if (m := _TALLY_RE.match(ln.text)) and not m[2] and m[1].casefold() in _SECTIONS
            ),
            None if start or 0 in starts else 0,
        )
        cut = next(
            (
                i
                for i, ln in enumerate(chunk)
                if listing is not None
                and i >= listing
                and _ITEM_NUM_RE.match(ln.text)
                and ln.spans[0].bold
            ),
            len(chunk),
        )
        if chunk and _VOTE_NUM_RE.match(chunk[0].text):
            blocks.append((item, chunk[:cut]))
        if cut < len(chunk):
            first = _ITEM_NUM_RE.match(chunk[cut].text)[1] or ""
            item = " ".join([first, *(ln.text for ln in chunk[cut + 1 :])]).strip()
    return blocks


def _parse_document(
    lines: list[_Line], *, url: str, id_prefix: str, first_index: int
) -> tuple[list[tuple[RawVote, bool]], list[str], int]:
    """Return (vote, matches the printed totals) pairs, warnings and the last index used."""
    blocks = _split_votes(lines)
    warnings: list[str] = []
    printed = sum(bool(_BODY_INTRO_RE.match(line.text)) for line in lines)
    if printed > len(blocks) or not blocks:
        warnings.append(f"{url}: recognized {len(blocks)} votes, document contains {printed}")
    votes: list[tuple[RawVote, bool]] = []
    for idx, (item_title, block) in enumerate(blocks, start=first_index):
        number = _VOTE_NUM_RE.match(block[0].text)[1]
        vote, vote_warnings = _parse_vote_block(
            block,
            vote_id=f"{id_prefix}-{number}-{idx}",
            voting_pdf_url=url,
            item_title=item_title,
        )
        warnings.extend(vote_warnings)
        if vote:
            votes.append((vote, not vote_warnings))
    return votes, warnings, first_index + len(blocks) - 1


def parse_slovak_voting_pdfs(
    documents: Iterable[tuple[str, bytes]], *, session_id: str, jurisdiction_slug: str
) -> tuple[list[RawVote], list[str]]:
    """Parse the H.E.R. "HLASOVANIE POSLANCOV" PDFs (url, content) of one session.

    Votes flow freely across page breaks. Every list is checked against the totals printed in the
    document; mismatches become warnings. Councilors missing from a vote are added as absent,
    unless that vote has a mismatch: then somebody listed was not recognized and must not be
    reported as absent.
    """
    votes: list[RawVote] = []
    warnings: list[str] = []
    incomplete: set[str] = set()
    seen: set[tuple[int, frozenset[tuple[str, str]]]] = set()
    count = 0
    for url, content in documents:
        context = {
            "url": url,
            "id_prefix": f"{jurisdiction_slug}-{session_id}",
            "first_index": count + 1,
        }
        with pymupdf.open(stream=content, filetype="pdf") as doc:
            parsed, doc_warnings, last = _parse_document(_read_lines(doc), **context)
            if doc_warnings:
                # Some files store parts of a page out of order; the printed totals tell.
                retry = _parse_document(_read_lines(doc, visual_order=True), **context)
                if len(retry[1]) < len(doc_warnings):
                    parsed, doc_warnings, last = retry
        warnings.extend(doc_warnings)
        count = last
        for vote, complete in parsed:
            ballots = frozenset((r.councilor_name, r.status) for r in vote.records)
            if (vote.vote_number, ballots) in seen:
                continue  # the same results published in two files
            seen.add((vote.vote_number, ballots))
            votes.append(vote)
            if not complete:
                incomplete.add(vote.vote_id)
    return backfill_absent_councilors(votes, skip_vote_ids=incomplete), warnings


def parse_slovak_voting_pdf(
    pdf_bytes: bytes, *, session_id: str, voting_pdf_url: str, jurisdiction_slug: str
) -> tuple[list[RawVote], list[str]]:
    """Parse a session published as a single PDF; see parse_slovak_voting_pdfs."""
    return parse_slovak_voting_pdfs(
        [(voting_pdf_url, pdf_bytes)], session_id=session_id, jurisdiction_slug=jurisdiction_slug
    )


_TABLE_HEAD_RE = re.compile(
    r"Výsledok hlasovania\s*č\.\s*(\d+)\s*-\s*bod\s*č\.\s*([^-]*?)\s*-\s*(.+)", re.I
)
# The time of a ballot, which some reports print in one cell with the degree of the councilor.
_TABLE_TIME_RE = re.compile(r"\s*\b[A-Z][a-z]{2} \d+; \d{4} [\d:]+$")
_TABLE_NOISE_RE = re.compile(r"^(?:\d+|osobne|Hlasovanie\s*č\..*|[A-Z][a-z]{2} \d+; .*)$")


def parse_vote_table_pdf(
    pdf_bytes: bytes, *, session_id: str, voting_pdf_url: str, jurisdiction_slug: str
) -> list[RawVote]:
    """Parse reports with one table per vote: a councilor per row, the ballot in the last column."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        lines = _read_lines(doc)
    rows: list[list[_Line]] = []
    for line in sorted(lines, key=lambda ln: (ln.page, ln.y)):
        if rows and rows[-1][0].page == line.page and line.y - rows[-1][0].y <= 4.0:
            rows[-1].append(line)
        else:
            rows.append([line])

    votes: dict[int, RawVote] = {}
    header: list[str] = []
    number, title, bod = 0, "", ""
    for row in rows:
        cells = [ln.text for ln in sorted(row, key=lambda ln: ln.spans[0].x0)]
        joined = " ".join(cells)
        if m := _TABLE_HEAD_RE.search(joined):
            number, bod, title = int(m[1]), m[2].strip("."), m[3].strip()
            continue
        status = parse_row_status(cells[-1])
        cells = [_TABLE_TIME_RE.sub("", c) for c in cells]
        name = " ".join(c for c in cells[:-1] if not _TABLE_NOISE_RE.match(c)).strip(" ,;:")
        if status is None or not is_valid_person_name(name):
            if not votes:
                header.append(joined)
            continue
        if m := re.search(r"Hlasovanie\s*č\.\s*(\d+)", joined):
            number = int(m[1])
            title = title or " — ".join(h for h in header[1:] if not h.startswith("Titul"))
        vote = votes.setdefault(
            number,
            RawVote(
                vote_id=f"{jurisdiction_slug}-{session_id}-{number}",
                vote_number=number,
                title=title or f"Hlasovanie č. {number}",
                result=None,
                source_url=f"{voting_pdf_url}#page={row[0].page}",
                agenda_item=f"Bod {bod}" if bod else None,
            ),
        )
        record = CouncilorVote(name, status, cells[-1])
        if record not in vote.records:  # some reports print a councilor twice
            vote.records.append(record)
    return list(votes.values())


def find_voting_pdf_urls(soup: BeautifulSoup, base_url: str) -> list[str]:
    """Return every linked voting PDF; a session continued on another day has several."""
    by_name: list[str] = []
    by_label: list[str] = []
    for a in soup.select("a[href$='.pdf']"):
        url = urljoin(base_url, str(a["href"]))
        if "hlasovani" in url.rsplit("/", 1)[-1].casefold():
            by_name.append(url)
        elif "hlasovani" in a.get_text().casefold():
            by_label.append(url)
    return list(dict.fromkeys(by_name or by_label))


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


def add_excused_councilors(votes: list[RawVote], excused: list[CouncilorVote]) -> list[RawVote]:
    """Record as absent the excused councilors whom the voting report does not name at all.

    The report lists only those present. Someone named in it came later, so it takes precedence.
    """
    named = {name_token_key(r.councilor_name) for v in votes for r in v.records}
    absent = [r for r in excused if name_token_key(r.councilor_name) not in named]
    return [replace(v, records=[*v.records, *absent]) for v in votes] if absent else votes
