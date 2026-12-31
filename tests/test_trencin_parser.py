from __future__ import annotations

from municipal_tracker.scrapers.trencin import (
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
    assert v_pdf == ["https://trencin.sk/wp-content/uploads/2026/12/Hlasovanie-MsZ_2026_12_9.pdf"]
    assert m_pdf == "https://trencin.sk/wp-content/uploads/2026/12/Zapisnica-MsZ_2026_12_09.pdf"
    assert r_pdf == ["https://trencin.sk/wp-content/uploads/2026/12/Uznesenia_2026_12_09.pdf"]


def test_materials_about_resolutions_are_not_the_resolutions_of_the_session() -> None:
    # The page of 18 November 2026 lists the material of item C8 above the resolutions.
    uploads = "https://trencin.sk/wp-content/uploads/2026/11"
    material = (
        f'<a href="{uploads}/bod-C8-Navrh-na-zmenu-uznesenia-zameru-SMART-City.pdf">'
        "bod C8 Návrh na zmenu uznesenia zámeru SMART City</a>"
    )
    resolutions = f"{uploads}/Uznesenia_2026_11_18-ustanovujuce-zasadnutie.pdf"
    link = f'<a href="{resolutions}">Uznesenia_2026_11_18 – ustanovujúce zasadnutie</a>'
    assert parse_trencin_session_links(material + link)[2] == [resolutions]
    assert parse_trencin_session_links(material)[2] == []
