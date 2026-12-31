from __future__ import annotations

import pymupdf
import pytest

from municipal_tracker.scrapers.bbsk import (
    parse_bbsk_attendance_pdf,
    parse_bbsk_show_of_hands_pdf,
    parse_bbsk_vote_pdf,
)
from municipal_tracker.scrapers.nitra import parse_printed_dates
from municipal_tracker.scrapers.pdf_voting import (
    _extract_names,
    _Line,
    _Span,
    parse_slovak_voting_pdf,
    parse_slovak_voting_pdfs,
    parse_vote_table_pdf,
)
from municipal_tracker.scrapers.presov import parse_mark_table_pdf
from municipal_tracker.scrapers.trnava import parse_grid_pdf

REGULAR, BOLD = pymupdf.Font("helv"), pymupdf.Font("hebo")


def make_pdf(*pages: list[tuple[float, float, str, bool]]) -> bytes:
    """Build a PDF from (x, y, text, is_bold) runs, written in the given order."""
    doc = pymupdf.open()
    for runs in pages:
        page = doc.new_page()
        for x, y, text, bold in runs:
            writer = pymupdf.TextWriter(page.rect)
            writer.append((x, y), text, font=BOLD if bold else REGULAR, fontsize=10)
            writer.write_text(page)
    return doc.tobytes()


def heading(number: int, y: float, **totals: int) -> list[tuple[float, float, str, bool]]:
    texts = [
        (f"Číslo hlasovania: {number}", True),
        ("Číslo bodu: 4.", True),
        ("Návrh na predaj pozemkov", True),
        ("v predloženom znení", True),
        ("Poslanci mestského zastupiteľstva hlasovali nasledovne:", False),
        (f"Za: {totals.get('za', 0)}", False),
        (f"Proti: {totals.get('proti', 0)}", False),
        (f"Zdržali sa: {totals.get('zdrzali', 0)}", False),
        (f"Nehlasovali: {totals.get('nehlasovali', 0)}", False),
        (f"Prítomní: {sum(totals.values())}", False),
    ]
    return [(70, y + 14 * i, text, bold) for i, (text, bold) in enumerate(texts)]


def person(x: float, y: float, first: str, last: str) -> list[tuple[float, float, str, bool]]:
    text = f"{first} "
    return [(x, y, text, False), (x + REGULAR.text_length(text, 10), y, last, True)]


def parse(*pages: list[tuple[float, float, str, bool]]):
    return parse_slovak_voting_pdf(
        make_pdf(*pages),
        session_id="s1",
        voting_pdf_url="https://example.test/h.pdf",
        jurisdiction_slug="test",
    )


def ballots(vote) -> dict[str, str]:
    return {r.councilor_name: r.status for r in vote.records}


def test_votes_flow_across_page_breaks_and_share_pages() -> None:
    votes, warnings = parse(
        [
            *heading(1, 500, za=2, proti=1),
            (80, 660, "Za:", True),
            *person(70, 680, "Ing. Drahoslav", "Bočák"),
        ],
        [
            *person(70, 40, "Mgr. Kamil", "Bystrický"),
            (80, 70, "Proti:", True),
            *person(70, 90, "Peter", "Hošták"),
            *heading(2, 150, za=2),
            (80, 310, "Za:", True),
            *person(70, 330, "Ing. Drahoslav", "Bočák"),
            *person(300, 330, "Peter", "Hošták"),
        ],
    )
    assert warnings == []
    assert [v.vote_number for v in votes] == [1, 2]
    assert ballots(votes[0]) == {
        "Ing. Drahoslav Bočák": "ZA",
        "Mgr. Kamil Bystrický": "ZA",
        "Peter Hošták": "PROTI",
    }
    assert ballots(votes[1]) == {
        "Ing. Drahoslav Bočák": "ZA",
        "Peter Hošták": "ZA",
        "Mgr. Kamil Bystrický": "NEPRITOMNY",
    }
    assert votes[0].title == "Návrh na predaj pozemkov v predloženom znení"
    assert votes[1].source_url.endswith("#page=2")


def test_wrapped_surnames_join_their_own_cell_and_headings_are_dropped() -> None:
    votes, warnings = parse(
        [
            *heading(1, 100, za=3),
            (80, 260, "Za:", True),
            *person(70, 280, "Mgr. Jakub", "Gajdoší"),
            *person(300, 280, "Mgr. Radovan", "Ocharovich"),
            (70, 293, "k", True),
            *person(70, 320, "Ing. Pavol", "Puskeiler"),
            (400, 325, "MESTO PREŠOV", True),
        ]
    )
    assert warnings == []
    assert list(ballots(votes[0])) == [
        "Mgr. Jakub Gajdošík",
        "Mgr. Radovan Ocharovich",
        "Ing. Pavol Puskeiler",
    ]


def test_all_bold_document_splits_cells_and_joins_degrees() -> None:
    page = [
        *heading(1, 100, za=4),
        (80, 260, "Za:", True),
        (70, 280, "MUDr. Zuzana Baková,", True),
        (70, 293, "PhD.", True),
        (300, 280, "PhDr. Rudolfa Novotná Ing. Milan Panáček", True),
        (70, 320, "Michal Bartek", True),
    ]
    votes, warnings = parse([(x, y, text, True) for x, y, text, _ in page])
    assert warnings == []
    assert list(ballots(votes[0])) == [
        "MUDr. Zuzana Baková, PhD.",
        "PhDr. Rudolfa Novotná",
        "Ing. Milan Panáček",
        "Michal Bartek",
    ]


@pytest.mark.parametrize("number", ["2027", "13/2022", "31.12.2026"])
def test_a_number_on_its_own_line_belongs_to_the_title(number: str) -> None:
    # Trenčín, 9 December 2026: "... na rok" and "2027" below it. Žilina, 13 December 2022: "č."
    # and "13/2022". Nitra: a budget table with the number of a row in its own cell.
    def page(*extra: tuple[float, float, str, bool]) -> list[tuple[float, float, str, bool]]:
        runs = heading(1, 60, za=1)
        body = [(x, y + 28, text, bold) for x, y, text, bold in runs[4:]]
        names = [(70, 260, "Za:", True), *person(70, 280, "Mgr. Ján", "Novák")]
        return [*runs[:4], *extra, *body, *names]

    title = "Návrh na predaj pozemkov v predloženom znení"
    votes, warnings = parse(page((70, 116, number, True)))
    assert (votes[0].title, warnings) == (f"{title} {number}", [])
    table = [(70, 116, "Dopĺňa sa", True), (70, 130, number, True), (110, 130, "Dane", True)]
    votes, warnings = parse(page(*table))
    assert (votes[0].title, warnings) == (f"{title} Dopĺňa sa {number} Dane", [])
    # The same text at the edge of the page is its number or the date of printing.
    for y in (20, 800):
        votes, warnings = parse(page((300, y, number, True)))
        assert (votes[0].title, warnings) == (title, [])


@pytest.mark.parametrize(
    ("title", "result"),
    [
        # Votes of Nitra: 2023-09-21 no. 71, 2023-02-02 no. 51, 2025-01-30 no. 5, 2024-10-24 no. 40
        (["Obytná štvrť“ – „schvaľuje“ – Návrh", "nebol schválený."], "NEPRIJATE"),
        (["„Borina + 42 500 EUR“ - Položka nebola", "schválená."], "NEPRIJATE"),
        (["o strate právnej subjektivity“ - Návrh nebol prijatý."], "NEPRIJATE"),
        (["o návrhu na uznesenie – Návrh bol", "schválený."], "PRIJATE"),
        (["uznesenie, ktorým v roku 2022 bol", "schválený zámer odpredaja"], None),
    ],
)
def test_printed_result_is_read_also_when_it_wraps(title: list[str], result: str | None) -> None:
    lines = heading(1, 70, za=1)
    lines[2:4] = [(70, 98 + 14 * i, text, True) for i, text in enumerate(title)]
    votes, _ = parse([*lines, (70, 230, "Za:", True), *person(70, 244, "Miloslav", "Špoták")])
    assert votes[0].result == result


def test_dash_below_the_list_is_not_part_of_a_name() -> None:
    # Nitra, 2025-06-26 no. 80
    votes, _ = parse(
        [
            *heading(80, 70, za=1),
            (70, 230, "Za:", True),
            *person(74, 254, "Miloslav", "Špoták"),
            (71, 273, "-", True),
        ]
    )
    assert ballots(votes[0]) == {"Miloslav Špoták": "ZA"}


def test_space_printed_only_as_a_gap_is_kept() -> None:
    # Trnava region, 2014-02-05 no. 27: the second word is moved by 0.13 of the font size
    lines = heading(27, 70, za=1)
    after = 70 + BOLD.text_length("Voľba", 10) + 1.34
    lines[2:4] = [(70, 98, "Voľba", True), (after, 98, "hlavného kontrolóra", True)]
    votes, _ = parse([*lines, (70, 230, "Za:", True), *person(70, 244, "Miloslav", "Špoták")])
    assert votes[0].title == "Voľba hlavného kontrolóra"


def test_page_number_inside_a_title_that_continues_on_the_next_page() -> None:
    first, second = heading(1, 700, za=1)[:3], heading(1, 60, za=1)[3:]
    votes, warnings = parse(
        [*first, (290, 795, "31", False)],
        [*second, (70, 240, "Za:", True), *person(70, 260, "Mgr. Ján", "Novák")],
    )
    assert warnings == []
    assert votes[0].title == "Návrh na predaj pozemkov v predloženom znení"


def test_number_below_the_title_of_an_agenda_item_belongs_to_it() -> None:
    # TTSK, 5 February 2014: "... na 1.polrok" and "2014" below it, above the vote
    def vote(y: float, number: int) -> list[tuple[float, float, str, bool]]:
        rows = [f"Číslo hlasovania: {number}", "Za: 1", "Hlasovali Za:"]
        lines = [(110.0, y + 14 * i, text, True) for i, text in enumerate(rows)]
        return [*lines, (110.0, y + 42, "Sova Roman, Ing.", False)]

    item = [(89, 140, "9.", True), (110, 140, "Harmonogram na 1.polrok", True)]
    votes, warnings = parse([*vote(60, 1), *item, (110, 154, "2014", True), *vote(180, 2)])
    assert warnings == []
    assert votes[1].title == "Harmonogram na 1.polrok 2014"
    assert ballots(votes[0]) == {"Sova Roman, Ing.": "ZA"}


def test_total_mismatch_is_reported_and_nobody_is_marked_absent() -> None:
    votes, warnings = parse(
        [
            *heading(1, 60, za=2),
            (80, 220, "Za:", True),
            *person(70, 240, "Ing. Drahoslav", "Bočák"),
            *person(300, 240, "Peter", "Hošták"),
            *heading(2, 300, za=2),
            (80, 460, "Za:", True),
            *person(70, 480, "Ing. Drahoslav", "Bočák"),
        ]
    )
    assert len(warnings) == 1
    assert "parsed 1 x ZA, document states 2" in warnings[0]
    assert ballots(votes[1]) == {"Ing. Drahoslav Bočák": "ZA"}


def test_printed_dates_come_from_the_heading_only() -> None:
    pdf = make_pdf(
        [
            (70, 60, "Hlasovania zo zasadnutia konaného dňa 19.11.2026", True),
            (70, 90, "Číslo hlasovania: 1", True),
            (70, 110, "Zmluva s účinnosťou od 01.01.2025", True),
        ]
    )
    assert parse_printed_dates(pdf) == ["2026-11-19"]


def test_bbsk_footer_totals_are_not_a_councilor() -> None:
    pdf = make_pdf(
        [
            (42, 94, "Riadok", False),
            (114, 94, "Poslanec", False),
            (495, 94, "Hlasoval(a)", False),
            (54, 115, "1", False),
            (112, 115, "Ferenc Auxt", False),
            (306, 115, "2", False),
            (495, 115, "Za", False),
            (44, 724, "Neprítomných:", False),
            (166, 724, "17", False),
            (362, 724, "Proti:", False),
            (397, 724, "0", False),
        ]
    )
    vote, warnings = parse_bbsk_vote_pdf(pdf, vote_id="v", vote_number=1, source_url="u")
    assert warnings == []
    assert ballots(vote) == {"Ferenc Auxt": "ZA"}


@pytest.mark.parametrize("stored_order", [(0, 1, 2, 3), (2, 1, 0, 3)])
def test_bbsk_title_is_read_from_the_visible_header(stored_order: tuple[int, ...]) -> None:
    title = [
        (185, 41, "VÝSLEDOK HLASOVANIA č. 42 - BOD č.16 - Správa za obdobie I.", False),
        (185, 52, "polroka 2023", False),
    ]
    note = [(46, 68, "Poznámka: Návrh poslanca", False), (46, 78, "Jozefa Nováka", False)]
    session = [
        (44, 92, "Zasadnutie 202304 - 6. zasadnutie Zastupiteľstva BBSK", False),
        (459, 92, "Dňa: 01.07.2023 09:07:30", False),
    ]
    table = [
        (42, 105, "Riadok", False),
        (114, 105, "Poslanec", False),
        (495, 105, "Hlasoval(a)", False),
        (54, 120, "1", False),
        (112, 120, "Ferenc Auxt", False),
        (306, 120, "2", False),
        (495, 120, "ZA", False),
        (406, 809, "H.E.R. Systém © A.S.Partner, s.r.o., Košice", False),
    ]
    blocks = [title, note, session, table]
    pdf = make_pdf([run for i in stored_order for run in blocks[i]])

    vote, warnings = parse_bbsk_vote_pdf(pdf, vote_id="v", vote_number=1, source_url="u")

    assert warnings == []
    assert vote.title == "Správa za obdobie I. polroka 2023 — Návrh poslanca Jozefa Nováka"
    assert (vote.vote_number, vote.agenda_item) == (42, "Bod 16")
    assert ballots(vote) == {"Ferenc Auxt": "ZA"}


def show_of_hands(present: int, za: int, proti: int = 0, zdrzalo: int = 0) -> bytes:
    texts = [
        "HLASOVANIE ZDVIHNUTÍM RUKY",
        "HLASOVANIE Č.:",
        ".......3...............",
        "K bodu programu:",
        "SCHVÁLENIE NÁVRHOV – POTVRDENIE ZLOŽENIA",
        "SĽUBU",
        *("POČET PRÍTOMNÝCH:", str(present), "ZA HLASOVALO:", str(za)),
        *("PROTI HLASOVALO:", str(proti), "ZDRŽALO SA:", str(zdrzalo)),
        "Pozn. neprítomní: p. Kaliská",
    ]
    return make_pdf([(70, 60 + 20 * i, text, False) for i, text in enumerate(texts)])


def attendance_pdf(*rows: tuple[int, str, str]) -> bytes:
    cells = [text for number, name, mark in rows for text in (str(number), name, mark)]
    return make_pdf(
        [(70, 60 + 20 * i, text, False) for i, text in enumerate(["Účasť", *cells, "P – prítomný"])]
    )


ATTENDANCE = {"JUDr. Tomáš Abel, PhD.": True, "Attila Halász": True, "Mgr. Elena Kaliská": False}


def test_bbsk_attendance_list() -> None:
    abel, halasz, kaliska = ATTENDANCE
    pdf = attendance_pdf((1, abel, "P"), (2, halasz, "P"), (3, kaliska, "O"))
    assert parse_bbsk_attendance_pdf(pdf) == ATTENDANCE
    # A row that could not be read makes the list unusable
    assert parse_bbsk_attendance_pdf(attendance_pdf((1, abel, "P"), (3, kaliska, "O"))) == {}


def test_bbsk_unanimous_show_of_hands_gives_every_ballot() -> None:
    vote, warnings = parse_bbsk_show_of_hands_pdf(
        show_of_hands(present=2, za=2), ATTENDANCE, vote_id="v", source_url="u"
    )
    assert warnings == []
    assert (vote.vote_number, vote.title) == (3, "SCHVÁLENIE NÁVRHOV – POTVRDENIE ZLOŽENIA SĽUBU")
    assert ballots(vote) == {
        "JUDr. Tomáš Abel, PhD.": "ZA",
        "Attila Halász": "ZA",
        "Mgr. Elena Kaliská": "NEPRITOMNY",
    }


@pytest.mark.parametrize(
    ("pdf", "attendance"),
    [
        (show_of_hands(present=2, za=1, proti=1), ATTENDANCE),  # who was against is unknown
        (show_of_hands(present=2, za=1), ATTENDANCE),  # somebody did not vote
        (show_of_hands(present=1, za=1), ATTENDANCE),  # somebody left the room
        (show_of_hands(present=2, za=2), {}),  # no attendance list
    ],
)
def test_bbsk_show_of_hands_never_guesses_ballots(pdf: bytes, attendance: dict) -> None:
    vote, warnings = parse_bbsk_show_of_hands_pdf(pdf, attendance, vote_id="v", source_url="u")
    assert vote is None
    assert len(warnings) == 1


def test_alternative_heading_is_a_vote() -> None:
    page = heading(1, 100, za=1) + [(80, 260, "Za:", True), *person(70, 280, "Karol", "Čepec")]
    page[0] = (70, 100, "Hlasovanie číslo: 1", True)
    votes, warnings = parse(page)
    assert warnings == []
    assert ballots(votes[0]) == {"Karol Čepec": "ZA"}


def test_unrecognized_votes_are_reported() -> None:
    page = heading(1, 100, za=1)
    page[0] = (70, 100, "Skúšobné hlasovanie", True)
    votes, warnings = parse(page)
    assert votes == []
    assert "recognized 0 votes, document contains 1" in warnings[0]


def test_table_stored_after_the_rest_of_the_page_is_read_first() -> None:
    votes, warnings = parse(
        [*heading(1, 600, za=2), (80, 750, "Za:", True), *person(70, 770, "Karol", "Čepec")],
        [
            *heading(2, 300, za=1),
            (80, 450, "Za:", True),
            *person(70, 470, "Karol", "Čepec"),
            *person(70, 60, "Ondrej", "Šoška"),
        ],
    )
    assert warnings == []
    assert ballots(votes[0]) == {"Karol Čepec": "ZA", "Ondrej Šoška": "ZA"}


def test_remote_councilors_vote_by_their_stated_ballot() -> None:
    votes, _ = parse(
        [
            *heading(1, 60, za=2, proti=1),
            (80, 220, "Za:", True),
            *person(70, 240, "Karol", "Čepec"),
            (80, 280, "Nehlasovali:", True),
            *person(70, 300, "Ondrej", "Šoška"),
            (70, 340, "Hlasovanie poslancov vo videokonferencii ZOOM:", False),
            (70, 360, "PhDr. Miroslav Benko, MBA - ZA", False),
            (70, 380, "Ondrej Šoška - PROTI", False),
        ]
    )
    assert ballots(votes[0]) == {
        "Karol Čepec": "ZA",
        "PhDr. Miroslav Benko, MBA": "ZA",
        "Ondrej Šoška": "PROTI",
    }


def test_session_in_several_files_keeps_all_votes_once() -> None:
    def day(number: int, name: str) -> bytes:
        page = heading(number, 100, za=1)
        return make_pdf([*page, (80, 260, "Za:", True), *person(70, 280, "Karol", name)])

    votes, warnings = parse_slovak_voting_pdfs(
        [("a", day(1, "Čepec")), ("copy", day(1, "Čepec")), ("b", day(1, "Haas"))],
        session_id="s",
        jurisdiction_slug="test",
    )
    assert warnings == []
    assert [v.source_url for v in votes] == ["a#page=1", "b#page=1"]
    assert ballots(votes[1]) == {"Karol Haas": "ZA", "Karol Čepec": "NEPRITOMNY"}
    assert len({v.vote_id for v in votes}) == 2


def test_agenda_title_printed_before_its_vote_is_not_shared_with_the_previous_one() -> None:
    def vote(y: float, number: int, name: str) -> list[tuple[float, float, str, bool]]:
        rows = [f"Číslo hlasovania: {number}", "Spolu: 1", "Neprítomných: 0", "Za: 1"]
        rows += ["Proti: 0", "Zdržalo sa: 0", "Nehlasovalo: 0", "Poznámka:", "Hlasovali Za:"]
        lines = [(110.0, y + 14 * i, text, True) for i, text in enumerate(rows)]
        return [*lines, (110.0, y + 14 * len(rows), name, False)]

    votes, warnings = parse(
        [
            (89, 60, "1.", True),
            (110, 60, "Návrh rozpočtu", True),
            *vote(90, 1, "Sova Roman, Ing."),
            (89, 240, "2. Návrh na schválenie dotácií", True),
            (110, 254, "aktivít 2015", True),
            *vote(280, 2, "Sova Roman, Ing."),
        ]
    )
    assert warnings == []
    assert [v.title for v in votes] == [
        "Návrh rozpočtu",
        "Návrh na schválenie dotácií aktivít 2015",
    ]
    assert ballots(votes[0]) == {"Sova Roman, Ing.": "ZA"}


def test_vote_table_pdf() -> None:
    header = [(177, 73, "Výsledok hlasovania č. 4 - bod č. 2. - Rozpočet", True)]
    rows = [
        ("Ing. Remo Cicutto", "ZA"),
        ("Peter Dvoran", "NEPRÍTOMNÝ"),
        ("László Pék", "ZDRŽAL SA"),
    ]
    cells = []
    for i, (name, status) in enumerate(rows):
        cells += [(80, 160 + 12 * i, str(i + 1), False), (159, 160 + 12 * i, name, False)]
        cells += [(439, 160 + 12 * i, status, False)]
    other = [(177, 73, "Výsledok hlasovania č. 5 - bod č. 3/a - Rôzne", True), *cells[:3]]
    vote, second = parse_vote_table_pdf(
        make_pdf([*header, *cells], other),
        session_id="s",
        voting_pdf_url="u",
        jurisdiction_slug="ttsk",
    )
    assert (second.vote_number, second.title, len(second.records)) == (5, "Rôzne", 1)
    assert (vote.vote_number, vote.title, vote.agenda_item) == (4, "Rozpočet", "Bod 2")
    assert ballots(vote) == {
        "Ing. Remo Cicutto": "ZA",
        "Peter Dvoran": "NEPRITOMNY",
        "László Pék": "ZDRZAL_SA",
    }


def test_vote_table_pdf_with_a_time_beside_the_degree_and_a_repeated_row() -> None:
    rows = [
        ("Novák", "Ján", "Mgr. Apr 17; 2023 10:08:26", "Za"),
        ("Horváthová", "Eva", "MPH, MHA Apr 17; 2023 10:08:26", "Za"),
        ("Kováč", "Peter", "Ing. Apr 17; 2023 10:08:27", "Proti"),
        ("Kováč", "Peter", "Ing. Apr 17; 2023 10:08:27", "Proti"),
    ]
    cells = [(120.0, 73.0, "Výsledok hlasovania č. 6 - bod č. 3 - Rôzne", True)]
    for i, row in enumerate(rows):
        xs = (80.0, 170.0, 240.0, 460.0)
        cells += [(x, 160.0 + 12 * i, text, False) for x, text in zip(xs, row)]
    (vote,) = parse_vote_table_pdf(
        make_pdf(cells), session_id="s", voting_pdf_url="u", jurisdiction_slug="zsk"
    )
    assert [(r.councilor_name, r.status) for r in vote.records] == [
        ("Novák Ján Mgr.", "ZA"),
        ("Horváthová Eva MPH, MHA", "ZA"),
        ("Kováč Peter Ing.", "PROTI"),
    ]


def test_a_sum_in_the_resolution_is_not_the_list_of_names() -> None:
    # Nitra, 18 November 2025: the bold number of a paragraph after "Spolu:" cut the vote off
    rows = heading(1, 80, za=1)
    rows[4:4] = [(70, 270, "Spolu:", False), (70, 284, "8.", True)]
    rows = [(x, 80 + 14 * i, text, bold) for i, (x, _, text, bold) in enumerate(rows)]
    y = rows[-1][1] + 14
    page = [*rows, (70, y, "Za:", False), *person(70, y + 14, "Mgr. Ján", "Novák")]
    votes, _ = parse_slovak_voting_pdf(
        make_pdf(page), session_id="s", voting_pdf_url="u", jurisdiction_slug="nitra"
    )
    assert [ballots(v) for v in votes] == [{"Mgr. Ján Novák": "ZA"}]


def test_surname_wrapped_under_a_cell_that_is_higher_than_its_line() -> None:
    # Žilina, 12 December 2023: the second cell of a line stood 12 points above the first one
    def line(y: float, *spans: tuple[str, bool, float, float]) -> _Line:
        parts = [_Span(text, bold, x, x + 80, top) for text, bold, x, top in spans]
        return _Line(1, y, "".join(sp.text for sp in parts), parts)

    lines = [
        line(
            112,
            ("Ing. Ján ", False, 70, 112),
            ("Novák", True, 151, 112),
            ("Mgr. Eva ", False, 300, 100),
        ),
        line(112, ("Horváthová", True, 300, 112)),
    ]
    assert _extract_names(lines) == ["Ing. Ján Novák", "Mgr. Eva Horváthová"]


def test_degrees_stay_with_their_own_councilor() -> None:
    def line(y: float, *spans: tuple[str, bool, float]) -> _Line:
        parts = [_Span(text, bold, x, x + 6 * len(text), y) for text, bold, x in spans]
        return _Line(1, y, "".join(sp.text for sp in parts), parts)

    # Žilina, 16 November 2026: degrees follow the bold surname, in the same line or below it
    lines = [
        line(262, ("JUDr. Jozef ", False, 42), ("Augustín", True, 115), (", ", False, 165)),
        line(276, ("PhD., LL. ", False, 70)),
        line(290, ("M. ", False, 80)),
        line(269, ("MUDr. Jana ", False, 260), ("Paučinová", True, 326), (", MBA", False, 380)),
        line(306, ("Mgr. Denis ", False, 50), ("Cáder", True, 117)),
        line(294, ("Ondrej ", False, 300), ("Šoška", True, 342)),
        # Trenčín, 2 April 2025: the comma tells whose degree it is; "MBA" may also come first
        line(
            330, ("Ing. Miloš ", False, 50), ("Mičega", True, 116), (", MBA Mgr. Eva ", False, 152)
        ),
        line(330, ("Lorencová", True, 243), (" MBA Peter ", False, 300), ("Hošták", True, 366)),
    ]
    lines[-2:] = [line(330, *((s.text, s.bold, s.x0) for ln in lines[-2:] for s in ln.spans))]
    assert _extract_names(lines) == [
        "JUDr. Jozef Augustín, PhD., LL. M.",
        "MUDr. Jana Paučinová, MBA",
        "Mgr. Denis Cáder",
        "Ondrej Šoška",
        "Ing. Miloš Mičega, MBA",
        "Mgr. Eva Lorencová",
        "MBA Peter Hošták",
    ]


def test_leading_degree_after_a_complete_name_belongs_to_the_next_one() -> None:
    # TSK, 18 December 2026: all names are bold and neighbouring cells share a line
    text = "MVDr. Ladislav Smatana JUDr. Ing. Jozef Stopka, PhD. Mgr.  Branislav Gigac"
    spans = [_Span(text, True, 74, 560, 100)]
    assert _extract_names([_Line(1, 100, text, spans)]) == [
        "MVDr. Ladislav Smatana",
        "JUDr. Ing. Jozef Stopka, PhD.",
        "Mgr. Branislav Gigac",
    ]


def test_trnava_grid_pdf() -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    columns = ["Predmet", "Baroš", "Hric", "Mráz", "Novota", "Uhlík", "Za", "Proti", "Zdržal sa"]
    xs = [60, 200, 220, 240, 260, 280, 320, 340, 360]
    page.insert_font(fontname="f", fontbuffer=REGULAR.buffer)
    for x, name in zip(xs[1:], columns[1:]):
        page.insert_text((x + 4, 140), name, fontname="f", fontsize=9, rotate=90)
    cells = ["Program", "+", "A", "0", "-", "N", "1", "1", "2"]
    for x, text in zip(xs, cells):
        page.insert_text((x - 2 if x > 60 else x, 160), text, fontname="f", fontsize=9)
    votes, warnings = parse_grid_pdf(
        doc.tobytes(),
        session_id="1",
        voting_pdf_url="u",
        full_names={n: f"{n} Ján" for n in columns[1:6]},
    )
    assert votes[0].title == "Program"
    assert ballots(votes[0]) == {
        "Baroš Ján": "ZA",
        "Hric Ján": "NEPRITOMNY",
        "Mráz Ján": "ZDRZAL_SA",
        "Novota Ján": "PROTI",
        "Uhlík Ján": "NEHLASOVAL",
    }
    assert warnings == ["Vote trnava-1-1: parsed 1 x Zdržal sa, document states 2"]


def test_presov_mark_table_pdf() -> None:
    marks = {"Lukáš Anderko": 394, "Peter Šulík": 432, "Rudolf Voit": 470, "Zuzana Tkáčová": 509}
    page = [
        (71, 75, "Číslo hlasovania: 2 k návrhu na zriadenie", True),
        (71, 88, "Mandátovej komisie", True),
        (73, 125, "P. č.", True),
        (105, 145, "Mgr. Eva Lipková", False),  # no mark at all
    ]
    for i, (name, x) in enumerate(marks.items(), start=1):
        y = 145 + 21 * i
        page += [(105, y, name, False), (358, y - 3, "X", False), (x, y - 3, "X", False)]
    page += [(105, 271, "Ing. Artúr Benes", False), (358, 268, "X", False)]
    (vote,), warnings = parse_mark_table_pdf(make_pdf(page), session_id="s", voting_pdf_url="u")
    assert vote.title == "k návrhu na zriadenie Mandátovej komisie"
    assert ballots(vote) == {
        "Mgr. Eva Lipková": "NEPRITOMNY",
        "Lukáš Anderko": "ZA",
        "Peter Šulík": "PROTI",
        "Rudolf Voit": "ZDRZAL_SA",
        "Zuzana Tkáčová": "NEHLASOVAL",
    }
    assert warnings == ["Vote presov-s-2: unclear ballot of Ing. Artúr Benes"]


def test_presov_scan_accepts_only_known_councilors() -> None:
    page = [(68, 56, "Číslo hlasovania: 1", True), (70, 113, "P n č.", True)]
    for y, name in ((149, "Mgr. Eva Lipkavá"), (170, "RudolfVoit"), (191, "Jozef Cudzí")):
        page += [(102, y, name, False), (356, y, "X", False), (391, y, "X", False)]
    doc = pymupdf.open(stream=make_pdf(page), filetype="pdf")
    pixmap = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 2, 2))
    doc[0].insert_image(pymupdf.Rect(0, 0, 5, 5), pixmap=pixmap)
    (vote,), warnings = parse_mark_table_pdf(
        doc.tobytes(),
        session_id="s",
        voting_pdf_url="u",
        known_names=["Mgr. Eva Lipková", "Rudolf Voit"],
    )
    assert ballots(vote) == {"Mgr. Eva Lipková": "ZA", "Rudolf Voit": "ZA"}
    assert warnings == ["Vote presov-s-1: unknown councilor Jozef Cudzí"]
