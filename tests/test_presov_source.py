from __future__ import annotations

from pathlib import Path

import httpx
import pymupdf

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.presov import PresovScraper


def fetch(tmp_path: Path, responses: dict[str, object]):
    def handler(request: httpx.Request) -> httpx.Response:
        body = responses[request.url.path.removeprefix("/DmApi/")]
        if isinstance(body, bytes):
            return httpx.Response(200, content=body)
        return httpx.Response(200, json=body)

    scraper = PresovScraper(JURISDICTIONS["presov"], tmp_path)
    stub = SessionStub("s", "1. zasadnutie", "2018-09-25", "u")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return scraper.fetch_session(client, stub)


def agenda_item(name: str, *votes: tuple[str, str]) -> dict[str, object]:
    nodes = [{"name": n, "route": n, "note": note, "idBodProgramu": name} for n, note in votes]
    return {
        "name": name,
        "route": name,
        "children": [{"route": "hlasovania", "children": nodes}],
    }


def test_votes_keep_the_numbers_of_the_portal(tmp_path: Path) -> None:
    program = [
        agenda_item("A", ("1", "Uznesenie"), ("4", "Protinávrh")),
        agenda_item("B", ("2", "import z xml")),
        agenda_item("C", ("3", "Uznesenie")),
    ]
    flags = {"A/1": "za", "A/4": "proti", "B/2": "zdrzalSa", "C/3": "nehlasoval"}
    session = fetch(
        tmp_path,
        {
            "GetDZZaKoDet/s": {"children": [{"name": "Program", "children": program}]},
            **{
                f"GetDZHlas/{path}": {"children": [{"Name": "Voit Rudolf,", flag: True}]}
                for path, flag in flags.items()
            },
        },
    )
    assert [(v.vote_number, v.agenda_item, v.records[0].status) for v in session.votes] == [
        (1, "A", "ZA"),
        (2, "B", "ZDRZAL_SA"),
        (3, "C", "NEHLASOVAL"),
        (4, "A", "PROTI"),
    ]
    assert session.votes[1].title == "B"  # "import z xml" is a technical note, not a title
    assert len({v.vote_id for v in session.votes}) == 4


def test_inaugural_table_lists_every_councilor_who_had_taken_the_oath(tmp_path: Path) -> None:
    rows = {1: ["Rudolf Voit"], 2: ["Rudolf Voit", "Marta Kollárová"]}
    doc = pymupdf.open()
    font = pymupdf.Font("helv")
    for number, names in rows.items():
        page = doc.new_page()
        texts = [
            (71, 75, f"Číslo hlasovania: {number}"),
            (73, 125, "P. č."),
            (105, 145, "Eva Nová"),
        ]
        for i, name in enumerate(names):
            texts += [(105, 166 + 21 * i, name), (358, 163 + 21 * i, "X"), (394, 163 + 21 * i, "X")]
        for x, y, text in texts:
            writer = pymupdf.TextWriter(page.rect)
            writer.append((x, y), text, font=font, fontsize=10)
            writer.write_text(page)
    attachment = {"name": "hlasovania.pdf", "href": "/DmApi/pdf"}
    session = fetch(
        tmp_path,
        {
            "GetDZZaKoDet/s": {
                "children": [{"name": "Prílohy rokovania", "children": [attachment]}]
            },
            "pdf": doc.tobytes(),
        },
    )
    assert [{r.councilor_name: r.status for r in v.records} for v in session.votes] == [
        {"Eva Nová": "NEPRITOMNY", "Rudolf Voit": "ZA"},
        {"Eva Nová": "NEPRITOMNY", "Rudolf Voit": "ZA", "Marta Kollárová": "ZA"},
    ]
    assert not session.absences_inferred


def pdf(*lines: tuple[str, bool]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    for i, (text, bold) in enumerate(lines):
        writer = pymupdf.TextWriter(page.rect)
        font = pymupdf.Font("hebo" if bold else "helv")
        writer.append((70, 60 + 14 * i), text, font=font, fontsize=10)
        writer.write_text(page)
    return doc.tobytes()


def test_councilors_marked_absent_in_every_attendance_list_get_a_record(tmp_path: Path) -> None:
    votes = pdf(
        ("Číslo hlasovania: 1", True),
        ("Číslo bodu: 1", True),
        ("Návrh na predaj", True),
        ("Poslanci mestského zastupiteľstva hlasovali nasledovne:", False),
        ("Za: 1", False),
        ("Prítomní: 1", False),
        ("Za:", False),
        ("Rudolf Voit", False),
    )
    first_day = ["31. zasadnutia, dňa 23. 9. 2026", "1. Rudolf Voit", "––", "2. Mgr. Eva Lipková"]
    first_day += ["OP", "3. Peter Šulík", "––", "4. PhDr. Ing. Jana Nová, MBA __"]
    second_day = ["dňa 24. 9. 2026", "1. Rudolf Voit", "X", "2. Mgr. Eva Lipková", "––"]
    second_day += ["3. Peter Šulík", " X", "4. PhDr. Ing. Jana Nová, MBA", "―"]
    legend = ["Legenda: X - prítomný", "–– - neprítomný", "V Prešove 25. 9. 2026"]
    attachments = [
        {"name": name, "href": f"/DmApi/{path}"}
        for name, path in (
            ("vysledky_hlasovani.pdf", "votes"),
            ("Účasť poslancov MsZ_23.9.2026.pdf", "first"),
            ("Účasť poslancov MsZ_24.9.2026.pdf", "second"),
        )
    ]
    session = fetch(
        tmp_path,
        {
            "GetDZZaKoDet/s": {
                "children": [{"name": "Prílohy rokovania", "children": attachments}]
            },
            "votes": votes,
            "first": pdf(*((text, False) for text in first_day + legend)),
            "second": pdf(*((text, False) for text in second_day + legend)),
        },
    )
    (vote,) = session.votes
    assert {r.councilor_name: r.status for r in vote.records} == {
        "Rudolf Voit": "ZA",
        "Mgr. Eva Lipková": "NEPRITOMNY",
        "PhDr. Ing. Jana Nová, MBA": "NEPRITOMNY",
    }
