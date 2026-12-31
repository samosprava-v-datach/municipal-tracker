from __future__ import annotations

import httpx
import pymupdf
import pytest

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.ksk import KskScraper, parse_ksk_vote_pdf

FONT = pymupdf.Font("cjk")  # built in, covers Slovak diacritics


def parse(header: list[tuple[float, float, str]], rows: list[tuple[str, str]]):
    """Parse a voting PDF with the given header lines and (name, vote) rows."""
    doc = pymupdf.open()
    page = doc.new_page()
    writer = pymupdf.TextWriter(page.rect)
    runs = [
        *header,
        *((53, 189, "Riadok"), (102, 189, "Karta"), (149, 189, "Titul Meno Priezvisko")),
        *((401, 189, "Strana"), (478, 189, "Hlasoval(a)")),
    ]
    for i, (name, vote) in enumerate(rows, start=1):
        y = 192 + 12 * i
        runs += [(78, y, str(i)), (120, y, str(i)), (149, y, name), (478, y, vote)]
    for x, y, text in runs:
        writer.append((x, y), text, font=FONT, fontsize=8)
    writer.write_text(page)
    return parse_ksk_vote_pdf(doc.tobytes(), vote_id="v", vote_number=1, source_url="u")


def header(title: str, *note: str) -> list[tuple[float, float, str]]:
    return [
        (59, 54, title),
        *((59, 85 + 10 * i, line) for i, line in enumerate(note)),
        # The date stands slightly higher than the session on the same line
        (456, 135, "Dňa: 28.10.2024 11:24"),
        (57, 137, "Zasadnutie č. 202407 - 16. zasadnutie zastupiteľstva"),
    ]


def test_excused_councilor_is_absent() -> None:
    vote, warnings = parse(
        header("Výsledok hlasovania č. 1 - bod č. 1. - Otvorenie"),
        [("Adnan Akram", "Za"), ("Ing. Dušan Tomaško", "Ospravedlnený")],
    )
    assert vote is not None
    assert [(r.councilor_name, r.status) for r in vote.records] == [
        ("Adnan Akram", "ZA"),
        ("Ing. Dušan Tomaško", "NEPRITOMNY"),
    ]
    assert warnings == []


def test_councilor_with_unknown_vote_is_reported() -> None:
    vote, warnings = parse(
        header("Výsledok hlasovania č. 1 - bod č. 1. - Otvorenie"),
        [("Adnan Akram", "Za"), ("Ing. Dušan Tomaško", "Neznámy")],
    )
    assert vote is not None
    assert len(vote.records) == 1
    assert len(warnings) == 1
    assert "Ing. Dušan Tomaško" in warnings[0] and "Neznámy" in warnings[0]


def test_title_keeps_words_that_contain_a_column_name() -> None:
    vote, _ = parse(
        header("VÝSLEDOK HLASOVANIA č. 22 - BOD č. 6 - Poriadok odmeňovania zamestnancov"),
        [("Adnan Akram", "ZA")],
    )
    assert vote is not None
    assert (vote.vote_number, vote.agenda_item) == (22, "Bod 6")
    assert vote.title == "Poriadok odmeňovania zamestnancov"


def test_title_keeps_a_date() -> None:
    vote, _ = parse(
        header("VÝSLEDOK HLASOVANIA č. 16 - BOD č. 4 - Zmena uznesenia zo dňa 22.08.2022 o nájme"),
        [("Adnan Akram", "ZA")],
    )
    assert vote is not None
    assert vote.title == "Zmena uznesenia zo dňa 22.08.2022 o nájme"


def test_title_includes_the_note_that_tells_votes_on_one_item_apart() -> None:
    vote, _ = parse(
        header(
            "VÝSLEDOK HLASOVANIA č. 9 - BOD č. 2 - Určenie volebných obvodov",
            "(Poznámka: Zmätočné hlasovanie (návrh na uznesenie) -",
            "p. Petrik)",
        ),
        [("Adnan Akram", "ZA")],
    )
    assert vote is not None
    assert vote.title == (
        "Určenie volebných obvodov — Zmätočné hlasovanie (návrh na uznesenie) - p. Petrik"
    )


@pytest.mark.parametrize(
    ("minutes", "published"),
    [
        ("Zápisnica zo 4. zasadnutia Zastupiteľstva konaného dňa 21. apríla 2023 s pokr", True),
        ("Zápisnica z 3. zasadnutia Zastupiteľstva konaného dňa 27. februára 2023", False),
        ("Ľutujeme, dokument nie je možné zobraziť.", False),
    ],
)
def test_continued_session_has_its_first_day_and_its_own_minutes(
    tmp_path, minutes: str, published: bool
) -> None:
    link = '<td><a href="/Home/ZasadnutiaDetail?id_session=169">{}</a></td>'
    listing = "".join(link.format(text) for text in ("4-2023", "21. 4. 2023", "24. 4. 2023"))
    doc = pymupdf.open()
    page = doc.new_page()
    writer = pymupdf.TextWriter(page.rect)
    writer.append((50, 50), minutes, font=FONT, fontsize=8)
    writer.write_text(page)
    pages = {
        "/Home/ZasadnutiaRok": f"<table><tr>{listing}</tr></table>".encode(),
        "/downloadZapisnica.ashx": doc.tobytes(),
    }

    def portal(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=pages.get(request.url.path, b""))

    scraper = KskScraper(JURISDICTIONS["ksk"], tmp_path)
    with httpx.Client(transport=httpx.MockTransport(portal)) as client:
        session = scraper.fetch_session(client, scraper.discover_sessions(client)[0])

    assert (session.session_date, session.term_id) == ("2023-04-21", "2022-2026")
    url = "https://dz2fe.vucke.sk/downloadZapisnica.ashx?ID=169"
    assert session.minutes_url == (url if published else None)
