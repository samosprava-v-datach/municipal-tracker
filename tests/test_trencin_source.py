from __future__ import annotations

from pathlib import Path

import httpx
import pymupdf

from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.pdf_voting import parse_slovak_voting_pdf
from municipal_tracker.scrapers.trencin import TrencinScraper, add_ballots_without_surname

VOTE_LINES = """HLASOVANIE POSLANCOV
Číslo hlasovania: 1
Schválenie programu
Poslanci mestského zastupiteľstva hlasovali nasledovne:
Za: 2
Proti: 0
Zdržali sa: 0
Nehlasovali: 0
Prítomní: 2
Návrh bol schválený.
Za:
Mgr. Miloslav Baco
Ing. Drahoslav Bočák"""

# The mayor is excused as well, but he is not a councilor. Bočák came later and voted.
ATTENDANCE_LINES = """PREZENČNÁ LISTINA
Volebný obvod
Meno a priezvisko
Vlastnoručný podpis
Primátor mesta:
RYBNÍČEK Richard Mgr.
ospravedlnený
Poslanci MsZ:
3
BACO Miloslav Mgr.
prítomný
1
BOČÁK Drahoslav Ing.
ospravedlnený
2
HOŠTÁK Peter MBA, PhD.
ospravedlnený
4
LORENCOVÁ Naďa JUDr., Mgr.
ospravedlnená
2
Gabrhelová Martina Mgr.
prítomná"""


def _pdf(lines: str) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        html = "".join(f"<p style='margin:0'>{line}</p>" for line in lines.splitlines())
        page.insert_htmlbox(pymupdf.Rect(40, 40, 560, 800), html)
        return doc.tobytes()


def _absent(tmp_path: Path, title: str) -> dict[str, str]:
    files = {
        "/Hlasovanie-MsZ.pdf": _pdf(VOTE_LINES),
        "/Dochadzka-MsZ.pdf": _pdf(ATTENDANCE_LINES),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path in files:
            return httpx.Response(200, content=files[request.url.path])
        links = "".join(f'<a href="{path}">{path[1:-4]}</a>' for path in files)
        return httpx.Response(200, text=links)

    stub = SessionStub("1", title, "2026-09-17", "https://trencin.sk/detail")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        session = TrencinScraper(get_jurisdiction("trencin"), tmp_path).fetch_session(client, stub)
    assert len(session.votes) == 1
    records = session.votes[0].records
    assert sum(r.status == "ZA" for r in records) == 2
    return {r.councilor_name: r.status for r in records if r.status != "ZA"}


def test_councilors_excused_from_a_whole_session_are_absent(tmp_path: Path) -> None:
    # Vote reports name only those present, so absences at the last session of a term were lost.
    assert _absent(tmp_path, "Zasadnutie Mestského zastupiteľstva") == {
        "Peter Hošták": "NEPRITOMNY",
        "JUDr. Mgr. Naďa Lorencová": "NEPRITOMNY",
    }


def test_resolutions_in_several_files_are_linked_by_the_session_page(tmp_path: Path) -> None:
    # 28 January 2026: the first file has one resolution, the second the other 17
    names = ["Uznesenia-MsZ_2026_01_28.pdf", "Uznesenia-MsZ_2026_01_28-pokracovanie.pdf"]

    def resolutions_url(files: list[str]) -> str | None:
        page = "".join(f'<a href="/{name}">{name}</a>' for name in files)
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=page))
        stub = SessionStub("1", "Zasadnutie", "2026-01-28", "https://trencin.sk/detail")
        with httpx.Client(transport=transport) as client:
            scraper = TrencinScraper(get_jurisdiction("trencin"), tmp_path)
            return scraper.fetch_session(client, stub).resolutions_url

    assert resolutions_url(names) == "https://trencin.sk/detail"
    assert resolutions_url(names[:1]) == f"https://trencin.sk/{names[0]}"
    assert resolutions_url([]) is None


def test_elected_but_unsworn_councilors_are_not_absent_at_the_constituent_session(
    tmp_path: Path,
) -> None:
    title = "Zasadnutie Mestského zastupiteľstva - ustanovujúce"
    assert _absent(tmp_path, title) == {}


def test_votes_before_a_late_oath_are_not_absences(tmp_path: Path) -> None:
    # On 18 November 2026 Mišáková took the oath after vote 5; Baco was a member all the time.
    ballots = (
        ("Mgr. Jozef Bakoš",),
        ("Mgr. Jozef Bakoš", "Mgr. Miloslav Baco", "Mgr. Zuzana Mišáková"),
        ("Mgr. Jozef Bakoš", "Mgr. Miloslav Baco"),
    )
    lines = "\n".join(
        f"Číslo hlasovania: {number}\nNávrh\n"
        "Poslanci mestského zastupiteľstva hlasovali nasledovne:\n"
        f"Za: {len(names)}\nNávrh bol schválený.\nZa:\n" + "\n".join(names)
        for number, names in enumerate(ballots, start=1)
    )
    voting = _pdf(lines)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Hlasovanie-MsZ.pdf":
            return httpx.Response(200, content=voting)
        return httpx.Response(200, text='<a href="/Hlasovanie-MsZ.pdf">Hlasovanie</a>')

    title = "Zasadnutie Mestského zastupiteľstva - ustanovujúce"
    stub = SessionStub("1", title, "2026-11-18", "https://trencin.sk/detail")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        session = TrencinScraper(get_jurisdiction("trencin"), tmp_path).fetch_session(client, stub)
    absent = [
        {r.councilor_name for r in v.records if r.status == "NEPRITOMNY"} for v in session.votes
    ]
    assert absent == [{"Mgr. Miloslav Baco"}, set(), {"Mgr. Zuzana Mišáková"}]


def test_councilor_printed_without_a_surname_did_not_vote_and_the_missing_one_was_absent() -> None:
    # 24 January 2024, vote 8: "Eva" is Eva Struhárová, Gabriel is in no list.
    def vote(number: int, *names: str) -> str:
        lines = VOTE_LINES.replace("hlasovania: 1", f"hlasovania: {number}")
        lines = lines.replace("Nehlasovali: 0", f"Nehlasovali: {len(names)}")
        return "\n".join([lines, "Nehlasovali:", *names])

    def parse(session_id: str) -> tuple[list[dict[str, str]], list[str]]:
        pages = "\n".join([vote(7, "Eva Struhárová", "Dominik Gabriel"), vote(8, "Eva")])
        # The identifier of the real vote ends with its number and position, both 8.
        pages = "\n".join([*(vote(n, "Eva Struhárová") for n in range(1, 7)), pages])
        votes, warnings = parse_slovak_voting_pdf(
            _pdf(pages), session_id=session_id, voting_pdf_url="u", jurisdiction_slug="trencin"
        )
        votes, warnings = add_ballots_without_surname(votes, warnings)
        return [{r.councilor_name: r.status for r in v.records} for v in votes], warnings

    ballots, warnings = parse("1217-mestske-zastupitelstvo-datum-2024-01-24")
    assert warnings == []
    assert ballots[7] == {
        "Mgr. Miloslav Baco": "ZA",
        "Ing. Drahoslav Bočák": "ZA",
        "Eva Struhárová": "NEHLASOVAL",
        "Dominik Gabriel": "NEPRITOMNY",
    }
    # Any other vote stays incomplete: nobody is guessed.
    ballots, warnings = parse("1")
    assert len(ballots[7]) == 2
    assert "document states 1" in warnings[0]
