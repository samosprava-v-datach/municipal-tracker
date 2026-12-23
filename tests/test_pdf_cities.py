from __future__ import annotations

from municipal_tracker.scrapers.banska_bystrica import parse_bb_egov_table
from municipal_tracker.scrapers.nitra import parse_nitra_session_links, parse_nitra_term_page
from municipal_tracker.scrapers.pdf_voting import is_valid_person_name
from municipal_tracker.scrapers.zilina import parse_zilina_session_links


def test_is_valid_person_name_rejects_agenda_prose() -> None:
    assert is_valid_person_name("Ing. Lukáš Berec")
    assert is_valid_person_name("MUDr. Jozef Baláž")
    assert is_valid_person_name("Denisa Branikovičová")
    assert is_valid_person_name("JUDr. Jozef Augustín, PhD., LL.M.")

    assert not is_valid_person_name("„Návrh na rozpočtové opatrenia v rozpočte")
    assert not is_valid_person_name("Zasadací poriadok -")
    assert not is_valid_person_name("obstarávania územnoplánovacej dokumentácie -")
    assert not is_valid_person_name("Pozn.:")
    assert not is_valid_person_name("21")


def test_parse_bb_egov_table() -> None:
    html = """
    <table>
      <tr>
        <td>Mestské zastupiteľstvo</td>
        <td>2026</td>
        <td>2</td>
        <td>15.12.2026</td>
        <td><a href="FileOutputHttpHandler.ashx?arguments=POZ" title="Pozvánka.pdf"></a></td>
        <td><a href="FileOutputHttpHandler.ashx?arguments=ZAP" title="Zápisnica.pdf"></a></td>
        <td><a href="FileOutputHttpHandler.ashx?arguments=UZN" title="Uznesenia.pdf"></a></td>
        <td><a href="FileOutputHttpHandler.ashx?arguments=HLA" title="HLASOVANIE MSZ.PDF"></a></td>
      </tr>
    </table>
    """
    rows = parse_bb_egov_table(html)
    assert len(rows) == 1
    stub, meta = rows[0]
    assert stub.session_date == "2026-12-15"
    assert (
        meta["voting_pdf_url"]
        == "https://egov.banskabystrica.sk/FileOutputHttpHandler.ashx?arguments=HLA"
    )
    assert (
        meta["minutes_url"]
        == "https://egov.banskabystrica.sk/FileOutputHttpHandler.ashx?arguments=ZAP"
    )


def test_parse_nitra_and_zilina_links() -> None:
    nitra_idx = """
    <a href="/2-riadne-zasadnutie-mestskeho-zastupitelstva-v-nitre-zvolane-na-10-12-2026/">
      2. riadne zasadnutie MsZ 10.12.2026
    </a>
    """
    stubs = parse_nitra_term_page(nitra_idx)
    assert len(stubs) == 1
    assert stubs[0].session_date == "2026-12-10"

    nitra_sess = """
    <main>
      <a href="/wp-content/uploads/2026/12/Hlasovania-2.pdf">Hlasovania</a>
      <a href="/wp-content/uploads/2026/12/Zapisnica-2.pdf">Zápisnica</a>
      <a href="/wp-content/uploads/2026/12/Uznesenia-2.pdf">Uznesenia</a>
    </main>
    """
    vp, mp, rp = parse_nitra_session_links(nitra_sess)
    assert [u.rsplit("/", 1)[1] for u in vp] == ["Hlasovania-2.pdf"]
    assert mp and mp.endswith("Zapisnica-2.pdf")
    assert rp and rp.endswith("Uznesenia-2.pdf")

    zilina_sess = """
    <a href="https://zilina.sk/wp-content/uploads/2026/12/hlasovanie-2.-MZ.pdf">hlasovanie 2. MZ</a>
    <a href="https://zilina.sk/wp-content/uploads/2026/12/Uznesenia.pdf">Uznesenia</a>
    """
    zvp, zmp, zrp = parse_zilina_session_links(zilina_sess)
    assert [u.rsplit("/", 1)[1] for u in zvp] == ["hlasovanie-2.-MZ.pdf"]
    assert zmp is None
    assert zrp and zrp.endswith("Uznesenia.pdf")
