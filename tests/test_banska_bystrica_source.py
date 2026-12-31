from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from pathlib import Path

import httpx
import pymupdf
import pytest

from municipal_tracker.models import RawSession
from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.banska_bystrica import BanskaBystricaScraper, parse_bb_egov_table


def _links(files: Iterable[tuple[str, str]]) -> str:
    return "".join(
        f'<a href="FileOutputHttpHandler.ashx?arguments={name.replace(" ", "_")}">'
        f'<img title="Dokument &quot;{label}&quot;. Po kliknutí sa otvorí súbor '
        f'&quot;{name}&quot; o veľkosti 1 kB."></a>'
        for label, name in files
    )


def _row(
    number: int, day: str, *files: tuple[str, str], resolutions: Iterable[tuple[str, str]] = ()
) -> str:
    """A row of the portal's list; files are (document label, file name), in the last column."""
    return (
        f"<tr><td>Mestské zastupiteľstvo</td><td>{day[-4:]}</td><td>{number}</td><td>{day}</td>"
        f"<td></td><td></td><td>{_links(resolutions)}</td><td>{_links(files)}</td></tr>"
    )


def _pdf(*cells: tuple[float, float, str]) -> bytes:
    """A one-page PDF with (x, y, text) cells."""
    doc = pymupdf.open()
    page = doc.new_page()
    for x, y, text in cells:
        page.insert_htmlbox(
            (x, y, x + 400, y + 12), f'<p style="margin:0;font-size:8px">{text}</p>'
        )
    return doc.tobytes()


def _collect(tmp_path: Path, rows: dict[int, str], files: dict[str, bytes]) -> list[RawSession]:
    def respond(request: httpx.Request) -> httpx.Response:
        if document := request.url.params.get("arguments"):
            return httpx.Response(200, content=files[document])
        # Without a year the portal shows only the newest sessions.
        year = int(request.url.params.get("F144112001", date.today().year))
        return httpx.Response(200, text=f"<table>{rows.get(year, '')}</table>")

    scraper = BanskaBystricaScraper(get_jurisdiction("banska-bystrica"), tmp_path)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        return [scraper.fetch_session(client, s) for s in scraper.discover_sessions(client)]


def _list_votes(*names: tuple[float, float, str]) -> bytes:
    return _pdf(
        (50, 50, "HLASOVANIE POSLANCOV"),
        (50, 70, "Číslo hlasovania: 1"),
        (50, 80, "Číslo bodu: 2."),
        (50, 90, "Voľba návrhovej komisie -"),
        (50, 100, "Poslanci mestského zastupiteľstva hlasovali nasledovne:"),
        (50, 110, f"Za: {len(names)}"),
        (50, 120, "Proti: 0"),
        (50, 130, "Zdržali sa: 0"),
        (50, 140, "Nehlasovali: 0"),
        (50, 150, f"Prítomní: {len(names)}"),
        (50, 160, "Za:"),
        *names,
    )


LIST_VOTES = _list_votes((50, 170, "Ing. Milan Lichý"))
TABLE_VOTES = _pdf(
    (120, 50, "VÝSLEDOK HLASOVANIA č. 7 - BOD č. 3. - Schválenie programu MsZ"),
    (250, 65, "(Poznámka: Uznesenie - Návrh 1)"),
    (57, 80, "Zasadnutie č. 202302 - 04. zasadnutie Mestského zastupiteľstva"),
    (57, 100, "Riadok"),
    (96, 100, "Karta"),
    (130, 100, "Titul Meno Priezvisko"),
    (354, 100, "Strana"),
    (484, 100, "Hlasoval(a)"),
    (71, 115, "1"),
    (106, 115, "18"),
    (130, 115, "MUDr. Jozef Baláž"),
    (354, 115, "bez klubovej príslušnosti"),
    (484, 115, "ZA"),
    (71, 127, "2"),
    (130, 127, "Ing. Pavel Fiľo"),
    (354, 127, "Klub nezávislých poslancov"),
    (484, 127, "NEPRÍTOMNÝ"),
    (71, 139, "3"),
    (106, 139, "9"),
    (130, 139, "Mgr. Jakub Gajdošík"),
    (354, 139, "HLAS-sociálna demokracia"),
    (484, 139, "NEHLASOVAL"),
    (74, 160, "POČET PRÍTOMNÝCH:"),
    (197, 160, "2"),
    (261, 160, "ZA HLASOVALO:"),
    (362, 160, "1"),
    (468, 160, "ZDRŽALO SA:"),
    (551, 160, "0"),
    (74, 172, "POČET NEPRÍTOMNÝCH:"),
    (197, 172, "1"),
    (261, 172, "PROTI HLASOVALO:"),
    (362, 172, "0"),
    (468, 172, "NEHLASOVALO:"),
    (551, 172, "1"),
)
ATTENDANCE = _pdf(
    (50, 50, "Účasť poslancov na zasadnutí MsZ"),
    (50, 70, "Prítomní:"),
    (50, 80, "Ing. Milan Lichý"),
    (50, 90, "PhDr. Vladimír Sklenka, PhD."),
    (50, 110, "Ospravedlnení:"),
    (50, 120, "Ing. Igor Kašper"),
)


def test_sessions_of_all_years_are_listed(tmp_path: Path) -> None:
    votes = ("Hlasovanie", "HLASOVANIA MSZ 5.2.2019.PDF")
    sessions = _collect(
        tmp_path, {2019: _row(3, "05.02.2019", votes)}, {votes[1].replace(" ", "_"): LIST_VOTES}
    )
    assert [(s.session_date, s.term_id, len(s.votes)) for s in sessions] == [
        ("2019-02-05", "2018-2022", 1)
    ]


def test_votes_published_as_tables_are_read(tmp_path: Path) -> None:
    [session] = _collect(
        tmp_path,
        {2023: _row(4, "18.04.2023", ("Hlasovanie", "HLASOVANIE.PDF"))},
        {"HLASOVANIE.PDF": TABLE_VOTES},
    )
    [vote] = session.votes
    assert (vote.vote_number, vote.title, vote.agenda_item) == (
        7,
        "Schválenie programu MsZ - Návrh 1",
        "Bod 3.",
    )
    assert {r.councilor_name: r.status for r in vote.records} == {
        "MUDr. Jozef Baláž": "ZA",
        "Ing. Pavel Fiľo": "NEPRITOMNY",
        "Mgr. Jakub Gajdošík": "NEHLASOVAL",
    }
    assert not any("document states" in w for w in session.warnings)


def test_excused_councilors_are_absent_even_in_the_first_session(tmp_path: Path) -> None:
    [session] = _collect(
        tmp_path,
        {
            2022: _row(
                2,
                "13.12.2022",
                ("Hlasovanie", "HLASOVANIE.PDF"),
                ("Účasť poslancov na MsZ", "UCAST.PDF"),
            )
        },
        {"HLASOVANIE.PDF": LIST_VOTES, "UCAST.PDF": ATTENDANCE},
    )
    # Sklenka is listed as present but took part in no vote; the list may be out of date.
    assert {r.councilor_name: r.status for r in session.votes[0].records} == {
        "Ing. Milan Lichý": "ZA",
        "Ing. Igor Kašper": "NEPRITOMNY",
    }
    assert not session.absences_inferred


def test_extraordinary_session_is_named_as_such() -> None:
    html = "<table>{}</table>".format(
        _row(
            1,
            "26.10.2023",
            ("Pozvánka", "POZVÁNKA MIM.MSZ 26.10.2023.PDF"),
            ("Hlasovanie", "H.PDF"),
        )
    )
    [(stub, _meta)] = parse_bb_egov_table(html)
    assert stub.title.startswith("1. mimoriadne zasadnutie")


@pytest.mark.parametrize(
    ("files", "linked"),
    [
        (
            [
                ("príloha k uzneseniu", "PRIOHA C.1 K UZN. 898-2026.PDF"),
                ("Uznesenia", "UZNESENIA MSZ BB 29.6.2026.PDF"),
            ],
            "UZNESENIA_MSZ_BB_29.6.2026.PDF",
        ),
        (
            [
                ("Oprava uznesenia", "OPRAVA UZNESENIA MSZ.PDF"),
                ("Uznesenia", "UZN.MSZ - MIM.MAREC - NA INTERNET.PDF"),
            ],
            "UZN.MSZ_-_MIM.MAREC_-_NA_INTERNET.PDF",
        ),
        ([("príloha k uzneseniu", "PRÍLOHA K UZN. Č. 643-2025 - MAS BB.PDF")], None),
    ],
)
def test_resolutions_are_not_an_annex_or_a_correction(files, linked) -> None:
    row = _row(6, "29.06.2026", ("Hlasovanie", "H.PDF"), resolutions=files)
    [(_stub, meta)] = parse_bb_egov_table(f"<table>{row}</table>")
    url = meta["resolutions_url"]
    assert (url and url.partition("arguments=")[2]) == linked


def test_name_running_off_the_page_is_read_whole(tmp_path: Path) -> None:
    votes = _list_votes((50, 170, "Ing. Milan Lichý"), (540, 170, "Mgr. Radovan Ocharovich"))
    with pymupdf.open(stream=votes, filetype="pdf") as doc:
        for xref in doc[0].get_contents():
            doc.update_stream(xref, b"q 0 0 595 842 re W* n\n" + doc.xref_stream(xref) + b"\nQ")
        votes = doc.tobytes()
    [session] = _collect(
        tmp_path,
        {2023: _row(4, "18.04.2023", ("Hlasovanie", "HLASOVANIE.PDF"))},
        {"HLASOVANIE.PDF": votes},
    )
    assert [r.councilor_name for r in session.votes[0].records] == [
        "Ing. Milan Lichý",
        "Mgr. Radovan Ocharovich",
    ]
