from __future__ import annotations

from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.trnava import (
    infer_municipal_term,
    parse_councilors_page,
    parse_listing_page,
    parse_session_page,
    parse_sk_date,
)


def test_parse_sk_date_and_term() -> None:
    assert parse_sk_date("16. 9. 2025") == "2025-09-16"
    assert parse_sk_date("8. 12. 2026") == "2026-12-08"
    assert parse_sk_date("no date") is None

    assert infer_municipal_term("2026-12-08") == "2026-2030"
    assert infer_municipal_term("2025-09-16") == "2022-2026"
    assert infer_municipal_term("2021-04-27") == "2018-2022"
    assert infer_municipal_term("2017-10-10") == "2014-2018"


def test_parse_listing_page_dedups_and_normalizes_pagination() -> None:
    html = """
    <table>
      <tr><td><a href="/zasadnutie/318">17. riadne zasadnutie MsZ</a></td><td>16. 9. 2025</td></tr>
      <tr><td><a href="/zasadnutie/317">16. riadne zasadnutie MsZ</a></td><td>24. 6. 2025</td></tr>
    </table>
    <a href="/zasadnutia/msz?page=2">2</a>
    <a href="/zasadnutia/msz?page=2&amp;sort=DateFrom">2 sorted</a>
    """
    stubs, pages = parse_listing_page(html)
    assert [s.session_id for s in stubs] == ["318", "317"]
    assert stubs[0].session_date == "2025-09-16"
    assert pages == ["https://www.trnava.sk/zasadnutia/msz?page=2"]


def test_parse_session_page_extracts_all_statuses_and_links() -> None:
    html = """
    <div id="skiplink-content">
      <h1>17. riadne zasadnutie Mestského zastupiteľstva mesta Trnava</h1>
      <h3>06.01 Určenie platu primátorky mesta Trnava</h3>
      <div class="card">
        <div id="accordion-hlasovanie-heading-6398"><h5>návrh posl. Uhlíka</h5></div>
        <div id="accordion-hlasovanie-body-6398"
             aria-labelledby="accordion-hlasovanie-heading-6398">
          <div class="row">
            <div>
              <i class="fas fa-circle status status-aye"></i>
              <span class="name">Fuzák Juraj</span>
              <span class="vote">[Za]</span>
            </div>
            <div>
              <i class="fas fa-circle status status-no"></i>
              <span class="name">Galbavý Marián</span>
              <span class="vote">[Proti]</span>
            </div>
            <div>
              <i class="fas fa-circle status status-abstained"></i>
              <span class="name">Mráz Rastislav</span>
              <span class="vote">[Zdržal(a) sa]</span>
            </div>
            <div>
              <i class="fas fa-circle status status-not"></i>
              <span class="name">Novota Juraj</span>
              <span class="vote">[Nehlasoval(a)]</span>
            </div>
            <div>
              <i class="far fa-circle status status-missing"></i>
              <span class="name">Kramár Branislav</span>
              <span class="vote">[Chýbal(a)]</span>
            </div>
          </div>
        </div>
      </div>
      <div id="nav-1-1-default-hor-left--materialy">
        <a href="download.dat?id=MAT61">06.01. Určenie platu primátora</a>
      </div>
      <div id="nav-1-1-default-hor-left--zapsnica">
        <a href="download.dat?id=ZAP1">Zápisnica</a>
      </div>
      <div id="nav-1-1-default-hor-left--uznesenia">
        <a href="download.dat?id=UZN1">Uznesenia</a>
      </div>
      <div id="nav-1-1-default-hor-left--video">
        <iframe src="https://www.youtube.com/embed/abc123"></iframe>
      </div>
    </div>
    """
    stub = SessionStub(
        session_id="318",
        title="17. riadne zasadnutie MsZ",
        session_date="2025-09-16",
        source_url="https://www.trnava.sk/zasadnutie/318",
    )
    session = parse_session_page(html, stub, fetched_at_utc="2026-01-01T00:00:00+00:00")
    assert session.term_id == "2022-2026"
    assert session.session_number == "17"
    assert session.minutes_url == "https://www.trnava.sk/download.dat?id=ZAP1"
    assert session.resolutions_url == "https://www.trnava.sk/download.dat?id=UZN1"
    assert session.video_url == "https://www.youtube.com/embed/abc123"
    assert session.warnings == []
    assert len(session.votes) == 1

    vote = session.votes[0]
    assert vote.vote_id == "trnava-318-6398"
    assert vote.title == "návrh posl. Uhlíka"
    assert vote.agenda_item == "06.01 Určenie platu primátorky mesta Trnava"
    assert vote.material_url == "https://www.trnava.sk/download.dat?id=MAT61"
    assert vote.source_url == "https://www.trnava.sk/zasadnutie/318#accordion-hlasovanie-body-6398"
    assert [r.status for r in vote.records] == [
        "ZA",
        "PROTI",
        "ZDRZAL_SA",
        "NEHLASOVAL",
        "NEPRITOMNY",
    ]


def test_parse_councilors_page_extracts_districts() -> None:
    html = """
    <div id="skiplink-content">
      <h3>Volebný obvod č. 1: Trnava – stred (Staré mesto)</h3>
      <p>Katarína Ďurková,
        <a href="mailto:katarina.durkova@trnava.sk">katarina.durkova@trnava.sk</a><br/>
        Marcel Krajčo,
        <a href="mailto:marcel.krajco@trnava.sk">marcel.krajco@trnava.sk</a>
      </p>
    </div>
    """
    councilors = parse_councilors_page(html, term_id="2026-2030")
    assert len(councilors) == 2
    assert councilors[0].full_name == "Katarína Ďurková"
    assert councilors[0].group == "Volebný obvod č. 1: Trnava – stred"
    assert councilors[1].email == "marcel.krajco@trnava.sk"
