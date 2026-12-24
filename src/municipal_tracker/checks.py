"""Checks of collected data against the published data, run before publishing."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from .processing import load_sessions, name_token_key

# Headings of the ballot table and the footer of the voting software. Length says nothing: some
# councils put a whole budget in the title.
PAGE_TEXT_RE = re.compile(
    r"strana\s+poslanec|poslanec\s+karta|hlasoval\(a\)|h\.e\.r\.\s+systém", re.I
)
# Substitutes make a term have up to 1.1 councilors per seat, wrongly read names far more.
MAX_COUNCILORS_PER_SEAT = 1.25
# Early sessions of a term may lack some councilors, so later ones can add many at once.
MIN_SESSIONS_TO_COMPARE = 5
MAX_COUNCILOR_CHANGE = 3


def _councilors_by_term(sessions: list[dict]) -> dict[str, set[str]]:
    names: dict[str, set[str]] = defaultdict(set)
    for s in sessions:
        for v in s["votes"]:
            names[s["term_id"]].update(r["councilor_name"] for r in v["records"])
    return {term: {name_token_key(n) for n in found} for term, found in names.items()}


def _check_titles(sessions: list[dict]) -> list[str]:
    bad = [
        v["vote_id"]
        for s in sessions
        for v in s["votes"]
        if PAGE_TEXT_RE.search(f"{v.get('agenda_item') or ''} {v.get('title') or ''}")
    ]
    return [f"{len(bad)} vote titles contain page text, e.g. {bad[0]}"] if bad else []


def _check_councilors_per_seat(sessions: list[dict]) -> list[str]:
    rosters: dict[str, list[int]] = defaultdict(list)
    for s in sessions:
        rosters[s["term_id"]].extend(len(v["records"]) for v in s["votes"])
    problems = []
    for term, people in _councilors_by_term(sessions).items():
        seats = median(rosters[term])
        if len(people) > seats * MAX_COUNCILORS_PER_SEAT:
            problems.append(f"{term}: {len(people)} councilors, but a usual vote lists {seats:g}")
    return problems


def _compare(sessions: list[dict], published: list[dict]) -> list[str]:
    problems = []
    votes = {s["session_id"]: len(s["votes"]) for s in sessions}
    for s in published:
        before, now = len(s["votes"]), votes.get(s["session_id"], 0)
        if now < before:
            problems.append(f"session {s['session_id']}: {before} votes published, now {now}")

    session_counts = Counter(s["term_id"] for s in published if s["votes"])
    people = _councilors_by_term(sessions)
    for term, before in _councilors_by_term(published).items():
        now = people.get(term, set())
        if (
            session_counts[term] >= MIN_SESSIONS_TO_COMPARE
            and abs(len(now) - len(before)) > MAX_COUNCILOR_CHANGE
        ):
            problems.append(f"{term}: {len(before)} councilors published, now {len(now)}")
    return problems


def check_data(raw_root: Path, published_root: Path) -> list[str]:
    """Return problems that suggest wrongly read data; no problems means safe to publish.

    `published_root` holds the raw data of the live site, and is empty before the first publish.
    """
    roots = (raw_root, published_root)
    slugs = sorted({p.parent.name for root in roots for p in root.glob("*/sessions")})
    problems = []
    for slug in slugs:
        sessions = load_sessions(slug, raw_root / slug)
        published = load_sessions(slug, published_root / slug)
        found = [
            *_check_titles(sessions),
            *_check_councilors_per_seat(sessions),
            *_compare(sessions, published),
        ]
        problems.extend(f"[{slug}] {problem}" for problem in found)
    return problems
