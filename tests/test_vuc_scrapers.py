from __future__ import annotations

import httpx

from municipal_tracker.registry import JURISDICTIONS, all_jurisdictions
from municipal_tracker.scrapers import SCRAPER_CLASSES
from municipal_tracker.scrapers.bbsk import (
    normalize_bbsk_vote,
    parse_bbsk_date,
    parse_bbsk_sessions_js,
)
from municipal_tracker.scrapers.ksk import (
    decode_arial_glyphs,
    normalize_ksk_vote,
    parse_ksk_date,
)
from municipal_tracker.scrapers.nsk import (
    NskScraper,
    _clean_nsk_councilor_entry,
    parse_nsk_date,
)
from municipal_tracker.scrapers.psk import (
    infer_psk_term,
    normalize_psk_club,
    normalize_psk_vote,
    parse_psk_ballots,
)
from municipal_tracker.scrapers.tsk import infer_tsk_term, parse_tsk_date
from municipal_tracker.scrapers.zsk import (
    normalize_zsk_vote,
    parse_zsk_date,
    parse_zsk_vote_html,
    parse_zsk_vote_xml,
)

ALL_VUC_SLUGS = {"bsk", "ttsk", "tsk", "nsk", "zsk", "bbsk", "psk", "ksk"}


def test_all_eight_vucs_registered_and_have_scrapers() -> None:
    region_slugs = {j.slug for j in all_jurisdictions() if j.level == "region"}
    assert region_slugs == ALL_VUC_SLUGS
    for slug in ALL_VUC_SLUGS:
        assert JURISDICTIONS[slug].status == "active"
        assert slug in SCRAPER_CLASSES


def test_psk_normalization_and_ballot_grouping() -> None:
    assert normalize_psk_vote("ZA")[0] == "ZA"
    assert normalize_psk_vote("PROTI")[0] == "PROTI"
    assert normalize_psk_vote("ZDRŽAL(A) SA")[0] == "ZDRZAL_SA"
    assert normalize_psk_vote("NEHLASOVAL(A)")[0] == "NEHLASOVAL"
    assert normalize_psk_vote("NEPRÍTOMNÝ(Á)")[0] == "NEPRITOMNY"
    assert normalize_psk_club("kl_KDH") == "KDH"
    assert normalize_psk_club("kl_HLAS") == "HLAS-SD"
    assert normalize_psk_club("nezaradený do žiadneho poslaneckého klubu") is None
    assert infer_psk_term("2026-12-14") == "2026-2030"
    assert infer_psk_term("2025-12-08") == "2022-2026"

    votes, warnings = parse_psk_ballots(
        [
            {
                "id_voting": "4801",
                "voting_number": "1",
                "voting_topic_text": "Schválenie programu",
                "voting_comment": "Návrh č. 1",
                "deputy": "Mgr. Igor Wzoš",
                "vote": "ZA",
            },
            {
                "id_voting": "4801",
                "voting_number": "1",
                "voting_topic_text": "Schválenie programu",
                "voting_comment": "Návrh č. 1",
                "deputy": "Ing. Peter Novák",
                "vote": "NEPRÍTOMNÝ(Á)",
            },
        ],
        session_id="2025-26",
    )
    assert not warnings
    assert len(votes) == 1
    assert votes[0].vote_number == 1
    assert len(votes[0].records) == 2
    assert {r.status for r in votes[0].records} == {"ZA", "NEPRITOMNY"}


def test_zsk_html_parser() -> None:
    assert normalize_zsk_vote("ZA")[0] == "ZA"
    assert normalize_zsk_vote("ZDRŽAL SA")[0] == "ZDRZAL_SA"
    assert normalize_zsk_vote("NEPRÍTOMNÝ")[0] == "NEPRITOMNY"
    assert parse_zsk_date("Výsledky hlasovania na zasadnutí č. 2 – 14. 12. 2026") == "2026-12-14"

    sample_html = """
    <html><body>
      <div>Výsledok hlasovania č. 1 - bod č. 1. - Otvorenie. Zasadnutie č. 202606</div>
      <table>
        <tr><td>1</td><td>1</td><td>Jozef Augustín</td><td>Klub regiónov</td><td>ZA</td></tr>
        <tr><td>2</td><td>0</td><td>Ján Blcháč</td><td>SMER-SD</td><td>NEPRÍTOMNÝ</td></tr>
      </table>
    </body></html>
    """
    vote, clubs, warnings = parse_zsk_vote_html(
        sample_html,
        vote_id="zsk-1",
        vote_number=1,
        source_url="https://example.test/001.html",
    )
    assert not warnings
    assert vote is not None
    assert vote.agenda_item == "Bod 1"
    assert len(vote.records) == 2
    assert clubs["Jozef Augustín"] == "Klub regiónov"

    sample_xml = """<?xml version="1.0" encoding="utf-8"?>
    <VotingResult number="3">
      <Topic number="2.">Rozpočet</Topic>
      <Comment>Návrh č. 1</Comment>
      <Deputy first_name="Jozef" name="Augustín" party="Spravodlivý kraj" vote="AYE" />
      <Deputy first_name="Martin" name="Baran" party="Spravodlivý kraj" vote="MISSING" />
    </VotingResult>
    """
    xml_vote, xml_clubs, xml_warn = parse_zsk_vote_xml(
        sample_xml,
        vote_id="zsk-xml-3",
        vote_number=3,
        source_url="https://example.test/003.xml",
    )
    assert not xml_warn
    assert xml_vote is not None
    assert xml_vote.vote_number == 3
    assert xml_vote.agenda_item == "Bod 2"
    assert len(xml_vote.records) == 2
    assert xml_clubs["Martin Baran"] == "Spravodlivý kraj"


def test_bbsk_js_and_date_parsers() -> None:
    assert normalize_bbsk_vote("Za")[0] == "ZA"
    assert normalize_bbsk_vote("Neprítomný")[0] == "NEPRITOMNY"
    assert parse_bbsk_date("24. septembra 2026 o 13.00 h") == "2026-09-24"
    assert parse_bbsk_date("14. 12. 2026") == "2026-12-14"

    html = (
        "<script>const data = ["
        '{zasadnutie: "26", datum: "24. septembra 2026 o 13.00 h", '
        'miesto: "Sebechleby", program: "<a href=\'/26-zasadnutie-zastupitestva-bbsk-vi\'>P</a>"},'
        '{zasadnutie: "25", datum: "18. júna 2026 o 09.00 h", '
        'miesto: "BB", program: "<a href=\'/25-zasadnutie-zastupitestva-bbsk-vi\'>P</a>"}'
        "];</script>"
    )
    items = parse_bbsk_sessions_js(html)
    assert len(items) == 2
    assert items[0]["number"] == "26"
    assert items[0]["href"] == "/26-zasadnutie-zastupitestva-bbsk-vi"


def test_ksk_nsk_tsk_helpers() -> None:
    assert normalize_ksk_vote("Zdržal sa")[0] == "ZDRZAL_SA"
    assert parse_ksk_date("1. 12. 2026") == "2026-12-01"
    # Glyph indices as extracted from the 29. 4. 2024 session report
    assert decode_arial_glyphs("$GDPþtNRYi") == "Adamčíková"
    assert decode_arial_glyphs("/HV\u0116iN") == "Lesňák"
    assert decode_arial_glyphs("ýLåPiU\x03") == "Čižmár "

    assert parse_nsk_date("dňa 27. augusta 2026") == "2026-08-27"
    # Misspelled in the voting PDF of the 16th session
    assert parse_nsk_date("dňa 09. decemra 2024 o 9,00 hod.") == "2024-12-09"
    assert parse_nsk_date("bod 3. materiál 2024") is None
    name, club = _clean_nsk_councilor_entry("Agócs Kőrösi Ildikó, Mgr. (SZÖVETSÉG - ALIANCIA)")
    assert name == "Agócs Kőrösi Ildikó"
    assert club == "SZÖVETSÉG - ALIANCIA"
    bad_name, _ = _clean_nsk_councilor_entry(
        "s obcou Velušovce z dôvodu hodného osobitného zreteľa"
    )
    assert bad_name is None

    assert parse_tsk_date("hlasovanie-poslancov-ztsk_07-09-2026.pdf") == "2026-09-07"
    assert infer_tsk_term("2026-12-18") == "2026-2030"
    assert infer_tsk_term("2026-09-07") == "2022-2026"


def test_nsk_discovers_sessions_with_differently_written_titles(tmp_path) -> None:
    titles = {
        "54658": "Hlasovania 19. riadneho zasadnutia Zastupiteľstva NSK",
        "54534": "Hlasovanie 18. riadneho zasadnutia Zastupiteľstva NSK",
        "53430": "Hlasovania 4 riadneho zasadnutia Zastupiteľstva NSK",
        "52969": "Hlasovania z ustanovujúceho zasadnutia Zastupiteľstva NSK",
        "54526": "Dochádzka 18. riadneho zasadnutia Zastupiteľstva NSK",
    }
    page = "".join(f'<a href="/Zobraz/Obsah/{oid}">{t}</a>' for oid, t in titles.items())
    portal = httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    scraper = NskScraper(JURISDICTIONS["nsk"], tmp_path)
    with httpx.Client(transport=portal) as client:
        stubs = scraper.discover_sessions(client)

    numbers = {s.session_id: scraper._session_meta[s.session_id]["session_number"] for s in stubs}
    assert numbers == {"54658": "19", "54534": "18", "53430": "4", "52969": ""}
