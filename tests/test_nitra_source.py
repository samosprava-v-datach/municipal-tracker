from __future__ import annotations

import json

import httpx
import pymupdf
import pytest

from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.nitra import (
    NITRA_OVERVIEW_PAGE,
    NitraScraper,
    find_excused,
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


def test_two_councilors_with_the_excused_surname_are_not_guessed() -> None:
    minutes = MINUTES_47.format(excused="p. Král")
    assert find_excused(minutes, "47", ["Erik Král", "Ján Král"]) == []


def session_file(root, name: str, day: str, councilors: list[str]) -> None:
    records = [{"councilor_name": c, "status": "ZA", "raw_status": "Za"} for c in councilors]
    payload = {"term_id": "2022-2026", "session_date": day, "votes": [{"records": records}]}
    path = root / "nitra" / "sessions" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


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
