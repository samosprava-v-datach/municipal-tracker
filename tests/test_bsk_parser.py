from __future__ import annotations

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
                "result": "approved",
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
