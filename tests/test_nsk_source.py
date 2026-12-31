from __future__ import annotations

import httpx
import pymupdf

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.nsk import NskScraper, parse_nsk_attendance, parse_nsk_voting_pdf


def _pdf(*parts: list[str]) -> bytes:
    """Build a PDF in which each part starts on a new page."""
    with pymupdf.open() as doc:
        for lines in parts:
            for start in range(0, len(lines), 40):
                page = doc.new_page()
                page.insert_htmlbox(
                    page.rect + (30, 30, -30, -30),
                    "".join(f"<p style='margin:0'>{ln}</p>" for ln in lines[start : start + 40]),
                )
        return doc.tobytes()


def _vote(heading: str, seats: int, votes_for: list[str], against: list[str] = []) -> list[str]:
    empty = ["V tejto skupine nie sú žiadne údaje"]
    return [
        f"{heading} o materiáli ako celku.",
        "Tajné hlasovanie nie",
        "Výsledky hlasovania",
        "Počet osôb",
        f"{seats} Počet priradených kariet",
        "Výsledok: Návrh bol schválený",
        "Hlasy za:",
        *([f"{n} (Klub)" for n in votes_for] or empty),
        "Hlasy proti:",
        *([f"{n} (Klub)" for n in against] or empty),
        "Zdržali sa:",
        *empty,
        "Nehlasovali:",
        *empty,
    ]


def _statuses(vote) -> dict[str, str]:
    return {r.councilor_name: r.status for r in vote.records}


ATTENDANCE = [
    "DOCHÁDZKA POSLANCOV",
    "MENO POSLANCA",
    "5. mimoriadne ZNSK -",
    "12.07.2023",
    "PhDr. Mgr. art. Otokar Klein, ArtD.",
    "O",
    "Mgr. Ildikó Agócs Kőrösi",
    "P",
    "PhDr. Anna Laurinec Šmehilová,",
    "PhD.",
    "N",
    "Ing. Peter Baláž",
    "zánik mandátu",
    "PaedDr. Pavol Goga",
    "P - nastúpenie náhradníka",
    "Štefan Grach P",
    "P - prítomný",
    "O - ospravedlnený",
    "N - neospravedlnený",
]


def test_misspelled_vote_headings_start_a_new_vote() -> None:
    headings = ["Hlasovanie č. 1", "Hlasoavanie č. 2", "Hlasoveie č. 3", "Hlasovanieč č. 4:"]
    ballots = [(["Novák Ján"], []), ([], ["Novák Ján"]), (["Nová Eva"], []), (["Nová Eva"], [])]
    lines = [x for h, b in zip(headings, ballots) for x in _vote(h, 2, *b)]

    votes, _, _, _ = parse_nsk_voting_pdf(_pdf(lines), session_id="1", voting_pdf_url="u")

    assert [v.vote_number for v in votes] == [1, 2, 3, 4]
    assert _statuses(votes[0]) == {"Novák Ján": "ZA", "Nová Eva": "NEPRITOMNY"}
    assert _statuses(votes[1]) == {"Novák Ján": "PROTI", "Nová Eva": "NEPRITOMNY"}


def test_rejected_proposal_has_a_result() -> None:
    lines = _vote("Hlasovanie č. 1", 1, [], ["Novák Ján"])
    lines[lines.index("Výsledok: Návrh bol schválený")] = "Výsledok: Návrh bol zamietnutý"
    votes, _, _, _ = parse_nsk_voting_pdf(_pdf(lines), session_id="1", voting_pdf_url="u")

    assert votes[0].result == "NEPRIJATE"


def test_misspelled_surname_is_the_same_councilor() -> None:
    lines = [
        *_vote("Hlasovanie č. 1", 1, ["Aschengeschvanter Miroslav, Ing."]),
        *_vote("Hlasovanie č. 2", 1, ["As.chengeschvanter Miroslav, Ing."]),
    ]
    votes, _, _, _ = parse_nsk_voting_pdf(_pdf(lines), session_id="1", voting_pdf_url="u")

    assert [_statuses(v) for v in votes] == [{"Aschengeschvantner Miroslav": "ZA"}] * 2


def test_attendance_list_gives_absent_councilors_and_replacements() -> None:
    absent, replacements = parse_nsk_attendance(_pdf(ATTENDANCE))

    assert absent == ["Klein Otokar", "Laurinec Šmehilová Anna"]
    assert replacements == ["Goga Pavol"]


def test_absence_is_recorded_only_while_a_councilor_holds_the_seat() -> None:
    present = ["Agócs Kőrösi Ildikó, Mgr.", "Grach Štefan"]
    lines = [
        *_vote("Hlasovanie č. 1", 4, present[:1]),
        # Grach only came late, Goga took the oath before this vote
        *_vote("Hlasovanie č. 2", 5, [*present, "Goga Pavol, PaedDr."]),
        *_vote("Hlasovanie č. 3", 5, present),
    ]
    absent, replacements = parse_nsk_attendance(_pdf(ATTENDANCE))
    votes, _, _, _ = parse_nsk_voting_pdf(
        _pdf(lines),
        session_id="1",
        voting_pdf_url="u",
        absent=absent,
        replacements=replacements,
    )

    away = {"Klein Otokar": "NEPRITOMNY", "Laurinec Šmehilová Anna": "NEPRITOMNY"}
    present_two = {"Agócs Kőrösi Ildikó": "ZA", "Grach Štefan": "ZA"}
    assert [_statuses(v) for v in votes] == [
        {"Agócs Kőrösi Ildikó": "ZA", "Grach Štefan": "NEPRITOMNY", **away},
        {**present_two, "Goga Pavol": "ZA", **away},
        {**present_two, "Goga Pavol": "NEPRITOMNY", **away},
    ]


def test_session_uses_its_own_attendance_list(tmp_path) -> None:
    listing = """
      <a href="/Zobraz/Obsah/12">Dochádzka 2. riadneho zasadnutia</a>
      <a href="/Zobraz/Obsah/11">Dochádzka 5. mimoriadneho zasadnutia</a>
      <a href="/Zobraz/Obsah/21">Hlasovania 5. mimoriadneho zasadnutia</a>"""
    voting = _pdf(_vote("Hlasovanie č. 1", 3, ["Grach Štefan"]))
    pages = {
        "/Zobraz/Obsah/11": "<a href='/Files/ShowFile/1'>Príloha</a>",
        "/Zobraz/Obsah/21": "<a href='/Files/ShowFile/2'>Príloha</a>",
        "/Files/ShowFile/1": _pdf(ATTENDANCE),
        "/Files/ShowFile/2": voting,
    }

    def portal(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=pages.get(request.url.path, listing))

    scraper = NskScraper(JURISDICTIONS["nsk"], tmp_path)
    with httpx.Client(transport=httpx.MockTransport(portal)) as client:
        session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert not session.absences_inferred
    assert _statuses(session.votes[0]) == {
        "Grach Štefan": "ZA",
        "Klein Otokar": "NEPRITOMNY",
        "Laurinec Šmehilová Anna": "NEPRITOMNY",
    }


def test_vote_has_the_agenda_item_printed_above_it() -> None:
    present = ["Novák Ján"]
    pdf = _pdf(
        ["1. riadne zasadnutie Zastupiteľstva NSK", *_vote("Hlasovanie č. 1", 1, present)],
        # Older PDFs print the page number first
        ["22", "Bod č.2: Kontrola plnenia", "uznesení", *_vote("Hlasovanie č. 2", 1, present)],
        ["Bod č. 4:", "Návrh na zriadenie Rady", "Materiál bol stiahnutý."],
        ["Bod č. 5 Rôzne", *_vote("Hlasovanie č. 3", 1, present)],
    )
    votes, _, _, _ = parse_nsk_voting_pdf(pdf, session_id="1", voting_pdf_url="u")

    items = [v.agenda_item for v in votes]
    assert items == [None, "Bod 2: Kontrola plnenia uznesení", "Bod 5: Rôzne"]
    assert [_statuses(v) for v in votes] == [{"Novák Ján": "ZA"}] * 3


def test_title_ends_before_a_table_with_one_word_per_line() -> None:
    lines = _vote("Hlasovanie č. 1", 1, ["Novák Ján"])
    at = lines.index("Tajné hlasovanie nie")
    lines[at : at + 1] = ["SPOLU", "Tajné", "hlasovanie", "nie", "Hlasovanie", "uzavreté", "áno"]
    votes, _, _, _ = parse_nsk_voting_pdf(_pdf(lines), session_id="1", voting_pdf_url="u")

    assert votes[0].title == "Hlasovanie č. 1 o materiáli ako celku. SPOLU"
