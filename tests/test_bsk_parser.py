from __future__ import annotations

import pytest

from municipal_tracker.models import RawSession
from municipal_tracker.scrapers.bsk import (
    build_bsk_sessions_for_period,
    normalize_bsk_vote_value,
    parse_bsk_councilors,
)


def test_normalize_bsk_vote_value() -> None:
    assert normalize_bsk_vote_value("aye") == ("ZA", "Za")
    assert normalize_bsk_vote_value("no") == ("PROTI", "Proti")
    assert normalize_bsk_vote_value("abstained") == ("ZDRZAL_SA", "Zdržal sa")
    assert normalize_bsk_vote_value("not_voting") == ("NEHLASOVAL", "Nehlasoval")
    assert normalize_bsk_vote_value("missing") == ("NEPRITOMNY", "Neprítomný")
    assert normalize_bsk_vote_value("other")[0] is None


def test_build_bsk_sessions_and_councilors() -> None:
    meeting_url = "https://zastupitelstvo.bratislavskykraj.sk/zasadnutia/2026-2030/i-zasadnutie/"
    agenda_url = f"{meeting_url}#bod-1"

    built = build_bsk_sessions_for_period(
        period="2026-2030",
        meetings=[
            {
                "identifier": meeting_url,
                "url": meeting_url,
                "title": "I. zasadnutie Zastupiteľstva BSK",
                "number": "1",
                "date": "2026-12-04",
                "body_type": "council",
                "body_name": "Zastupiteľstvo BSK",
                "video_url": "https://youtube.com/watch?v=test",
            }
        ],
        program=[
            {
                "identifier": agenda_url,
                "item_number": "1",
                "title": "Návrh rozpočtu BSK",
            }
        ],
        documents=[
            {
                "document_type": "minutes",
                "owner_type": "meeting",
                "owner_identifier": meeting_url,
                "url": "https://zastupitelstvo.bratislavskykraj.sk/d/MIN1/",
            },
            {
                "document_type": "main_material",
                "owner_type": "agenda_item",
                "owner_identifier": agenda_url,
                "url": "https://zastupitelstvo.bratislavskykraj.sk/d/MAT1/",
            },
        ],
        votes=[
            {
                "identifier": "urn:bsk:digitalne-zastupitelstvo:hlasovanie:3824",
                "meeting_identifier": meeting_url,
                "agenda_item_identifier": agenda_url,
                "title": "Návrh rozpočtu BSK",
                "result": "accepted",
            }
        ],
        ballots=[
            {
                "vote_identifier": "urn:bsk:digitalne-zastupitelstvo:hlasovanie:3824",
                "person_name": "Bc. Miroslava Bátovská",
                "vote_value": "aye",
            },
            {
                "vote_identifier": "urn:bsk:digitalne-zastupitelstvo:hlasovanie:3824",
                "person_name": "PhDr. Matúš Baráth PhD.",
                "vote_value": "missing",
            },
        ],
    )
    assert len(built) == 1
    _, session = next(iter(built.values()))
    assert session.term_id == "2026-2030"
    assert session.minutes_url == "https://zastupitelstvo.bratislavskykraj.sk/d/MIN1/"
    assert len(session.votes) == 1
    v = session.votes[0]
    assert v.agenda_item == "Bod 1: Návrh rozpočtu BSK"
    assert v.material_url == "https://zastupitelstvo.bratislavskykraj.sk/d/MAT1/"
    assert v.result == "PRIJATE"
    assert [(r.councilor_name, r.status) for r in v.records] == [
        ("Bc. Miroslava Bátovská", "ZA"),
        ("PhDr. Matúš Baráth PhD.", "NEPRITOMNY"),
    ]

    cs = parse_bsk_councilors(
        [
            {
                "identifier": "urn:bsk:osoba:85",
                "name": "Bc. Miroslava Bátovská",
                "electoral_district": "MČ BA – Staré Mesto",
                "profile_url": "https://zastupitelstvo.bratislavskykraj.sk/poslanci/miroslava-batovska/",
            }
        ],
        period="2026-2030",
    )
    assert len(cs) == 1
    assert cs[0].group == "MČ BA – Staré Mesto"


_COUNCIL = [
    "Andrej Kovarík",
    "Dušan Pekár",
    "Jana Hrehorová",
    "Juraj Pátek",
    "Katarína Augustinič",
    "Peter Buzáš",
]


def _build_session(
    number: str,
    votes: list[tuple[list[str], int, int, int]],
    *,
    council_after: list[str] = _COUNCIL,
    documents: list[dict[str, object]] | None = None,
) -> RawSession:
    """Build a session from (who voted for, present, absent, not voting) of each vote.

    The sessions before and after it have a vote that lists every councilor.
    """
    everyone = len(_COUNCIL)
    sessions = {
        "2020-09-11": [(_COUNCIL, everyone, 0, 0)],
        "2020-11-11": votes,
        "2021-02-12": [(council_after, everyone, 0, 0)],
    }
    built = build_bsk_sessions_for_period(
        period="2017-2022",
        meetings=[
            {"identifier": date, "date": date, "number": number if votes is v else "0"}
            for date, v in sessions.items()
        ],
        program=[],
        documents=documents or [],
        votes=[
            {
                "identifier": f"{date}:{i}",
                "meeting_identifier": date,
                "deputies_total": everyone,
                "present_count": present,
                "missing_count": absent,
                "not_voting_count": not_voting,
            }
            for date, v in sessions.items()
            for i, (_, present, absent, not_voting) in enumerate(v)
        ],
        ballots=[
            {"vote_identifier": f"{date}:{i}", "person_name": name, "vote_value": "aye"}
            for date, v in sessions.items()
            for i, (names, *_) in enumerate(v)
            for name in names
        ],
    )
    return built["2020-11-11"][1]


def _added(session: RawSession, vote: int = 0) -> dict[str, tuple[str, str]]:
    return {
        r.councilor_name: (r.status, r.raw_status)
        for r in session.votes[vote].records
        if r.status != "ZA"
    }


ABSENT = ("NEPRITOMNY", "Neprítomný")
NOT_VOTING = ("NEHLASOVAL", "Nehlasoval")
UNCLEAR = ("NEHLASOVAL", "Nehlasoval alebo neprítomný (záznam to nerozlišuje)")


@pytest.mark.parametrize(
    ("present", "absent", "not_voting", "expected"),
    [
        (4, 2, 0, ABSENT),
        (6, 0, 2, NOT_VOTING),
        (5, 1, 1, UNCLEAR),
        (0, 0, 0, UNCLEAR),  # an error of the source, four councilors voted
    ],
)
def test_councilors_without_a_ballot_get_the_status_that_the_totals_prove(
    present, absent, not_voting, expected
) -> None:
    session = _build_session("99", [(_COUNCIL[:4], present, absent, not_voting)])
    assert _added(session) == {"Katarína Augustinič": expected, "Peter Buzáš": expected}
    assert len(session.warnings) == (expected == UNCLEAR)
    if expected == UNCLEAR:
        assert session.warnings[0].startswith("2 ballots")


def test_minutes_beat_the_printed_totals() -> None:
    # Vote 4 of session 21: the totals make everybody absent who did not vote, but Juraj Pátek
    # asked for help with the voting system during the vote
    voted = [n for n in _COUNCIL if n not in ("Andrej Kovarík", "Juraj Pátek")]
    session = _build_session("21", [(_COUNCIL, 6, 0, 0)] * 3 + [(voted, 4, 2, 0)])
    assert _added(session, 3) == {"Andrej Kovarík": ABSENT, "Juraj Pátek": NOT_VOTING}

    # Session 24: Jana Hrehorová was excused until vote 5, so the other one did not vote
    voted = [n for n in _COUNCIL if n not in ("Jana Hrehorová", "Peter Buzáš")]
    session = _build_session("24", [(voted, 5, 1, 1)])
    assert _added(session) == {"Jana Hrehorová": ABSENT, "Peter Buzáš": NOT_VOTING}

    # A ballot of the record stays, whatever the minutes say
    assert _added(_build_session("24", [(_COUNCIL, 6, 0, 0)])) == {}


def test_nobody_is_added_when_the_council_changed_around_the_session() -> None:
    session = _build_session(
        "99", [(_COUNCIL[:4], 4, 2, 0)], council_after=[*_COUNCIL[:5], "Nový Poslanec"]
    )
    assert _added(session) == {}
    assert session.warnings == ["Vote bsk-2017-2022-0: names 4 of 6 councilors"]


def test_record_of_the_election_commission_is_not_the_minutes() -> None:
    documents = [
        {
            "document_type": "minutes",
            "owner_type": "meeting",
            "owner_identifier": "2020-11-11",
            "title": title,
            "url": url,
        }
        for title, url in [
            ("Zápisnica volebnej komisie zo dňa 16. decembra 2022", "https://bsk/d/1/"),
            ("Zápisnica z I. zasadnutia Zastupiteľstva", "https://bsk/d/2/"),
        ]
    ]
    session = _build_session("99", [(_COUNCIL, 6, 0, 0)], documents=documents)
    assert session.minutes_url == "https://bsk/d/2/"
