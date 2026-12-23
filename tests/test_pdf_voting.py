from __future__ import annotations

import pymupdf

from municipal_tracker.scrapers.bbsk import parse_bbsk_vote_pdf
from municipal_tracker.scrapers.nitra import parse_printed_dates
from municipal_tracker.scrapers.pdf_voting import parse_slovak_voting_pdf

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
    assert [n.replace(" PhD.", "PhD.") for n in ballots(votes[0])] == [
        "MUDr. Zuzana Baková,PhD.",
        "PhDr. Rudolfa Novotná",
        "Ing. Milan Panáček",
        "Michal Bartek",
    ]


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
