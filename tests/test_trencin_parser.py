from __future__ import annotations

from municipal_tracker.scrapers.trencin import (
    _extract_names_from_spans,
    parse_trencin_listing,
    parse_trencin_session_links,
)


def test_parse_trencin_listing_and_links() -> None:
    html = """
    <a href="/samosprava/detail-zasadnutia/?id=1590-mestske-zastupitelstvo-datum-2026-12-09">
      2026-12-09 - Zasadnutie Mestského zastupiteľstva
    </a>
    <a href="/samosprava/detail-zasadnutia/?id=430-mestske-zastupitelstvo-datum-2011-02-10">
      2011-02-10 - Zasadnutie Mestského zastupiteľstva
    </a>
    """
    stubs = parse_trencin_listing(html, min_date="2022-11-01")
    assert len(stubs) == 1
    assert stubs[0].session_date == "2026-12-09"

    detail_html = """
    <a href="/wp-content/uploads/2026/12/Zapisnica-MsZ_2026_12_09.pdf">Zápisnica</a>
    <a href="/wp-content/uploads/2026/12/Uznesenia_2026_12_09.pdf">Uznesenia</a>
    <a href="/wp-content/uploads/2026/12/Hlasovanie-MsZ_2026_12_9.pdf">Hlasovanie</a>
    """
    v_pdf, m_pdf, r_pdf = parse_trencin_session_links(detail_html)
    assert v_pdf == "https://trencin.sk/wp-content/uploads/2026/12/Hlasovanie-MsZ_2026_12_9.pdf"
    assert m_pdf == "https://trencin.sk/wp-content/uploads/2026/12/Zapisnica-MsZ_2026_12_09.pdf"
    assert r_pdf == "https://trencin.sk/wp-content/uploads/2026/12/Uznesenia_2026_12_09.pdf"


def test_extract_names_from_bold_surname_spans() -> None:
    spans = [
        {"x": 74.0, "y": 287.0, "text": "Ing. Drahoslav", "is_bold": False},
        {"x": 142.0, "y": 287.0, "text": "Bočák", "is_bold": True},
        {"x": 172.0, "y": 287.0, "text": "Mgr. Kamil", "is_bold": False},
        {"x": 226.0, "y": 287.0, "text": "Bystrický", "is_bold": True},
    ]
    assert _extract_names_from_spans(spans) == ["Ing. Drahoslav Bočák", "Mgr. Kamil Bystrický"]
