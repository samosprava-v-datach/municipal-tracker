from __future__ import annotations

from pathlib import Path

import httpx
import pymupdf

from municipal_tracker.models import CouncilorVote, RawVote
from municipal_tracker.processing import name_token_key
from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.base import SessionStub
from municipal_tracker.scrapers.zilina import (
    ZilinaScraper,
    drop_contradicted_non_votes,
    parse_zilina_session_links,
)

UPLOADS = "https://zilina.sk/wp-content/uploads/2023/"


def test_voting_document_without_the_word_voting_is_found() -> None:
    page = f"""
    <a href="{UPLOADS}11/Uznesenia-7.-MZ-12.12.2023-scan.pdf">Uznesenia 7. MZ 12.12.2023</a>
    <a href="{UPLOADS}11/7.-MZ-12.12.2023-–-spracovane.pdf">7.-MZ-12.12.2023-–-spracovane</a>
    <a href="{UPLOADS}11/Zapisnica-7.-MZ.pdf">Zapisnica 7. MZ</a>
    """
    voting, minutes, _ = parse_zilina_session_links(page)
    assert voting == [f"{UPLOADS}11/7.-MZ-12.12.2023-–-spracovane.pdf"]
    assert minutes == f"{UPLOADS}11/Zapisnica-7.-MZ.pdf"


def test_resolutions_are_not_a_report_about_resolutions() -> None:
    page = f"""
    <a href="{UPLOADS}04/Oprava-uznesenia-268_2024.pdf">Oprava uznesenia 268/2024</a>
    <a href="{UPLOADS}04/02.-Sprava-o-plneni-uzneseni-MZ.pdf">2. Správa o plnení uznesení</a>
    <a href="{UPLOADS}04/Uznesenia-4.-MZ.pdf">Uznesenia 4. MZ - 24.04.2023</a>
    <a href="{UPLOADS}04/Hlasovanie-4.-MZ.pdf">Hlasovanie 4. MZ</a>
    """
    voting, _, resolutions = parse_zilina_session_links(page)
    assert voting == [f"{UPLOADS}04/Hlasovanie-4.-MZ.pdf"]
    assert resolutions == f"{UPLOADS}04/Uznesenia-4.-MZ.pdf"


def test_councilor_listed_as_voting_and_not_voting_has_one_record() -> None:
    vote = RawVote(
        vote_id="zilina-1-73-73",
        vote_number=73,
        title="Harmonogram",
        result=None,
        source_url="x",
        records=[
            CouncilorVote("Mgr. Karol Haas", "ZA", "Za"),
            CouncilorVote("Ing. Ján Ničík", "NEHLASOVAL", "Nehlasovali"),
            CouncilorVote("Mgr. Karol Haas", "NEHLASOVAL", "Nehlasovali"),
        ],
    )
    [fixed], warnings = drop_contradicted_non_votes([vote])
    assert [(r.councilor_name, r.status) for r in fixed.records] == [
        ("Mgr. Karol Haas", "ZA"),
        ("Ing. Ján Ničík", "NEHLASOVAL"),
    ]
    assert len(warnings) == 1 and "Karol Haas" in warnings[0]


VOTING = """Číslo hlasovania: 1
Schválenie programu
Poslanci mestského zastupiteľstva hlasovali nasledovne:
Za: 2
Proti: 0
Zdržali sa: 0
Nehlasovali: 0
Prítomní: 2
Za:
Mgr. Denis Cáder
Ing. Ján Ničík"""

# Names wrap and titles follow commas. Ničík came later and voted.
ATTENDANCE = """Dochádzka poslancov
Prítomní poslanci: Mgr. Denis Cáder, Karol Čepec
Ospravedlnení poslanci: Mgr. et. Mgr. Jana Barčák Filipová, Ing. Jozef Juriš, MBA, JUDr. Jozef
Augustín, LL. M., PhD., Ing. Igor. Choma, Ing. Ján Ničík,
Neprítomní poslanci: Mgr. Peter Cibulkap"""


def _pdf(lines: str) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        html = "".join(f"<p style='margin:0'>{line}</p>" for line in lines.splitlines())
        page.insert_htmlbox(pymupdf.Rect(40, 40, 560, 800), html)
        return doc.tobytes()


def _absent(tmp_path: Path, title: str, session_id: str = "1") -> set[str]:
    files = {"/Hlasovanie.pdf": _pdf(VOTING), "/28.-MMZ-Dochadzka-1.pdf": _pdf(ATTENDANCE)}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path in files:
            return httpx.Response(200, content=files[request.url.path])
        return httpx.Response(200, text="".join(f'<a href="{f}">{f[1:-4]}</a>' for f in files))

    stub = SessionStub(session_id, title, "2026-09-28", "https://zilina.sk/zasadnutia/28/")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        session = ZilinaScraper(get_jurisdiction("zilina"), tmp_path).fetch_session(client, stub)
    [vote] = session.votes
    assert sum(r.status == "ZA" for r in vote.records) == 2
    absent = [name_token_key(r.councilor_name) for r in vote.records if r.status == "NEPRITOMNY"]
    assert len(absent) == len(set(absent)) == len(vote.records) - 2
    return set(absent)


def test_councilors_missing_a_whole_session_are_absent(tmp_path: Path) -> None:
    assert _absent(tmp_path, "28. zasadnutie Mestského zastupiteľstva v Žiline") == {
        "barcak-filipova-jana",
        "jozef-juris",
        "augustin-jozef",
        "choma-igor",
        "cibulka-peter",
    }


def test_nobody_is_added_as_absent_to_the_constituent_session(tmp_path: Path) -> None:
    title = "Ustanovujúce zasadnutie Mestského zastupiteľstva v Žiline"
    assert _absent(tmp_path, title) == set()


def test_who_left_the_constituent_session_after_the_oath_is_absent(tmp_path: Path) -> None:
    title = "Ustanovujúce zasadnutie Mestského zastupiteľstva v Žiline, konané dňa 22.11.2022"
    assert _absent(tmp_path, title, "38736") == {"durmis-peter", "sona-turcanyiova"}
