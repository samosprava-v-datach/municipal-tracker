from __future__ import annotations

import json
from pathlib import Path

import httpx

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.kosice import (
    KosiceScraper,
    build_kosice_sessions_for_term,
    parse_kosice_vote_pages,
)

CLUB = "Koalícia PS, Demokrati, Za ľudí, SaS, OKS"
LIST_PAGE = """
<table>
  <tr><td>17.12.2026</td><td>
    <a href="/mesto/samosprava/mestske-zastupitelstvo/2026-2030/zasadnutie/2">II. zasadnutie</a>
    <a href="/mesto/samosprava/mestske-zastupitelstvo/2026-2030/zasadnutie/2/uznesenia">11 - 42</a>
  </td></tr>
  <tr><td>23.11.2026</td><td>
    <a href="/mesto/samosprava/mestske-zastupitelstvo/2026-2030/zasadnutie/1">Ustanovujúce
    zasadnutie</a>
  </td></tr>
</table>
"""
SESSION_PAGE = '<a href="https://static.kosice.sk/meeting/vote/a/b/hlasovanie171226_1_1.pdf">1</a>'
VOTE_PAGE = """Dňa:  17.12.2026   09:12
Počet poslancov:
3
Zasadnutie č. 202602 - II. zasadnutie Mestského zastupiteľstva
Výsledok hlasovania č. 1 - Bod č. 0. - Otvorenie, zloženie sľubu
náhradníka poslanca
(Poznámka: Voľba návrhovej komisie)
Riadok
Karta
Titul Meno Priezvisko
Strana
Hlasoval(a)
1
1
JUDr. Ing. Peter Huba, PhD.
Zdržal sa
2

Mgr. Patrícia Helfenová
Neprítomný
3
42
Lucia Rafaj Becová
Koalícia PS, Demokrati, Za ľudí,
Za
www.aspartner.sk
"""


def _row(name: str, ballot: str | None, **changes: object) -> dict[str, object]:
    first, last = name.split(" ", 1)
    return {
        "zasadnutie_cislo": 6,
        "zasadnutie_nazov": "VI. zasadnutie MZ",
        "hlasovanie_cislo": 1,
        "hlasovanie_datum": "2023-03-14",
        "poslanec_meno": first,
        "poslanec_priezvisko": last,
        "poslanec_hlasoval": ballot,
        **changes,
    }


def _ballots(rows: list[dict[str, object]]) -> dict[str, tuple[str, str]]:
    built, _ = build_kosice_sessions_for_term(term_id="2022-2026", rows=rows)
    ((_, session),) = built.values()
    return {r.councilor_name: (r.status, r.raw_status) for r in session.votes[0].records}


def test_ballot_declared_by_hand_in_the_note_replaces_the_machine_record() -> None:
    note = "- podľa predloženého návrhu, Deklaratórne hlasovanie -p. Zemková - ZA, p. Špak - PROTI"
    ballots = _ballots(
        [
            _row("Beáta Zemková", "NEHLASOVAL", hlasovanie_poznamka=note),
            _row("Miroslav Špak", "NEHLASOVAL", hlasovanie_poznamka=note),
            _row("Marek Fedoročko", "NEHLASOVAL", hlasovanie_poznamka=note),
        ]
    )
    assert {name: status for name, (status, _) in ballots.items()} == {
        "Beáta Zemková": "ZA",
        "Miroslav Špak": "PROTI",
        "Marek Fedoročko": "NEHLASOVAL",
    }


def test_declared_ballot_is_found_despite_a_missing_accent_and_dash() -> None:
    ballots = _ballots(
        [_row("Lucia Gurbáľová", "NEPRÍTOMNÝ", hlasovanie_poznamka="p. Gurbaľová ZA")]
    )
    assert ballots["Lucia Gurbáľová"][0] == "ZA"


def test_author_of_a_proposal_is_not_mistaken_for_a_declared_ballot() -> None:
    ballots = _ballots(
        [
            _row("Milan Kundrát", "PROTI", hlasovanie_poznamka="podľa návrhu p. Kundrát, p. Špak"),
            _row("Miroslav Špak", "NEHLASOVAL", hlasovanie_poznamka="návrh p. Špak za mesto"),
        ]
    )
    assert ballots["Milan Kundrát"][0] == "PROTI"


def test_session_over_several_days_has_the_date_of_its_first_day() -> None:
    rows = [
        _row("Beáta Zemková", "ZA", hlasovanie_cislo=2, hlasovanie_datum="2023-03-15"),
        _row("Beáta Zemková", "ZA"),
    ]
    built, _ = build_kosice_sessions_for_term(term_id="2022-2026", rows=rows)
    ((stub, session),) = built.values()
    assert stub.session_date == session.session_date == "2023-03-14"


def test_vote_page_of_the_city_site() -> None:
    (vote,), warnings = parse_kosice_vote_pages(
        [VOTE_PAGE], pdf_url="u.pdf", session_id="2026-2030-z2"
    )
    assert warnings == []
    assert (vote.vote_number, vote.title) == (1, "Voľba návrhovej komisie")
    assert vote.agenda_item == "Bod 0. Otvorenie, zloženie sľubu náhradníka poslanca"
    assert [(r.councilor_name, r.status) for r in vote.records] == [
        ("Peter Huba", "ZDRZAL_SA"),
        ("Patrícia Helfenová", "NEPRITOMNY"),
        ("Lucia Rafaj Becová", "ZA"),
    ]


def _head(page: str) -> tuple[str, str | None]:
    ((vote,), _) = parse_kosice_vote_pages([page], pdf_url="u.pdf", session_id="2026-2030-z2")
    return vote.title, vote.agenda_item


def test_title_may_end_with_a_line_of_digits() -> None:
    # Vote 35 of 17 December 2026; without a note, the number of ballots for follows the title
    page = VOTE_PAGE.replace("náhradníka poslanca", "na sezónu 2026 -\n2027")
    item = "Bod 0. Otvorenie, zloženie sľubu na sezónu 2026 - 2027"
    assert _head(page) == ("Voľba návrhovej komisie", item)
    without_note = page.replace("(Poznámka: Voľba návrhovej komisie)", "48\nZa hlasovalo:")
    assert _head(without_note) == ("Hlasovanie č. 1", item)


def test_typo_in_the_name_of_a_session_is_corrected() -> None:
    row = _row("Peter Huba", "ZA", zasadnutie_nazov="XXXVIII. (mimoriedne) zasadnutie MZ")
    built, _ = build_kosice_sessions_for_term(term_id="2022-2026", rows=[row])
    ((stub, session),) = built.values()
    assert stub.title == session.title
    assert session.title.endswith("— XXXVIII. (mimoriadne) zasadnutie MZ")


def _transport(second_session_in_open_data: bool) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith(".pdf"):
            return httpx.Response(200, content=b"pdf")
        if url.endswith("/zasadnutie/2"):
            return httpx.Response(200, text=SESSION_PAGE)
        if url.endswith("/mestske-zastupitelstvo/2026-2030"):
            return httpx.Response(200, text=LIST_PAGE)
        rows = []
        if "hlasovanie_2026_2030" in url:
            sessions = [("1", "23.11.2026")]
            if second_session_in_open_data:
                sessions.append(("2", "17.12.2026"))
            rows = [
                _row("Peter Huba", "ZA", zasadnutie_cislo=n, hlasovanie_datum=d, poslanec_klub=CLUB)
                for n, d in sessions
            ]
        return httpx.Response(200, json={"features": [{"attributes": r} for r in rows]})

    return httpx.MockTransport(handler)


def test_session_missing_in_open_data_is_read_from_the_city_site(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "municipal_tracker.scrapers.kosice.pdf_page_texts", lambda content: [VOTE_PAGE]
    )

    def collect(second_session_in_open_data: bool) -> dict:
        scraper = KosiceScraper(JURISDICTIONS["kosice"], tmp_path)
        client = httpx.Client(transport=_transport(second_session_in_open_data))
        monkeypatch.setattr(scraper, "_build_client", lambda: client)
        scraper.collect(skip_future=False)
        path = tmp_path / "kosice" / "sessions" / "2026-2030-z2.json"
        return json.loads(path.read_text(encoding="utf-8"))

    session = collect(second_session_in_open_data=False)
    assert (session["session_number"], session["session_date"]) == ("2", "2026-12-17")
    assert len(session["votes"][0]["records"]) == 3

    # The list of councilors comes from the open data, which lacks the substitute. The report cuts
    # the name of her club.
    councilors = json.loads((tmp_path / "kosice" / "councilors.json").read_text(encoding="utf-8"))
    assert {c["full_name"]: c["group"] for c in councilors["councilors"]} == {
        "Peter Huba": CLUB,
        "Lucia Rafaj Becová": CLUB,
    }

    # Once the open data has the session, it replaces the copy from the city site.
    session = collect(second_session_in_open_data=True)
    assert session["source_url"] == "https://opendata.kosice.sk/"
    assert len(session["votes"][0]["records"]) == 1
