from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.kosice import (
    KosiceScraper,
    _vote_title,
    build_kosice_sessions_for_term,
    normalize_ke_status,
    parse_ke_date,
)


def test_parse_ke_date_and_status() -> None:
    assert parse_ke_date("23.11.2026") == "2026-11-23"
    assert parse_ke_date("2026-11-23") == "2026-11-23"
    assert parse_ke_date(None) is None
    # Local midnight in summer (22:00 UTC) and in winter (23:00 UTC)
    assert parse_ke_date(1568844000000) == "2019-09-19"
    assert parse_ke_date(1544396400000) == "2018-12-10"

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


def test_older_table_names_the_club_column_differently(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.kosice.sk":
            return httpx.Response(200)
        columns = request.url.params["outFields"].split(",")
        if "2018_-_2022" not in str(httpx.URL(request.url).path):
            return httpx.Response(200, json={"features": []})
        if "poslanec_klub" in columns:
            return httpx.Response(200, json={"error": {"code": 400}})
        row = {
            "zasadnutie_cislo": 9,
            "zasadnutie_nazov": "IX. zasadnutie MZ",
            "hlasovanie_cislo": 8,
            "hlasovanie_datum": 1568844000000,
            "poslanec_meno": "Vladimír ",
            "poslanec_priezvisko": "Saxa",
            "poslanecky_klub": "Pre Košičanov",
            "poslanec_hlasoval": "ZA",
        }
        return httpx.Response(200, json={"features": [{"attributes": row}]})

    scraper = KosiceScraper(JURISDICTIONS["kosice"], tmp_path)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        (stub,) = scraper.discover_sessions(client)
        (councilor,) = scraper.fetch_councilors(client)
    assert (stub.session_id, stub.session_date) == ("2018-2022-z9", "2019-09-19")
    assert (councilor.full_name, councilor.group) == ("Vladimír Saxa", "Pre Košičanov")


def test_portal_error_is_not_mistaken_for_an_empty_table(tmp_path: Path) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"error": {"code": 400}})
    )
    with httpx.Client(transport=transport) as client, pytest.raises(RuntimeError, match="ArcGIS"):
        KosiceScraper(JURISDICTIONS["kosice"], tmp_path).discover_sessions(client)


@pytest.mark.parametrize(
    ("note", "category", "title"),
    [
        ("64.2", "Uznesenie", "Uznesenie - 64.2"),
        ("- 3..", "Uznesenie", "Uznesenie - 3.."),
        ("podľa návrhu p. Špaka", "Uznesenie", "podľa návrhu p. Špaka"),
        ("", "Uznesenie", "Uznesenie"),
        ("2.", "", "2."),
    ],
)
def test_a_note_without_words_is_shown_after_its_category(note, category, title) -> None:
    assert _vote_title(note, category) == title
