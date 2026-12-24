from __future__ import annotations

import json
from pathlib import Path

import pytest

from municipal_tracker.checks import check_data

SEATS = [f"Poslanec {chr(97 + i) * 3}" for i in range(20)]


def write_term(
    root: Path,
    *,
    sessions: int = 6,
    votes: int = 2,
    title: str = "Rozpočet",
    extra: dict[int, list[str]] | None = None,
) -> None:
    """Write one term of a council; `extra` adds names to the votes of the given sessions."""
    folder = root / "nitra" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, sessions + 1):
        names = SEATS + (extra or {}).get(number, [])
        session = {
            "session_id": str(number),
            "term_id": "2022-2026",
            "votes": [
                {
                    "vote_id": f"v{number}-{i}",
                    "title": title,
                    "records": [{"councilor_name": n, "status": "ZA"} for n in names],
                }
                for i in range(votes)
            ],
        }
        (folder / f"{number}.json").write_text(json.dumps(session), encoding="utf-8")


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    raw, published = tmp_path / "raw", tmp_path / "published"
    raw.mkdir()
    published.mkdir()
    return raw, published


def names(count: int) -> list[str]:
    return [f"Náhradník {chr(97 + i) * 3}" for i in range(count)]


def test_new_sessions_and_a_few_substitutes_are_fine(roots) -> None:
    raw, published = roots
    write_term(published)
    write_term(raw, sessions=8, extra={8: names(3)})
    assert check_data(raw, published) == []


def test_first_publish_has_nothing_to_compare(roots) -> None:
    raw, published = roots
    write_term(raw)
    assert check_data(raw, published) == []


def test_votes_lost_from_one_session_are_reported_despite_new_sessions(roots) -> None:
    raw, published = roots
    write_term(published)
    write_term(raw, sessions=9)
    path = raw / "nitra" / "sessions" / "3.json"
    session = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**session, "votes": []}), encoding="utf-8")
    assert check_data(raw, published) == ["[nitra] session 3: 2 votes published, now 0"]


def test_council_missing_from_the_new_data_is_reported(roots) -> None:
    raw, published = roots
    write_term(published, sessions=1)
    assert check_data(raw, published) == ["[nitra] session 1: 2 votes published, now 0"]


def test_results_table_in_titles_is_reported_but_long_titles_are_not(roots) -> None:
    raw, published = roots
    write_term(raw, sessions=1, title="Zmena rozpočtu " * 1000)
    assert check_data(raw, published) == []
    write_term(raw, sessions=1, title="Správa Hlasoval(a) Strana Poslanec Karta 1 Za Abel")
    assert check_data(raw, published) == ["[nitra] 2 vote titles contain page text, e.g. v1-0"]


def test_too_many_councilors_for_the_seats_are_reported(roots) -> None:
    raw, published = roots
    write_term(raw, extra={2: names(6)})
    assert check_data(raw, published) == [
        "[nitra] 2022-2026: 26 councilors, but a usual vote lists 20"
    ]


def test_source_listing_only_present_councilors_is_not_reported(roots) -> None:
    raw, published = roots
    write_term(raw)
    for number in range(2, 6):
        path = raw / "nitra" / "sessions" / f"{number}.json"
        session = json.loads(path.read_text(encoding="utf-8"))
        for vote in session["votes"]:
            vote["records"] = vote["records"][:14]
        path.write_text(json.dumps({**session, "absences_inferred": True}), encoding="utf-8")
    assert check_data(raw, published) == []


def test_jump_in_councilors_counts_only_once_the_term_is_established(roots) -> None:
    raw, published = roots
    write_term(raw, extra={2: names(4)})
    write_term(published, sessions=4)
    assert check_data(raw, published) == []
    write_term(published, sessions=5)
    assert check_data(raw, published) == ["[nitra] 2022-2026: 20 councilors published, now 24"]
