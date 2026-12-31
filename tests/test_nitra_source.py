from __future__ import annotations

import json

import httpx
import pymupdf
import pytest

from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.nitra import (
    NITRA_OVERVIEW_PAGE,
    NitraScraper,
    find_absent,
    find_excused,
    parse_attendance,
    parse_nitra_session_links,
    parse_nitra_term_page,
)

SESSION_31 = "/31-zasadnutie-mestskeho-zastupitelstva-v-nitre-zvolane-na-29-5-2025-a-10-06-2025/"


def text_pdf(lines: list[str]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    writer = pymupdf.TextWriter(page.rect)
    for i, line in enumerate(lines):
        writer.append((50, 50 + 20 * i), line, font=pymupdf.Font("helv"), fontsize=10)
    writer.write_text(page)
    return doc.tobytes()


def voting_pdf(day: str) -> bytes:
    return text_pdf(
        [
            f"Zasadnutie konané dňa {day}",
            "Číslo hlasovania: 1",
            "o programe",
            "Poslanci mestského zastupiteľstva hlasovali nasledovne:",
            "Za: 1",
            "Za:",
            "Peter Mezei",
        ]
    )


def test_session_date_with_single_digit_month_is_the_first_day() -> None:
    [stub] = parse_nitra_term_page(f'<a href="{SESSION_31}">31. riadne zasadnutie</a>')
    assert stub.session_date == "2025-05-29"


@pytest.mark.parametrize(
    ("path", "printed", "expected"),
    [
        # The page of session 31 links the continuation before the first day.
        (SESSION_31, ["10.06.2025", "29.05.2025"], "2025-05-29"),
        # The city mistyped the year in the page title.
        ("/zasadnutie-mestskeho-zastupitelstva-19-11-2022/", ["19.11.2026"], "2026-11-19"),
    ],
)
def test_page_date_is_checked_against_every_voting_pdf(
    tmp_path, path: str, printed: list[str], expected: str
) -> None:
    pdfs = {f"/Hlasovania-{i}.pdf": voting_pdf(day) for i, day in enumerate(printed)}
    links = "".join(f'<a href="{url}">Hlasovania</a>' for url in pdfs)

    def respond(request: httpx.Request) -> httpx.Response:
        if content := pdfs.get(request.url.path):
            return httpx.Response(200, content=content)
        return httpx.Response(200, text=f"<main>{links}</main>")

    [stub] = parse_nitra_term_page(f'<a href="{path}">zasadnutie</a>')
    scraper = NitraScraper(get_jurisdiction("nitra"), tmp_path)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        session = scraper.fetch_session(client, stub)
    assert session.session_date == expected


def discover(root, pages: dict[str, str]) -> list[tuple[str, str | None, str]]:
    def respond(request: httpx.Request) -> httpx.Response:
        links = pages.get(str(request.url))
        return httpx.Response(404) if links is None else httpx.Response(200, text=links)

    scraper = NitraScraper(get_jurisdiction("nitra"), root)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        stubs = scraper.discover_sessions(client)
    return [(s.session_id, s.session_date, s.source_url) for s in stubs]


def test_sessions_missing_on_the_term_page_are_found_once_in_the_overview(tmp_path) -> None:
    # December 2026: the page of the term lacked session 2 and had the old address of session 1.
    slug = "zasadnutie-mestskeho-zastupitelstva-v-nitre-zvolane-na"
    first = f"https://nitra.sk/ustanovujuce-riadne-{slug}-19-11"
    second = f"https://nitra.sk/2-riadne-{slug}-10-12-2026"
    pages = {
        NITRA_OVERVIEW_PAGE: f'<a href="{first}-2026/">1</a><a href="{second}/">2</a>',
        "https://nitra.sk/mestske-zastupitelstvo-2026-2030/": f'<a href="{first}-2022/">1</a>',
    }
    assert discover(tmp_path, pages) == [
        (f"ustanovujuce-riadne-{slug}-19-11-2022", "2026-11-19", f"{first}-2026/"),
        (f"2-riadne-{slug}-10-12-2026", "2026-12-10", f"{second}/"),
    ]


def test_missing_overview_is_an_error(tmp_path) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        discover(tmp_path, {"https://nitra.sk/mestske-zastupitelstvo-2026-2030/": ""})


def excused(minutes: str) -> set[str]:
    members = ["Erik Král", "Jarmila Králová", "Regina Víteková", "Peter Košťál", "Ján Vančo"]
    return set(find_excused(minutes, "47", members) or [])


MINUTES_47 = """Z á p i s n i c a
zo 47. zasadnutia (riadneho) Mestského zastupiteľstva v Nitre
Prítomní:
podľa prezenčnej listiny
Ospravedlnení:
{excused}
Neskorší príchod:
p. Vančo
P R O G R A M:
"""


def test_excused_councilors_are_matched_by_whole_surname() -> None:
    # The minutes write "Viteková", omit "p." and never state the first name.
    minutes = MINUTES_47.format(excused="p. Král, p. Viteková,\nKošťál, p. Moravčík")
    assert excused(minutes) == {"Erik Král", "Regina Víteková", "Peter Košťál"}
    assert excused(MINUTES_47.format(excused="")) == set()


def test_minutes_of_another_session_are_rejected() -> None:
    # The page of session 5 links the minutes of session 8.
    minutes = MINUTES_47.format(excused="p. Král").replace("zo 47.", "z 8 .")
    assert find_excused(minutes, "47", ["Erik Král"]) is None


def test_minutes_of_a_public_hearing_are_not_those_of_the_session() -> None:
    # The page of session 25 links the hearing of candidates first, also as "Zápisnica".
    uploads = "https://nitra.sk/wp-content/uploads/2025/08"
    names = ["Zapisnica-Verejne-vypocutie", "Hlasovania", "Zapisnica"]
    links = "".join(f'<a href="{uploads}/{name}.pdf">Zápisnica</a>' for name in names)
    assert parse_nitra_session_links(f"<main>{links}</main>") == (
        [f"{uploads}/Hlasovania.pdf"],
        f"{uploads}/Zapisnica.pdf",
        None,
    )


def attendance_pdf(heads: list[str], rows: list[tuple[str, str]]) -> bytes:
    """Draw an attendance list: a merged heading and two columns for each day of a session."""
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=595)
    edges = [20, 40, 240, *(240 + 30 * (i + 1) for i in range(2 * len(heads)))]
    bottom = 50 + 15 * (len(rows) + 1)
    for i, x in enumerate(edges):
        inside_heading = i > 2 and i % 2 == 1
        page.draw_line((x, 65 if inside_heading else 50), (x, bottom))
    for y in range(50, bottom + 1, 15):
        page.draw_line((edges[0], y), (edges[-1], y))
    writer = pymupdf.TextWriter(page.rect)
    cells = [(edges[2 + 2 * i] + 12, 61, head) for i, head in enumerate(heads)]
    for n, (name, marks) in enumerate(rows, start=1):
        y = 61 + 15 * n
        cells += [(24, y, str(n)), (44, y, name)]
        cells += [(edges[2 + i] + 10, y, m) for i, m in enumerate(marks) if m != " "]
    for x, y, text in cells:
        writer.append((x, y), text, font=pymupdf.Font("helv"), fontsize=8)
    writer.write_text(page)
    return doc.tobytes()


ATTENDANCE = attendance_pdf(
    ["46.MMZ", "47.MZ", "47.MZ"],
    [
        ("Ing. Erik Král, PhD.", " POOOO"),
        ("Ing. Peter Mezei", " OPP P"),
        ("PhDr. Anna Laurine Víteková, LLM.", " PNN N"),
        ("Ján Vančo", " POO P"),
        ("Pavol Nový", " OOO O"),
    ],
)


def test_attendance_is_read_from_the_columns_of_the_session() -> None:
    members = ["Erik Král", "Peter Mezei", "Anna Laurinec Víteková", "Ján Vančo"]
    absent = find_absent(parse_attendance(ATTENDANCE, "47"), members)
    # Vančo came on the second day, Mezei missed only session 46, Nový is not a member yet.
    assert [(r.councilor_name, r.raw_status) for r in absent] == [
        ("Erik Král", "Ospravedlnený"),
        ("Anna Laurinec Víteková", "Neospravedlnený"),
    ]
    assert parse_attendance(ATTENDANCE, "4") == []


def test_two_councilors_with_the_excused_surname_are_not_guessed() -> None:
    minutes = MINUTES_47.format(excused="p. Král")
    assert find_excused(minutes, "47", ["Erik Král", "Ján Král"]) == []


def session_file(root, name: str, day: str, councilors: list[str]) -> None:
    records = [{"councilor_name": c, "status": "ZA", "raw_status": "Za"} for c in councilors]
    payload = {"term_id": "2022-2026", "session_date": day, "votes": [{"records": records}]}
    path = root / "nitra" / "sessions" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("other_files", "statuses", "warnings"),
    [
        # December 2026: the votes and the attendance list came weeks before the minutes.
        (
            {"/Dochadzka.pdf": ATTENDANCE},
            {"Peter Mezei": "ZA", "Erik Král": "NEPRITOMNY"},
            [],
        ),
        # The page links the minutes of another session.
        (
            {
                "/Dochadzka.pdf": ATTENDANCE,
                "/Zapisnica.pdf": text_pdf(MINUTES_47.replace("47", "8").splitlines()),
            },
            {"Peter Mezei": "ZA", "Erik Král": "NEPRITOMNY"},
            ["https://nitra.sk/Zapisnica.pdf are not minutes of session 47"],
        ),
        ({}, {"Peter Mezei": "ZA"}, ["No readable attendance of session 47"]),
        (
            {"/Dochadzka.pdf": text_pdf(["scan"])},
            {"Peter Mezei": "ZA"},
            ["No readable attendance of session 47"],
        ),
    ],
)
def test_absences_come_from_the_attendance_list_when_minutes_are_missing(
    tmp_path, other_files: dict[str, bytes], statuses: dict[str, str], warnings: list[str]
) -> None:
    session_file(tmp_path, "46", "2026-08-10", ["Erik Král", "Peter Mezei"])
    files = {"/Hlasovania.pdf": voting_pdf("22.09.2026"), **other_files}

    def respond(request: httpx.Request) -> httpx.Response:
        if content := files.get(request.url.path):
            return httpx.Response(200, content=content)
        links = "".join(f'<a href="{url}">x</a>' for url in files)
        return httpx.Response(200, text=f"<main>{links}</main>")

    path = "/47-riadne-zasadnutie-mestskeho-zastupitelstva-22-09-2026/"
    [stub] = parse_nitra_term_page(f'<a href="{path}">47. riadne zasadnutie</a>')
    scraper = NitraScraper(get_jurisdiction("nitra"), tmp_path)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        session = scraper.fetch_session(client, stub)
    assert {r.councilor_name: r.status for r in session.votes[0].records} == statuses
    assert session.warnings == warnings
    assert session.minutes_url is None  # the minutes of session 8 are not linked either


def test_excused_councilor_is_absent_only_after_taking_the_seat(tmp_path) -> None:
    session_file(tmp_path, "46", "2026-08-10", ["Erik Král", "Peter Mezei"])
    session_file(tmp_path, "48", "2026-10-10", ["Regina Víteková"])
    minutes = text_pdf(MINUTES_47.format(excused="p. Král, p. Viteková, p. Mezei").splitlines())
    files = {"/Hlasovania.pdf": voting_pdf("22.09.2026"), "/Zapisnica.pdf": minutes}

    def respond(request: httpx.Request) -> httpx.Response:
        if content := files.get(request.url.path):
            return httpx.Response(200, content=content)
        links = "".join(f'<a href="{url}">x</a>' for url in files)
        return httpx.Response(200, text=f"<main>{links}</main>")

    path = "/47-riadne-zasadnutie-mestskeho-zastupitelstva-22-09-2026/"
    [stub] = parse_nitra_term_page(f'<a href="{path}">47. riadne zasadnutie</a>')
    scraper = NitraScraper(get_jurisdiction("nitra"), tmp_path)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        session = scraper.fetch_session(client, stub)
    # Mezei voted, so he came after all; Víteková is not known to hold a seat yet.
    assert {r.councilor_name: r.status for r in session.votes[0].records} == {
        "Peter Mezei": "ZA",
        "Erik Král": "NEPRITOMNY",
    }
