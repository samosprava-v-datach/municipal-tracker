from __future__ import annotations

import httpx
import pymupdf

from municipal_tracker.models import CouncilorVote, RawVote
from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.tsk import (
    TskScraper,
    drop_absences_before_oath,
    parse_tsk_date,
)

BASE = "/uradna-tabula/zasadnutia-zastupitelstva-tsk/zasadnutia-zastupitelstva-tsk/"


def _item(page_id: int, title: str, published: str) -> str:
    return (
        f'<div class="list_item"><h2><a href="{BASE}clanok-{page_id}.html?page_id={page_id}">'
        f'{title}</a></h2><span class="list_item__meta-date">{published}</span></div>'
    )


def test_discovers_whole_oldest_term_and_only_sessions(tmp_path) -> None:
    pages = {
        n: _item(1000 - n, f"{n}. zasadnutie Zastupiteľstva TSK", "10.&nbsp;mája&nbsp;2021")
        for n in range(1, 11)
    }
    # A page without any session must not end the search
    pages[4] = _item(900, "Pozvánka na XXIX. zasadnutie Zastupiteľstva TSK", "28. apríla 2021")
    pages[9] = _item(901, "Oznámenie o zrušení termínu zasadnutia", "13. marca 2020")
    pages[11] = _item(989, "I. zasadnutie Zastupiteľstva TSK", "13. novembra 2017") + _item(
        988, "XXVI. zasadnutie Zastupiteľstva TSK", "25. septembra 2017"
    )
    pages[12] = _item(987, "XXV. zasadnutie Zastupiteľstva TSK", "3. júla 2017")
    pages[13] = _item(986, "XXIV. zasadnutie Zastupiteľstva TSK", "2. mája 2017")
    requested: list[int] = []

    def portal(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", 1))
        requested.append(page)
        return httpx.Response(200, text=pages.get(page, ""))

    scraper = TskScraper(JURISDICTIONS["tsk"], tmp_path)
    with httpx.Client(transport=httpx.MockTransport(portal)) as client:
        ids = {s.session_id for s in scraper.discover_sessions(client)}

    assert ids == {str(1000 - n) for n in (1, 2, 3, 5, 6, 7, 8, 10, 11)}
    assert requested == list(range(1, 13))


def test_session_date_and_resolutions_come_from_the_session_details(tmp_path) -> None:
    page = """
    <p>Zmena zo dňa 1.2.2020</p>
    <span class="index-metadata__date">29.&nbsp;augusta&nbsp;2021</span>
    <table><tr><th>Dátum konania:</th><td>28.&nbsp;augusta&nbsp;2021</td></tr>
    <tr><td><a href="/buxus/docs/vzn/oprava_uznesenia_799.pdf">x</a>
    <a href="/buxus/docs/vzn/Uznesenie Z TSK.pdf">x</a></td></tr></table>
    """
    portal = httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    scraper = TskScraper(JURISDICTIONS["tsk"], tmp_path)
    stub = SessionStub("845907", "XXXI. zasadnutie", None, "https://www.tsk.sk/x")
    with httpx.Client(transport=portal) as client:
        session = scraper.fetch_session(client, stub)

    assert session.session_date == "2021-08-28"
    assert session.resolutions_url == "https://www.tsk.sk/buxus/docs/vzn/Uznesenie Z TSK.pdf"


def test_parses_dates_with_month_names() -> None:
    assert parse_tsk_date("11.\xa0decembra\xa02017") == "2017-12-11"
    assert parse_tsk_date("6. júla 2022") == "2022-07-06"
    assert parse_tsk_date("6. júna 2022") == "2022-06-06"


def _pdf(lines: list[list[tuple[str, bool]]]) -> bytes:
    """Create a PDF with lines of (text, bold) spans."""
    doc = pymupdf.open()
    page = doc.new_page()
    font, bold_font = pymupdf.Font("helv"), pymupdf.Font("hebo")
    writer = pymupdf.TextWriter(page.rect)
    for i, line in enumerate(lines):
        x = 40.0
        for text, bold in line:
            _, end = writer.append((x, 40 + 14 * i), text, bold_font if bold else font, 10)
            x = end.x
    writer.write_text(page)
    return doc.tobytes()


def _voting_pdf(names: list[list[tuple[str, bool]]], count: int) -> bytes:
    head = ["Číslo hlasovania: 1", "Číslo bodu: 1.", "Otvorenie", f"Za: {count}", "Proti: 0"]
    return _pdf([[(text, False)] for text in head] + [[("Za:", True)]] + names)


def _fetch(tmp_path, voting: bytes, attendance: bytes | None = None, title="II. zasadnutie"):
    links = '<a href="/docs/hlasovanie_1-1-2026.pdf">x</a>'
    if attendance:
        links += '<a href="/docs/prezencna-listina.pdf">x</a>'

    def portal(request: httpx.Request) -> httpx.Response:
        if "hlasovanie" in request.url.path:
            return httpx.Response(200, content=voting)
        if "prezencna" in request.url.path:
            return httpx.Response(200, content=attendance)
        return httpx.Response(200, text=links)

    scraper = TskScraper(JURISDICTIONS["tsk"], tmp_path)
    stub = SessionStub("1", title, None, "https://www.tsk.sk/x")
    with httpx.Client(transport=httpx.MockTransport(portal)) as client:
        return scraper.fetch_session(client, stub)


def test_councilors_absent_all_day_come_from_the_attendance_list(tmp_path) -> None:
    voting = _voting_pdf([[("Mgr. Peter ", False), ("Prvý", True)]], 1)
    rows = [
        "Prezenčná listina poslancov TSK",
        *("1.", "Mgr. Peter PRVÝ, PhD.", "PRÍTOMNÝ"),
        *("2.", "MUDr. Zuzana DRUHÁ, MPH", "OSPRAVEDLNENÁ"),
        *("3.", "Ing. Ján TRETÍ", "NEOSPRAVEDLNENÝ"),
    ]
    session = _fetch(tmp_path, voting, _pdf([[(row, False)] for row in rows]))

    assert [(r.councilor_name, r.status) for r in session.votes[0].records] == [
        ("Mgr. Peter Prvý", "ZA"),
        ("MUDr. Zuzana Druhá, MPH", "NEPRITOMNY"),
        ("Ing. Ján Tretí", "NEPRITOMNY"),
    ]


def test_attendance_list_that_does_not_match_the_votes_is_not_used(tmp_path) -> None:
    voting = _voting_pdf([[("Mgr. Peter ", False), ("Prvý", True)]], 1)
    rows = ["1.", "Mgr. Peter PRVY-NOVÝ", "PRÍTOMNÝ", "2.", "Ing. Ján TRETÍ", "OSPRAVEDLNENÝ"]
    session = _fetch(tmp_path, voting, _pdf([[(row, False)] for row in rows]))

    assert len(session.votes[0].records) == 1
    assert "attendance list" in session.warnings[0]


def test_nobody_is_absent_before_taking_the_oath(tmp_path) -> None:
    voting = _voting_pdf([[("Mgr. Peter ", False), ("Prvý", True)]], 1)
    rows = ["1.", "Mgr. Peter PRVÝ", "PRÍTOMNÝ", "2.", "Ing. Ján TRETÍ", "OSPRAVEDLNENÝ"]
    attendance = _pdf([[(row, False)] for row in rows])
    session = _fetch(tmp_path, voting, attendance, "Ustanovujúce zasadnutie: zložili sľuby")

    assert len(session.votes[0].records) == 1
    assert session.warnings == []


def _vote(number: int, *records: tuple[str, str]) -> RawVote:
    ballots = [CouncilorVote(name, status, "") for name, status in records]
    return RawVote(str(number), number, "", None, "", records=ballots)


def test_votes_before_the_oath_are_not_absences() -> None:
    votes = [
        _vote(1, ("Mgr. Dominika Vážna", "NEPRITOMNY"), ("Ing. Ján Daňo", "NEPRITOMNY")),
        _vote(2, ("Mgr. Dominika Vážna", "ZA"), ("Ing. Ján Daňo", "ZA")),
        _vote(3, ("Mgr. Dominika Vážna", "NEPRITOMNY"), ("Ing. Ján Daňo", "ZA")),
    ]
    drop_absences_before_oath(votes, ["Mgr. Dominika Vážna"])

    assert [len(v.records) for v in votes] == [1, 2, 2]
    assert votes[0].records[0].councilor_name == "Ing. Ján Daňo"


def test_name_without_bold_surname_is_not_merged_with_the_next_one(tmp_path) -> None:
    # Votes 21-23 of 28 January 2019: both names share one text span
    names = [
        [("Ing. Pavol ", False), ("Bagin", True)],
        [("MUDr.  Igor Steiner, MPH JUDr. Ing. Jozef ", False), ("Stopka, PhD.", True)],
    ]
    session = _fetch(tmp_path, _voting_pdf(names, 3))

    assert [r.councilor_name for r in session.votes[0].records] == [
        "Ing. Pavol Bagin",
        "MUDr. Igor Steiner, MPH",
        "JUDr. Ing. Jozef Stopka, PhD.",
    ]
