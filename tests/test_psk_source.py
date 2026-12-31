from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers import psk
from municipal_tracker.scrapers.psk import PskScraper


def _ballots(number: int, votes: list[str], **totals: int) -> list[dict[str, str]]:
    printed = {
        "voters_aye": votes.count("ZA"),
        "voters_no": votes.count("PROTI"),
        "voters_abstained": votes.count("ZDRŽAL(A) SA"),
        "voters_not_voting": votes.count("NEHLASOVAL(A)"),
        **totals,
    }
    return [
        {
            "id_voting": str(4000 + number),
            "voting_number": str(number),
            "voting_topic_text": f"Bod {number}",
            "deputy": f"Poslanec {chr(65 + i)}",
            "vote": vote,
            **{key: str(value) for key, value in printed.items()},
        }
        for i, vote in enumerate(votes)
    ]


def _sitting(number: int, date: str, votings: int, id_sitting: int = 900) -> dict[str, str]:
    return {
        "n_sitting": str(number),
        "year": date[:4],
        "sitting_date": f"{date} 00:00:00.000",
        "id_sitting": str(id_sitting),
        "voting_count": str(votings),
    }


@pytest.fixture
def portal(tmp_path, monkeypatch):
    """Build a scraper and a client of a portal that returns at most `page_size` ballots."""
    monkeypatch.setattr(psk.time, "sleep", lambda _: None)

    def build(sittings, ballots=(), page_size=5000):
        def respond(request: httpx.Request) -> httpx.Response:
            query = json.loads(request.content)
            if request.url.path.endswith("/sitting/html"):
                rows = [s for s in sittings if s["year"] == query["year"]]
                return httpx.Response(200, json={"sittings": rows, "total": str(len(rows))})
            size = min(page_size, query["limit"])
            start = (query["page"] - 1) * size
            return httpx.Response(
                200, json={"votes": ballots[start : start + size], "total": str(len(ballots))}
            )

        client = httpx.Client(transport=httpx.MockTransport(respond))
        return PskScraper(JURISDICTIONS["psk"], tmp_path), client

    return build


def test_reads_all_ballots_when_the_portal_returns_smaller_pages(portal) -> None:
    ballots = _ballots(1, ["ZA", "PROTI", "ZA"]) + _ballots(2, ["ZA", "ZA", "NEHLASOVAL(A)"])
    scraper, client = portal([_sitting(5, "2023-04-17", 2)], ballots, page_size=2)

    session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert [len(v.records) for v in session.votes] == [3, 3]
    assert session.warnings == []


def test_finds_sessions_of_the_current_year(portal, monkeypatch) -> None:
    class NextYear(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 2, 9, tzinfo=UTC)

    monkeypatch.setattr(psk, "datetime", NextYear)
    scraper, client = portal([_sitting(4, "2027-02-08", 0), _sitting(3, "2022-12-12", 0)])

    assert [s.session_id for s in scraper.discover_sessions(client)] == ["2027-4", "2022-3"]


def test_corrects_the_wrong_date_of_session_15(portal) -> None:
    scraper, client = portal([_sitting(15, "2024-08-30", 50, id_sitting=163)])

    assert scraper.discover_sessions(client)[0].session_date == "2024-08-26"


def test_warns_about_votes_published_without_names(portal) -> None:
    scraper, client = portal([_sitting(18, "2025-02-10", 41)], _ballots(33, ["ZA", "ZA"]))

    session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert session.warnings == ["Session 2025-18: 41 votes listed, only 1 with names"]


def test_a_session_without_a_quorum_has_no_votes(portal) -> None:
    # 4 August 2026: the portal lists ballots although nobody voted
    title = "Zasadnutie nebolo uznášaniaschopné, neuskutočnilo sa žiadne hlasovanie."
    ballots = [{**row, "voting_topic_text": title} for row in _ballots(1, ["ZA", "NEHLASOVAL(A)"])]
    scraper, client = portal([_sitting(32, "2026-08-04", 0)], ballots)

    session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert (session.votes, session.warnings) == ([], [])


def test_warns_when_names_do_not_match_the_printed_totals(portal) -> None:
    ballots = _ballots(1, ["ZA", "NEHLASOVAL(A)"], voters_aye=0, voters_not_voting=2)
    scraper, client = portal([_sitting(32, "2026-08-04", 0)], ballots)

    session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert len(session.votes) == 1
    assert len(session.warnings) == 1
    assert "psk-2026-32-4001" in session.warnings[0]


def test_session_of_24_july_2026_without_a_quorum_has_no_votes(portal) -> None:
    # Its only entry has a usual title and ballots
    ballots = _ballots(1, ["ZA", "NEHLASOVAL(A)"])
    scraper, client = portal([_sitting(31, "2026-07-24", 0, id_sitting=183)], ballots)

    session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert (session.votes, session.warnings) == ([], [])
