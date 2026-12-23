from __future__ import annotations

import re

import pymupdf

from ..models import CouncilorVote, RawVote, VoteStatus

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
    r"\b(?:mgr|ing|phd|mudr|judr|rndr|phdr|paeddr|bc|doc|prof|dr|csc|mba|mph|arch|art|ll|m|dac|mvdr|thdr|rsdr|paed)\b\.?",
    re.I,
)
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
    without_titles = _TITLES_STRIP_RE.sub(" ", s)
    words = [w for w in re.findall(r"[^\W\d_]+", without_titles, re.U) if len(w) >= 2]
    if len(words) < 2 or len(words) > 4:
        return False
    # Every Slovak first/last name token starts with an uppercase letter (not lowercase prose)
    return all(w[0].isupper() for w in words)


def extract_names_from_spans(spans: list[dict[str, object]]) -> list[str]:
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
                abs(float(nxt["x"]) - float(cur["x"])) <= 20.0
                and 0.0 < (float(nxt["y"]) - float(cur["y"])) <= 16.0
            )
            nxt_is_bold = bool(nxt["is_bold"])
            cur_is_bold = bool(cur["is_bold"])
            if (same_row or wrapped_below) and not cur_is_bold and nxt_is_bold:
                candidate = f"{txt} {str(nxt['text']).strip()}"
                # Check if post-nominal title like ", PhD." follows on same row
                step = 2
                if i + 2 < len(ordered):
                    nxt2 = ordered[i + 2]
                    t2 = str(nxt2["text"]).strip()
                    if abs(float(nxt2["y"]) - float(nxt["y"])) <= 10.0 and t2.startswith(","):
                        candidate = f"{candidate}{t2}"
                        step = 3
                if is_valid_person_name(candidate):
                    names.append(" ".join(candidate.replace("\xa0", " ").split()).strip(" ,;:"))
                i += step
                continue
        if is_valid_person_name(txt):
            names.append(" ".join(txt.replace("\xa0", " ").split()).strip(" ,;:"))
        i += 1
    return names


def parse_slovak_voting_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    jurisdiction_slug: str,
) -> tuple[list[RawVote], list[str]]:
    """Parse standard Slovak municipal 'HLASOVANIE POSLANCOV' PDFs (1 vote per page).

    Used by Trenčín, Banská Bystrica, Žilina, and Nitra.
    """
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    votes: list[RawVote] = []
    warnings: list[str] = []

    for page_idx, page in enumerate(doc, start=1):
        full_text = page.get_text("text")
        low_full = full_text.casefold()
        if "hlasovali nasledovne" not in low_full and "číslo hlasovania:" not in low_full:
            continue

        m_vnum = _VOTE_NUM_RE.search(full_text)
        vote_num = int(m_vnum.group(1)) if m_vnum else (len(votes) + 1)
        vote_id = f"{jurisdiction_slug}-{session_id}-{vote_num}-{page_idx}"

        m_bod = _BOD_RE.search(full_text)
        bod_line = m_bod.group(1).strip() if m_bod else ""

        lines_plain = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
        vtitle = bod_line or f"Hlasovanie č. {vote_num}"
        for li, ln in enumerate(lines_plain):
            low_ln = ln.casefold()
            if low_ln.startswith("číslo bodu:") and li + 1 < len(lines_plain):
                nxt_ln = lines_plain[li + 1]
                if not nxt_ln.casefold().startswith(
                    ("poslanci mestského", "poslanci zastupiteľstva")
                ):
                    vtitle = nxt_ln
                break
            if low_ln.startswith(("poslanci mestského", "poslanci zastupiteľstva")) and li > 0:
                prev_ln = lines_plain[li - 1]
                if not prev_ln.casefold().startswith(
                    ("číslo ", "hlasovani", "mestské zastupiteľstvo", "zastupiteľstvo")
                ):
                    vtitle = prev_ln
                break

        result: str | None = None
        if "návrh bol schválený" in low_full:
            result = "PRIJATE"
        elif "návrh nebol schválený" in low_full:
            result = "NEPRIJATE"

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

        summary_end_y = 0.0
        for sp in sorted(all_spans, key=lambda s: float(s["y"])):
            low = str(sp["text"]).casefold()
            if low.startswith("prítomní:"):
                summary_end_y = float(sp["y"])
            elif summary_end_y > 0 and (
                low.startswith("návrh bol") or low.startswith("návrh nebol")
            ):
                summary_end_y = float(sp["y"])
                break

        body_spans = sorted(
            [sp for sp in all_spans if float(sp["y"]) > summary_end_y + 4.0],
            key=lambda s: (round(float(s["y"]) / 8.0), float(s["x"])),
        )

        section_spans: dict[VoteStatus, list[dict[str, object]]] = {}
        section_raw: dict[VoteStatus, str] = {}
        current_status: VoteStatus | None = None

        for sp in body_spans:
            low = str(sp["text"]).casefold()
            if (
                any(pat in low for pat in _NOISE_PATTERNS)
                or low.startswith("číslo hlasovania:")
                or low.startswith(("poslanci mestského", "poslanci zastupiteľstva"))
                or float(sp["y"]) > 770.0
            ):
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
            for name in extract_names_from_spans(sp_list):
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

        agenda_item = (
            f"Bod {bod_line}" if bod_line and bod_line[0].isdigit() else (bod_line or None)
        )
        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=vote_num,
                title=vtitle,
                result=result,
                source_url=f"{voting_pdf_url}#page={page_idx}",
                agenda_item=agenda_item,
                material_url=None,
                records=records,
            )
        )

    return votes, warnings


def backfill_absent_councilors(votes: list[RawVote]) -> list[RawVote]:
    """Mark councilors present in other votes of the same session as NEPRITOMNY when missing."""
    all_names = sorted({r.councilor_name for v in votes for r in v.records})
    if not all_names:
        return votes
    enriched: list[RawVote] = []
    for v in votes:
        present = {r.councilor_name for r in v.records}
        extra = [
            CouncilorVote(
                councilor_name=nm,
                status="NEPRITOMNY",
                raw_status="Neprítomný",
            )
            for nm in all_names
            if nm not in present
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
    return enriched
