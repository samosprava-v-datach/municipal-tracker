from __future__ import annotations

import httpx
import pymupdf

from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.trnava import TrnavaScraper, parse_grid_pdf, parse_session_page

SURNAMES = ["Baroš", "Hric", "Mráz"]
FONT = pymupdf.Font("helv").buffer


def grid_pdf(rows: list[tuple[list[tuple[float, str]], float, str]], rules: list[float]) -> bytes:
    """Build a ruled grid; a row is (title lines with y, y of the ballots, ballots)."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_font(fontname="f", fontbuffer=FONT)
    for x, name in zip([200, 220, 240, 280, 300, 320], [*SURNAMES, "Za", "Proti", "Zdržal sa"]):
        page.insert_text((x + 4, 110), name, fontname="f", fontsize=9, rotate=90)
    for y in rules:
        page.draw_line((40, y), (340, y))
    for title_lines, ballots_y, ballots in rows:
        for y, text in title_lines:
            page.insert_text((60, y), text, fontname="f", fontsize=9)
        for x, symbol in zip([200, 220, 240], ballots):
            page.insert_text((x - 2, ballots_y), symbol, fontname="f", fontsize=9)
    return doc.tobytes()


def titles(pdf: bytes) -> list[str]:
    votes, _ = parse_grid_pdf(
        pdf, session_id="1", voting_pdf_url="u", full_names={n: n for n in SURNAMES}
    )
    return [v.title for v in votes]


def test_title_wrapped_above_the_ballots_stays_with_its_vote() -> None:
    # June 2026: the ballots stand on the last line of a two-line title
    pdf = grid_pdf(
        [
            ([(132, "Lokalita Q"), (147, "odp. MR")], 146, "+N+"),
            ([(164, "Lokalita Q"), (179, "uzn. 1074")], 178, "+++"),
        ],
        rules=[120, 152, 184],
    )
    assert titles(pdf) == ["Lokalita Q odp. MR", "Lokalita Q uzn. 1074"]


def test_row_without_ballots_does_not_extend_the_title_above() -> None:
    # April 2018: titles wrap below the ballots, and the last rows were left empty
    pdf = grid_pdf(
        [([(132, "Uznesenie"), (142, "č. 905")], 132, "+0+"), ([(156, "Vystúpenie")], 156, "")],
        rules=[120, 146, 160],
    )
    assert titles(pdf) == ["Uznesenie č. 905"]


def test_minutes_link_skips_the_attendance_list_and_annexes() -> None:
    html = """
    <div id="nav-1-1-default-hor-left--zapsnica">
      <a href="download.dat?id=ATT">Prezenčná listina z 21. riadneho zasadnutia</a>
      <a href="download.dat?id=ANX">Príloha k zápisnici z 21. riadneho zasadnutia</a>
      <a href="download.dat?id=MIN">Zápisnica z 21. riadneho zasadnutia</a>
    </div>
    """
    stub = SessionStub("323", "21. riadne zasadnutie", "2026-04-28", "https://www.trnava.sk/x")
    assert parse_session_page(html, stub).minutes_url == "https://www.trnava.sk/download.dat?id=MIN"


def test_minutes_of_another_session_are_not_linked() -> None:
    def minutes(*files: str) -> str | None:
        links = "".join(
            f'<a href="download.dat?id={f}">Zápisnica z Ustanovujúceho</a>' for f in files
        )
        html = f'<div id="nav-1-1-default-hor-left--zapsnica">{links}</div>'
        stub = SessionStub("330", "Ustanovujúce", "2026-11-19", "https://www.trnava.sk/x")
        return parse_session_page(html, stub).minutes_url

    wrong = "D594B73F0B4146A4904A97B1E367C758-205B003C444BC503DFF928CFA16F1078"
    assert minutes(wrong) is None
    # The city may replace the file or add the right one
    assert minutes("NEW") == minutes(wrong, "NEW") == "https://www.trnava.sk/download.dat?id=NEW"


def test_resolutions_of_another_session_are_not_linked() -> None:
    wrong = "F0775C5299FE4689850B61EB4DE8BE62-0C4CE35AD4AD5883FDF03683D1F07A0F"
    html = f"""
    <div id="nav-1-1-default-hor-left--uznesenia"><a href="download.dat?id={wrong}">
      Uznesenia zo 6. mimoriadneho zasadnutia MZ 11. 11. 2021</a></div>"""
    stub = SessionStub("310", "6. mimoriadne", "2021-11-11", "https://www.trnava.sk/x")
    assert parse_session_page(html, stub).resolutions_url is None


def vote_card(panel_id: int, title: str, ballot: str) -> str:
    return f"""
    <div class="card">
      <h5 id="heading-{panel_id}">{title}</h5>
      <div id="accordion-hlasovanie-body-{panel_id}" aria-labelledby="heading-{panel_id}">
        <div class="row"><div>
          <span class="name">Fuzák Juraj</span><span class="vote">[{ballot}]</span>
        </div></div>
      </div>
    </div>"""


def session_votes(*cards: tuple[int, str, str]) -> list[tuple[int, str]]:
    html = "<h3>1.1 Bod</h3>" + "".join(vote_card(*card) for card in cards)
    stub = SessionStub("329", "24. riadne zasadnutie", "2026-11-10", "https://www.trnava.sk/x")
    return [(v.vote_number, v.vote_id) for v in parse_session_page(html, stub).votes]


def test_a_substitute_is_not_absent_before_the_oath(tmp_path) -> None:
    ballots = ["Chýbal(a)", "Za", "Chýbal(a)"]
    html = "<h3>1.1 Bod</h3>" + "".join(
        vote_card(n, f"Uznesenie {n}", b).replace("Fuzák Juraj", "Ondrejech Patrik")
        for n, b in enumerate(ballots)
    )
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=html)))
    stub = SessionStub("330", "Ustanovujúce", "2026-11-19", "https://www.trnava.sk/x")
    session = TrnavaScraper(get_jurisdiction("trnava"), tmp_path).fetch_session(client, stub)
    assert [[r.status for r in v.records] for v in session.votes] == [[], ["ZA"], ["NEPRITOMNY"]]


def test_session_imported_twice_is_counted_once() -> None:
    # November 2026: the whole session has two sets of ids, and the page shows them in pairs
    assert session_votes(
        (10, "Program", "Za"),
        (12, "Program", "Za"),
        (11, "Uznesenie", "Proti"),
        (13, "Uznesenie", "Proti"),
    ) == [(1, "trnava-329-10"), (2, "trnava-329-11")]


def test_repeated_equal_votes_are_kept() -> None:
    votes = [(10, "odporúčanie MR", "Za"), (11, "odporúčanie MR", "Za"), (12, "Uznesenie", "Za")]
    assert len(session_votes(*votes)) == 3
    assert len(session_votes(*votes[:2])) == 2
