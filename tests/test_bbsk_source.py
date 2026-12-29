from __future__ import annotations

import httpx
import pymupdf
import pytest

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.bbsk import BbskScraper

FOLDER = "/storage/zasadnutia/2023-04"
FILE = f"{FOLDER}/zastupitelstvo-2023-04-hlasovanie-"


def make_pdf(*runs: tuple[float, float, str]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    writer = pymupdf.TextWriter(page.rect)
    for x, y, text in runs:
        writer.append((x, y), text, font=pymupdf.Font("helv"), fontsize=9)
    writer.write_text(page)
    return doc.tobytes()


def vote_pdf(number: int) -> bytes:
    return make_pdf(
        (100, 40, f"Výsledok hlasovania č. {number} - Bod č.1 - Otvorenie"),
        (44, 60, "Zasadnutie 202302 - 4. zasadnutie Zastupiteľstva BBSK"),
        *((42, 80, "Riadok"), (114, 80, "Poslanec"), (495, 80, "Hlasoval(a)")),
        *((54, 100, "1"), (112, 100, "Ferenc Auxt"), (306, 100, "4"), (495, 100, "Za")),
    )


def fetch(tmp_path, links: list[tuple[str, str]], files: dict[str, bytes]):
    page = "".join(f'<a href="{href}">{label} (PDF, 92 kB)</a>' for label, href in links)

    def portal(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/session":
            return httpx.Response(200, text=page)
        content = files.get(request.url.path)
        return httpx.Response(200, content=content) if content else httpx.Response(404)

    stub = SessionStub("session", "4. zasadnutie", "2023-03-30", "https://www.bbsk.sk/session")
    with httpx.Client(transport=httpx.MockTransport(portal)) as client:
        return BbskScraper(JURISDICTIONS["bbsk"], tmp_path).fetch_session(client, stub)


def vote_links(*targets: int) -> list[tuple[str, str]]:
    """Links labelled 1, 2, 3..., each leading to the document of the given vote."""
    return [
        (f"výsledok hlasovania č. {label}", f"{FILE}{target}.pdf")
        for label, target in enumerate(targets, start=1)
    ]


@pytest.mark.parametrize("name", ["2", "02"])
def test_vote_whose_link_leads_to_another_vote_is_found_by_its_file_name(tmp_path, name) -> None:
    files = {f"{FILE}{n}.pdf": vote_pdf(int(n)) for n in ("1", name, "3")}
    session = fetch(tmp_path, vote_links(1, 1, 3), files)

    assert [v.vote_number for v in session.votes] == [1, 2, 3]
    assert session.votes[1].source_url == f"https://www.bbsk.sk{FILE}{name}.pdf"
    assert len({v.vote_id for v in session.votes}) == 3
    assert session.warnings == []


@pytest.mark.parametrize("unlinked", [{}, {f"{FILE}2.pdf": vote_pdf(7)}])
def test_listed_vote_without_its_document_is_reported(tmp_path, unlinked) -> None:
    files = {f"{FILE}1.pdf": vote_pdf(1), f"{FILE}3.pdf": vote_pdf(3), **unlinked}
    session = fetch(tmp_path, vote_links(1, 1, 3), files)

    assert [v.vote_number for v in session.votes] == [1, 3]
    assert len(session.warnings) == 1
    assert "vote 2 " in session.warnings[0]


def test_vote_that_the_page_does_not_list_is_only_reported(tmp_path) -> None:
    files = {f"{FILE}{n}.pdf": vote_pdf(n) for n in (1, 2, 3)}
    first, _, third = vote_links(1, 2, 3)
    session = fetch(tmp_path, [first, third], files)

    assert [v.vote_number for v in session.votes] == [1, 3]
    assert len(session.warnings) == 1
    assert "vote 2 is not listed" in session.warnings[0]


def test_list_of_votes_by_show_of_hands(tmp_path) -> None:
    def totals(present: int, za: int, abstained: int) -> str:
        return (
            f"Prítomných: {present} Za {za} Proti: 0 Zdržalo sa: {abstained} Nehlasovalo: 0 "
            "Návrh bol schválený."
        )

    votes = make_pdf(
        (60, 40, "Z O Z N A M   H L A S O V A N Í"),
        *((60, 80, "Hlasovanie č. 1 – voľba návrhovej komisie"), (60, 95, totals(2, 1, 1))),
        *((60, 120, "Hlasovanie č. 2 – správa VK BBSK"), (60, 135, totals(2, 2, 0))),
        *((60, 160, "Hlasovanie č. 3 – potvrdenie zloženia"), (60, 175, totals(1, 1, 0))),
    )
    cells = ["1", "Ferenc Auxt", "P", "2", "Ján Beljak", "O", "3", "Matej Snopko", "P"]
    attendance = make_pdf(*((60, 40 + 15 * i, cell) for i, cell in enumerate(cells)))
    files = {
        f"{FOLDER}/zastupitelstvo-hlasovania.pdf": votes,
        f"{FOLDER}/zastupitelstvo-dochadzka.pdf": attendance,
    }
    session = fetch(tmp_path, [("PDF", href) for href in files], files)

    # In votes 1 and 3 the list does not tell who abstained or who had left the room
    assert [(v.vote_number, v.title) for v in session.votes] == [(2, "správa VK BBSK")]
    assert {r.councilor_name: r.status for r in session.votes[0].records} == {
        "Ferenc Auxt": "ZA",
        "Ján Beljak": "NEPRITOMNY",
        "Matej Snopko": "ZA",
    }
    assert len(session.warnings) == 2
