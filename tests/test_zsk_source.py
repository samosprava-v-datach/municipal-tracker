from __future__ import annotations

import json
from pathlib import Path

import httpx
import pymupdf

from municipal_tracker.registry import JURISDICTIONS
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.zsk import ZskScraper, parse_zsk_vote_xml

BASE = "https://www.zilinskazupa.sk/files/20-zasadnutie/"
VOTE_XML = """<?xml version="1.0" encoding="utf-8"?>
<VotingResult number="1" time="24.03.2025 10:20:00">
  <Topic number="1.">Otvorenie.</Topic>
  <Deputy first_name="Magdaléna" name="Zmarzláková" party="." vote="AYE" />
  <Deputy first_name="Martin" name="Baran" party="Spravodlivý kraj" vote="MISSING" />
</VotingResult>
"""


def fetch(tmp_path: Path, pages: dict[str, bytes], session_date: str):
    def respond(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=pages[name])

    scraper = ZskScraper(JURISDICTIONS["zsk"], tmp_path)
    stub = SessionStub("2022-2026-20", "Zasadnutie č. 20", session_date, BASE + "fullindex.html")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        return scraper.fetch_session(client, stub)


def test_session_date_comes_from_the_voting_system_not_from_the_link_title(tmp_path: Path) -> None:
    index = '<td>Konaného dňa  24.03.2025</td><a href="001.xml">Otvorenie.</a>'
    session = fetch(
        tmp_path,
        {"fullindex.html": index.encode(), "001.xml": VOTE_XML.encode()},
        "2025-03-25",
    )
    assert session.session_date == "2025-03-24"
    assert len(session.votes[0].records) == 2


def test_dot_instead_of_a_club_is_not_a_club() -> None:
    _, clubs, _ = parse_zsk_vote_xml(VOTE_XML, vote_id="v", vote_number=1, source_url="u")
    assert clubs == {"Martin Baran": "Spravodlivý kraj"}


def test_videoconference_pdf_lists_everybody_once(tmp_path: Path) -> None:
    pitak = [(40, "Ing."), (123, "Július"), (175, "Piták"), (303, "Apr 17; 2023 10:33:20")]
    cervenova = [
        (40, "MUDr. Mgr."),
        (123, "Tatiana"),
        (175, "Červeňová"),
        (244, "MPH, MHA Apr 17; 2023 10:33:24"),  # the degree and the time share one line
    ]
    doc = pymupdf.open()
    page = doc.new_page()
    font = pymupdf.Font("helv")
    for i, row in enumerate([cervenova, pitak, pitak]):
        for x, text in [*row, (430, "Hlasovanie č. 6"), (520, "ZA")]:
            writer = pymupdf.TextWriter(page.rect)
            writer.append((x, 100 + 14 * i), text, font=font, fontsize=7)
            writer.write_text(page)
    index = '<a href="http://www.zask.sk/files/5-zasadnutie/5-zz-hlasovanie-6.pdf">Kontrola</a>'
    session = fetch(
        tmp_path,
        {"fullindex.html": index.encode(), "5-zz-hlasovanie-6.pdf": doc.tobytes()},
        "2023-04-17",
    )
    assert session.session_date == "2023-04-17"
    names = [r.councilor_name for r in session.votes[0].records]
    assert names == ["MUDr. Mgr. Tatiana Červeňová MPH, MHA", "Ing. Július Piták"]


def test_club_is_the_latest_one_in_the_term(tmp_path: Path) -> None:
    clubs_by_session = {
        "2": ("", ""),  # exported without any clubs
        "3": ("HLAS-SD", "Za náš kraj"),
        "4": ("", "KDH"),
        "5": ("", ""),
    }
    links = "".join(
        f'<a href="/{n}/fullindex.html">zasadnutie č. {n} – 1. {n}. 2023</a>'
        for n in clubs_by_session
    )

    def respond(request: httpx.Request) -> httpx.Response:
        *_, session, name = request.url.path.split("/")
        if "6-volebne-obdobie" in request.url.path:
            return httpx.Response(200, text=links)
        if name == "fullindex.html":
            return httpx.Response(200, text='<a href="001.xml">Otvorenie.</a>')
        if name != "001.xml":
            return httpx.Response(404)
        slota, durmis = clubs_by_session[session]
        return httpx.Response(
            200,
            text=f"""<VotingResult number="1"><Topic number="1.">Otvorenie.</Topic>
              <Deputy first_name="Pavol" name="Slota" party="{slota}" vote="AYE" />
              <Deputy first_name="Peter" name="Durmis" party="{durmis}" vote="AYE" />
            </VotingResult>""",
        )

    scraper = ZskScraper(JURISDICTIONS["zsk"], tmp_path)
    scraper._build_client = lambda: httpx.Client(transport=httpx.MockTransport(respond))
    scraper.collect()

    saved = json.loads((tmp_path / "zsk" / "councilors.json").read_text(encoding="utf-8"))
    groups = {c["full_name"]: c["group"] for c in saved["councilors"]}
    assert groups == {"Pavol Slota": None, "Peter Durmis": "KDH"}
