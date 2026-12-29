from __future__ import annotations

from pathlib import Path

import httpx
import pymupdf

from municipal_tracker.models import RawSession
from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.ttsk import (
    TtskScraper,
    parse_attendance_list,
    parse_councilors_payload,
    restore_drawn_text,
)

FLAGS = {"ZA": "za", "PROTI": "proti", "NEHLASOVAL": "nehlasoval", "NEPRITOMNY": "nepritomny"}


def vote_node(item: str, name: str, *, za: int, absent: int = 0, note: str = "Uznesenie") -> dict:
    return {
        "idBodProgramu": item,
        "name": name,
        "note": note,
        "votedFor": za,
        "votedAgainst": 0,
        "abstain": 0,
        "absentMembers": absent,
    }


def ballots(**statuses: str) -> dict:
    return {
        "children": [
            {"Name": f"{surname} Ján, Ing.", FLAGS[status]: True}
            for surname, status in statuses.items()
        ]
    }


def session(
    items: list[tuple[str, list[dict]]],
    responses: dict[str, dict],
    files: dict[str, bytes] | None = None,
    title: str = "2. riadne zasadnutie",
) -> RawSession:
    """Fetch a session from a portal that holds the given agenda, ballots and attachments."""
    files = files or {}
    detail = {
        "children": [
            {
                "name": "Program",
                "children": [
                    {"name": name, "children": [{"route": "hlasovania", "children": votes}]}
                    for name, votes in items
                ],
            },
            {
                "name": "Prílohy rokovania",
                "children": [{"name": n, "href": f"/file/{i}"} for i, n in enumerate(files)],
            },
        ]
    }

    def handle(request: httpx.Request) -> httpx.Response:
        kind, *rest = request.url.path.strip("/").removeprefix("OSamApi/").split("/")
        if kind == "file":
            return httpx.Response(200, content=list(files.values())[int(rest[0])])
        return httpx.Response(
            200, json=detail if kind == "GetDZZaKoDet" else responses["/".join(rest)]
        )

    scraper = TtskScraper(get_jurisdiction("ttsk"), Path("unused"))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        return scraper.fetch_session(client, SessionStub("s", title, "2015-11-25", "u"))


def report(votes: list[tuple[int, list[tuple[str, str]]]], *, drawn: bool = False) -> bytes:
    """Make a voting report where everyone listed voted for."""
    regular, bold = pymupdf.Font("helv"), pymupdf.Font("hebo")
    doc = pymupdf.open()
    for number, names in votes:
        page = doc.new_page()
        writer = pymupdf.TextWriter(page.rect)
        writer.append((40, 60), f"Číslo hlasovania: {number}", font=bold, fontsize=12)
        writer.append((40, 74), "Číslo bodu: 1", font=bold, fontsize=12)
        writer.append((40, 88), "Voľba členov", font=bold, fontsize=12)
        intro = "Poslanci samosprávneho kraja hlasovali nasledovne:"
        writer.append((40, 102), intro, font=regular, fontsize=12)
        writer.append((40, 116), f"Za: {len(names)}", font=regular, fontsize=12)
        writer.append((40, 130), "Proti: 0", font=regular, fontsize=12)
        writer.append((48, 158), "Za:", font=bold, fontsize=12)
        for i, (first, surname) in enumerate(names):
            at = (42 + 170 * (i % 3), 178 + 18 * (i // 3))
            _, end = writer.append(at, f"{first} ", font=regular, fontsize=12)
            writer.append(end, surname, font=bold, fontsize=12)
        writer.write_text(page)
    if not drawn:
        return doc.tobytes()
    out = pymupdf.open()
    for page in doc:
        svg = page.get_svg_image(text_as_path=True).encode()
        with pymupdf.open(stream=svg, filetype="svg") as image:
            out.insert_pdf(pymupdf.open("pdf", image.convert_to_pdf()))
    return out.tobytes()


def attendance(*lines: str) -> bytes:
    page = (doc := pymupdf.open()).new_page()
    writer = pymupdf.TextWriter(page.rect)
    for i, line in enumerate(lines):
        writer.append((40, 60 + 16 * i), line, font=pymupdf.Font("helv"))
    writer.write_text(page)
    return doc.tobytes()


def statuses(result: RawSession) -> dict[int, dict[str, str]]:
    return {v.vote_number: {r.councilor_name: r.status for r in v.records} for v in result.votes}


def test_votes_keep_their_official_numbers() -> None:
    result = session(
        [
            ("1. Program", [vote_node("a", "2", za=1)]),
            ("2. Predaj", [vote_node("b", "4", za=1)]),
            ("3. Nájom", [vote_node("c", "3", za=1)]),
        ],
        {"a/2": ballots(Kováč="ZA"), "b/4": ballots(Novák="ZA"), "c/3": ballots(Hrubý="ZA")},
    )
    assert statuses(result) == {
        2: {"Kováč Ján, Ing.": "ZA"},
        3: {"Hrubý Ján, Ing.": "ZA"},
        4: {"Novák Ján, Ing.": "ZA"},
    }


def test_votes_numbered_within_agenda_items_are_told_apart_by_the_item() -> None:
    result = session(
        [
            ("1. Program", [vote_node("a", "1", za=1, note=" ")]),
            ("2. Predaj", [vote_node("b", "1", za=1, note=" ")]),
        ],
        {"a/1": ballots(Kováč="ZA"), "b/1": ballots(Kováč="ZA")},
    )
    assert [(v.vote_number, v.title) for v in result.votes] == [(1, "1. Program"), (2, "2. Predaj")]


def test_ballots_of_one_vote_are_not_published_as_another() -> None:
    present = ballots(Kováč="ZA", Novák="NEPRITOMNY")
    result = session(
        [
            (
                "1. Program",
                [vote_node("a", "1", za=1, absent=1), vote_node("a", "1", za=1, absent=0)],
            ),
            ("2. Predaj", [vote_node("b", "1", za=1, absent=1)]),
        ],
        {"a/1": present, "b/1": present},
    )
    assert [v.vote_number for v in result.votes] == [1, 3]
    assert len(result.warnings) == 1


def test_vote_listed_under_two_items_is_published_once() -> None:
    result = session(
        [
            ("1. Program", [vote_node("a", "1", za=2)]),
            ("2. Spolupráca", [vote_node("b", "2", za=2)]),
            ("3. Predaj", [vote_node("c", "2", za=2)]),
        ],
        {
            "a/1": ballots(Kováč="ZA", Novák="ZA"),
            "b/2": ballots(Kováč="ZA"),
            "c/2": ballots(Kováč="ZA", Novák="ZA"),
        },
    )
    assert [(v.vote_number, v.agenda_item) for v in result.votes] == [
        (1, "1. Program"),
        (2, "3. Predaj"),
    ]


def test_votes_missing_on_the_portal_are_read_from_the_attached_report() -> None:
    result = session(
        [("1. Kontrola", [vote_node("a", "2", za=1, absent=1)])],
        {"a/2": ballots(Kováč="ZA", Novák="NEPRITOMNY")},
        {
            "Hlasovania.pdf": report(
                [(n, [("Ing. Ján", "Kováč")]) for n in (1, 2, 3)],
            )
        },
    )
    assert [v.vote_number for v in result.votes] == [1, 2, 3]
    assert statuses(result)[3] == {"Ing. Ján Kováč": "ZA", "Novák Ján, Ing.": "NEPRITOMNY"}
    assert not result.absences_inferred


def test_report_with_drawn_letters_is_read() -> None:
    names = [
        ("Ing. Iveta", "Babičová"),
        ("PhDr. Zdenko", "Čambal"),
        ("MUDr. Štefan", "Krištofík"),
        ("Mgr. Oľga", "Luptáková"),
        ("PaedDr. József", "Menyhárt"),
        ("Krisztián", "Forró"),
        ("Mgr. Veronika", "Buc"),
    ]
    content = report([(1, names), (2, names[1:])], drawn=True)
    with pymupdf.open(stream=content) as doc:
        assert not doc[0].get_text().strip()
    result = session([], {}, {"Zoznam hlasovaní.pdf": content})
    assert result.warnings == []
    assert [(v.vote_number, v.title) for v in result.votes] == [
        (1, "Voľba členov"),
        (2, "Voľba členov"),
    ]
    assert statuses(result)[1] == {f"{first} {last}": "ZA" for first, last in names}
    assert statuses(result)[2]["Ing. Iveta Babičová"] == "NEPRITOMNY"


def test_drawn_page_without_letters_stays_as_it_is() -> None:
    doc = pymupdf.open()
    doc.new_page()
    content = doc.tobytes()
    assert restore_drawn_text(content) == content


def test_attendance_list_completes_a_report_that_names_only_those_present() -> None:
    files = {
        "Hlasovania.pdf": report([(1, [("Ing. Ján", "Kováč"), ("Ing. Emil", "Bývalý")])]),
        "prezenčná listina.pdf": attendance(
            "Dunajská Streda",
            "Ing. Ján Kováč",
            "prítomný",
            "prof. RNDr. Peter Malý, DrSc.",
            "ospravedlnený",
            "Eva Nová",
            "prítomná",
        ),
    }
    result = session([], {}, files)
    assert statuses(result) == {1: {"Ing. Ján Kováč": "ZA", "prof. RNDr. Peter Malý": "NEPRITOMNY"}}
    assert len(result.warnings) == 2  # a ballot of a former councilor, none of a present one
    assert not result.absences_inferred

    # People elected but not sworn in yet cannot miss the votes of the constituent session.
    constituent = session([], {}, files, title="1. ustanovujúce zasadnutie")
    assert "prof. RNDr. Peter Malý" not in statuses(constituent)[1]


def test_attendance_list_marks() -> None:
    text = "Trnava\nEva Nová \n \nprítomná\nJán Malý  ospravedlnený mailom\nPeter Veľký\nneprítomný"
    assert list(parse_attendance_list(text).values()) == [
        ("Eva Nová", True),
        ("Ján Malý", False),
        ("Peter Veľký", False),
    ]


def test_mandate_dates_are_not_part_of_the_name() -> None:
    rows = [
        {"meno": "Arpád", "priezvisko": "Érsek - do 30.09.2016"},
        {"meno": "Ján", "priezvisko": "Nagy - Kováč"},
    ]
    councilors = parse_councilors_payload({"Data": rows}, term_name="2013-2017")
    assert [c.full_name for c in councilors] == ["Arpád Érsek", "Ján Nagy - Kováč"]
