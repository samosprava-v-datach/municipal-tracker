from __future__ import annotations

import httpx
import pytest

from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.bratislava import (
    BratislavaScraper,
    parse_ba_date,
    parse_councilor_profile,
    parse_listing_page,
    parse_session_overview,
    parse_votes_page,
)


def test_parse_ba_date() -> None:
    assert parse_ba_date("10.12.2026") == "2026-12-10"
    assert parse_ba_date("", "/zasadnutie-23112026/") == "2026-11-23"
    assert parse_ba_date("invalid") is None


def test_parse_listing_and_overview() -> None:
    listing_html = """
    <table>
      <tr>
        <td>
          <a href="/msz-zasadnutie-10122026/">10.12.2026</a>
        </td>
        <td>Mestské zastupiteľstvo</td>
        <td>2</td>
      </tr>
    </table>
    """
    stubs = parse_listing_page(listing_html)
    assert len(stubs) == 1
    stub, snum = stubs[0]
    assert stub.session_date == "2026-12-10"
    assert snum == "2"

    overview_html = """
    <a href="/msz-zasadnutie-10122026/?rokovanie_tab_359212=2">Hlasovania</a>
    <a href="/data/att/cdb/170695.bb15f3.pdf">Zápisnica 10.12. 2026</a>
    <ol class="program-list">
      <li>
        <h3><span class="item-point">1.</span>
          <a class="item-title" href="/msz-zasadnutie-10122026/bod-1/">Zloženie sľubu poslanca</a>
        </h3>
        <div class="item-box"><span class="item-grp-title">Materiály</span>
          <ul><li class="att"><a href="/data/att/801/168751.aa.pdf">Výpis z komisie</a></li>
          <li class="att"><a href="/data/att/50334.pdf">Uzn-msr_2020_12_09_c-156</a></li>
          <li class="att"><a href="/data/att/801/168752.e37d63.pdf">MsZ_Zloženie sľubu</a></li>
          <li class="att"><a href="/data/att/801/168753.bb.pdf">Upravený návrh</a></li></ul>
        </div>
      </li>
      <li>
        <h3><span class="item-point">2.</span>
          <a class="item-title" href="/msz-zasadnutie-10122026/bod-2/">Rôzne</a></h3>
        <div class="item-box"><span class="item-grp-title">Prílohy</span>
          <ul><li class="att"><a href="/data/att/802/1.cc.pdf">Stanovisko</a></li></ul>
        </div>
      </li>
    </ol>
    """
    hl_url, min_url, bod_map = parse_session_overview(overview_html)
    assert hl_url and "rokovanie_tab_359212=2" in hl_url
    assert min_url == "https://zastupitelstvo.bratislava.sk/data/att/cdb/170695.bb15f3.pdf"
    assert bod_map["1"] == (
        "Bod 1: Zloženie sľubu poslanca",
        [
            (
                "MsZ_Zloženie sľubu",
                "https://zastupitelstvo.bratislava.sk/data/att/801/168752.e37d63.pdf",
            ),
            ("Upravený návrh", "https://zastupitelstvo.bratislava.sk/data/att/801/168753.bb.pdf"),
        ],
    )
    assert bod_map["2"] == ("Bod 2: Rôzne", [])


def test_parse_votes_page_and_councilor_profile() -> None:
    votes_html = """
    <div class="panel panel-window hlasovania 2">
      <div class="panel-heading panel-handler" id="hlasovanie-360732">
        <h3 class="panel-title">Hlasovanie číslo 5 Bod: 1 Uznesenie: Uznesenie 5/2026</h3>
      </div>
      <div class="panel-body">
        <div class="hlasovanie-za">
          <ul class="poslanci"><li><a>Mgr. Antalová Plavuchová Lenka</a></li></ul>
        </div>
        <div class="hlasovanie-proti">
          <ul class="poslanci"><li><a>Ing. Hrčka Ján</a></li></ul>
        </div>
        <div class="hlasovanie-zdrzali">
          <ul class="poslanci"><li><a>Kiča Michal</a></li></ul>
        </div>
        <div class="hlasovanie-nehlasovali">
          <ul class="poslanci"><li><a>Dilik Peter</a></li></ul>
        </div>
        <div class="hlasovanie-nepritomni">
          <ul class="poslanci"><li><a>Ing. Chren Martin</a></li></ul>
        </div>
      </div>
    </div>
    <ul class="pagination"><li><a href="?page=1">1</a></li><li><a href="?page=4">4</a></li></ul>
    """
    materials = [
        ("MsZ_Zloženie sľubu", "https://example.com/mat1.pdf"),
        ("Upravený návrh", "https://example.com/mat2.pdf"),
    ]
    bod_map = {"1": ("Bod 1: Zloženie sľubu poslanca", materials)}
    votes, max_page = parse_votes_page(
        votes_html,
        session_id="s1",
        page_url="https://zastupitelstvo.bratislava.sk/s1/?rokovanie_tab_1=2",
        bod_map=bod_map,
    )
    assert max_page == 4
    assert len(votes) == 1
    v = votes[0]
    assert v.vote_number == 5
    assert v.agenda_item == "Bod 1: Zloženie sľubu poslanca"
    assert v.material_url == "https://example.com/mat1.pdf"
    assert [r.status for r in v.records] == [
        "ZA",
        "PROTI",
        "ZDRZAL_SA",
        "NEHLASOVAL",
        "NEPRITOMNY",
    ]

    profile_html = """
    <html><body>
      <h1>Mgr. Antalová Plavuchová Lenka</h1>
      <p>Volebný obvod: Rača, Vajnory</p>
      <p>Poslanecký klub: Team Bratislava, PS, SaS, Demokrati - podpredsedníčka</p>
      <p>Informácie</p>
    </body></html>
    """
    meta = parse_councilor_profile(
        profile_html,
        "https://zastupitelstvo.bratislava.sk/212609-sk/antalova-plavuchova-lenka/",
    )
    assert meta is not None
    assert meta.full_name == "Mgr. Antalová Plavuchová Lenka"
    assert meta.group == "Team Bratislava, PS, SaS, Demokrati"


@pytest.mark.parametrize(
    ("heading", "title", "agenda"),
    [
        ("Hlasovanie číslo 3", "3", None),
        (
            "Hlasovanie číslo 5 Bod: 1 Uznesenie: Uznesenie 5/2026",
            "Uznesenie 5/2026",
            "Bod 1: Sľub",
        ),
        ("Hlasovanie číslo 6 Uznesenie: Uznesenie MsZ 1038/2025", "Uznesenie MsZ 1038/2025", None),
        ("Hlasovanie číslo 7 Bod: 1", "Hlasovanie", "Bod 1: Sľub"),
        (
            "Hlasovanie číslo 8 Bod: 1 Uznesenie: Návrh Poznámka: skrátenie",
            "skrátenie",
            "Bod 1: Sľub",
        ),
        ("Hlasovanie číslo 9 Poznámka: zaradenie za Bod: 1", "zaradenie za Bod: 1", None),
        # Notes that somebody did not finish, votes of 2024-04-25 and 2019-06-27
        ("Hlasovanie číslo 12 Bod: 1 Poznámka: n", "Hlasovanie", "Bod 1: Sľub"),
        ("Hlasovanie číslo 43 Bod: 1 Uznesenie: Návrh Poznámka: zm", "Návrh", "Bod 1: Sľub"),
    ],
)
def test_vote_title_leaves_out_number_and_agenda_item(heading, title, agenda) -> None:
    html = f"""
    <div class="panel panel-window hlasovania"><div class="panel-heading">{heading}</div>
      <div class="hlasovanie-za"><ul class="poslanci"><li>Ján Hrčka</li></ul></div></div>"""
    votes, _ = parse_votes_page(
        html, session_id="s", page_url="u", bod_map={"1": ("Bod 1: Sľub", [])}
    )
    assert (votes[0].title, votes[0].agenda_item) == (title, agenda)


@pytest.mark.parametrize(
    ("note", "material"),
    [
        ("12.1. - alternatíva č.2", "73647.pdf"),
        ("12.2.", "73621.pdf"),
        ("12.4. - návrh p. Jakubkovič", None),
        ("návrh p. Krúpa", None),
    ],
)
def test_vote_on_one_of_several_proposals_links_its_own_material(note, material) -> None:
    # Session of 2024-06-27, item 12
    html = f"""
    <div class="panel panel-window hlasovania">
      <div class="panel-heading">Hlasovanie číslo 21 Bod: 12 Poznámka: {note}</div>
      <div class="hlasovanie-za"><ul class="poslanci"><li>Ján Hrčka</li></ul></div></div>"""
    materials = [
        ("1_MsZ_Navrh_na_predaj", "73647.pdf"),
        ("2_MsZ_Navrh_na_predaj", "73621.pdf"),
        ("3_MsZ_Navrh_na_predaj", "73622.pdf"),
    ]
    votes, _ = parse_votes_page(
        html, session_id="s", page_url="u", bod_map={"12": ("Bod 12: Predaj", materials)}
    )
    assert votes[0].material_url == material


@pytest.mark.parametrize(
    ("bod", "slug", "agenda", "material"),
    [
        ("", "bod-0", "Bod 0: Zloženie sľubu poslanca", "39719.pdf"),
        ("", "bod-0a", "Bod 0a: Návrh programu", None),
        # The item that the heading names decides
        ("Bod: 0a", "bod-0", "Bod 0a: Návrh programu", None),
    ],
)
def test_item_without_a_number_is_found_by_the_link_of_its_resolution(
    bod, slug, agenda, material
) -> None:
    # Session of 2018-12-19, vote 12
    html = f"""
    <div class="panel panel-window hlasovania">
      <div class="panel-heading">Hlasovanie číslo 12 {bod} Uznesenie:
        <a href="/zasadnutie-19122018/{slug}/?bod-typ-212843=uznesenia#uznesenie-212844">Uznesenie
        2/2018</a></div>
      <div class="hlasovanie-za"><ul class="poslanci"><li>Ján Hrčka</li></ul></div></div>"""
    bod_map = {
        "0": ("Bod 0: Zloženie sľubu poslanca", [("Sľub", "39719.pdf")]),
        "0a": ("Bod 0a: Návrh programu", []),
    }
    [vote], _ = parse_votes_page(html, session_id="s", page_url="u", bod_map=bod_map)
    assert (vote.title, vote.agenda_item, vote.material_url) == (
        "Uznesenie 2/2018",
        agenda,
        material,
    )


def _listing(*dates: str) -> str:
    rows = "".join(
        f'<tr><td><a href="/msz-zasadnutie-{d}/">x</a></td><td>{i}</td></tr>'
        for i, d in enumerate(dates, 1)
    )
    return f"<table>{rows}</table>"


def test_a_district_is_not_shown_as_a_club() -> None:
    html = "<h1>Ján Hrčka</h1><p>Poslanecký klub: Bez klubu</p><p>Volebný obvod: Petržalka</p>"
    meta = parse_councilor_profile(html, "https://zastupitelstvo.bratislava.sk/jan-hrcka/")
    assert meta is not None
    assert meta.group is None


def test_discover_sessions_reads_every_page_of_a_term(tmp_path) -> None:
    pages = {
        ("297313", "0"): _listing("17092026", "27062024"),
        ("297313", "1"): _listing("23052024", "15112022"),
        ("212569", "0"): _listing("29092022"),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        key = (params["volObd"], params.get("page", "0"))
        return httpx.Response(200, text=pages.get(key, "<table></table>"))

    scraper = BratislavaScraper(get_jurisdiction("bratislava"), tmp_path)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        stubs = scraper.discover_sessions(client)

    assert [s.session_date for s in stubs] == [
        "2026-09-17",
        "2024-06-27",
        "2024-05-23",
        "2022-11-15",
        "2022-09-29",
    ]
    assert scraper._session_meta[stubs[3].session_id]["term_id"] == "2022-2026"


def test_discover_sessions_stops_when_the_portal_repeats_a_page(tmp_path) -> None:
    same = httpx.MockTransport(lambda _: httpx.Response(200, text=_listing("17092026")))
    scraper = BratislavaScraper(get_jurisdiction("bratislava"), tmp_path)
    with httpx.Client(transport=same) as client:
        stubs = scraper.discover_sessions(client)
    assert len(stubs) == 1


def test_fetch_session_reads_every_page_of_votes(tmp_path) -> None:
    session = "https://zastupitelstvo.bratislava.sk/msz-zasadnutie-27022020/"

    def votes_page(number: int, *pager: int) -> str:
        links = "".join(f'<a href="{session}?page={p}">{p + 1}</a>' for p in pager)
        return f"""
        <div class="panel panel-window hlasovania">
          <div class="panel-heading" id="hlasovanie-{number}">Hlasovanie číslo {number}</div>
          <div class="hlasovanie-za"><ul class="poslanci"><li>Ján Hrčka</li></ul></div>
        </div><div class="pagination">{links}</div>"""

    # The first page has no number, the second one is page=1. Its pager may hide the last page.
    pages = {"1": votes_page(2, 2), "2": votes_page(3, 1)}

    def respond(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "page" in params:
            return httpx.Response(200, text=pages[params["page"]])
        if "rokovanie_tab_1" in params:
            return httpx.Response(200, text=votes_page(1, 1))
        return httpx.Response(200, text=f'<a href="{session}?rokovanie_tab_1=2">Hlasovania</a>')

    scraper = BratislavaScraper(get_jurisdiction("bratislava"), tmp_path)
    stub = SessionStub(session_id="s", title="", session_date="2020-02-27", source_url=session)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        raw = scraper.fetch_session(client, stub)

    assert [v.vote_number for v in raw.votes] == [1, 2, 3]
