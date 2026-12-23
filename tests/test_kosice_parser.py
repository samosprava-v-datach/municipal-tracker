from __future__ import annotations

from municipal_tracker.scrapers.kosice import (
    build_kosice_sessions_for_term,
    normalize_ke_status,
    parse_ke_date,
)


def test_parse_ke_date_and_status() -> None:
    assert parse_ke_date("23.11.2026") == "2026-11-23"
    assert parse_ke_date("2026-11-23") == "2026-11-23"
    assert parse_ke_date(None) is None

    assert normalize_ke_status("ZA")[0] == "ZA"
    assert normalize_ke_status("PROTI")[0] == "PROTI"
    assert normalize_ke_status("ZDRŽAL SA")[0] == "ZDRZAL_SA"
    assert normalize_ke_status("NEHLASOVAL")[0] == "NEHLASOVAL"
    assert normalize_ke_status("NEPRÍTOMNÝ")[0] == "NEPRITOMNY"
    assert normalize_ke_status(None)[0] is None


def test_build_kosice_sessions_for_term() -> None:
    rows = [
        {
            "zasadnutie_cislo": "1",
            "zasadnutie_nazov": "Ustanovujúce zasadnutie",
            "bod_cislo": "7.",
            "bod_nazov": "Voľba návrhovej komisie",
            "hlasovanie_cislo": "1",
            "hlasovanie_poznamka": None,
            "hlasovanie_kategoria": "Uznesenie",
            "hlasovanie_datum": "23.11.2026",
            "poslanec_meno": "Marcel",
            "poslanec_priezvisko": "Vrchota",
            "poslanec_klub": "Koalícia PS, Demokrati, Za ľudí, SaS, OKS",
            "poslanec_hlasoval": "ZA",
        },
        {
            "zasadnutie_cislo": "1",
            "zasadnutie_nazov": "Ustanovujúce zasadnutie",
            "bod_cislo": "7.",
            "bod_nazov": "Voľba návrhovej komisie",
            "hlasovanie_cislo": "1",
            "hlasovanie_poznamka": None,
            "hlasovanie_kategoria": "Uznesenie",
            "hlasovanie_datum": "23.11.2026",
            "poslanec_meno": "František",
            "poslanec_priezvisko": "Ténai",
            "poslanec_klub": "Za naše Košice",
            "poslanec_hlasoval": "NEPRÍTOMNÝ",
        },
    ]
    built, cs = build_kosice_sessions_for_term(term_id="2026-2030", rows=rows)
    assert len(built) == 1
    assert len(cs) == 2
    _, session = next(iter(built.values()))
    assert session.session_date == "2026-11-23"
    assert len(session.votes) == 1
    v = session.votes[0]
    assert v.agenda_item == "Bod 7. Voľba návrhovej komisie"
    assert [(r.councilor_name, r.status) for r in v.records] == [
        ("Marcel Vrchota", "ZA"),
        ("František Ténai", "NEPRITOMNY"),
    ]
