from __future__ import annotations

from municipal_tracker.scrapers.ttsk import (
    normalize_ttsk_vote_status,
    parse_councilors_payload,
    parse_iso_date,
    parse_session_detail_tree,
    parse_vote_records,
)


def test_parse_iso_date_and_vote_statuses() -> None:
    assert parse_iso_date("2024-02-14T00:00:00.0000000+01:00") == "2024-02-14"
    assert parse_iso_date(None) is None

    assert normalize_ttsk_vote_status({"za": True}) == ("ZA", "Za")
    assert normalize_ttsk_vote_status({"proti": True}) == ("PROTI", "Proti")
    assert normalize_ttsk_vote_status({"zdrzalSa": True}) == ("ZDRZAL_SA", "Zdržal sa")
    assert normalize_ttsk_vote_status({"nehlasoval": True}) == ("NEHLASOVAL", "Nehlasoval")
    assert normalize_ttsk_vote_status({"nepritomny": True}) == ("NEPRITOMNY", "Neprítomný")
    assert normalize_ttsk_vote_status({}) == (None, "unknown")


def test_parse_session_detail_tree_extracts_votes_materials_and_attachments() -> None:
    detail = {
        "children": [
            {
                "name": "Program",
                "children": [
                    {
                        "name": "1. Schválenie programu",
                        "route": "1",
                        "children": [
                            {
                                "route": "materialy",
                                "children": [
                                    {
                                        "name": "program.pdf",
                                        "href": "/OSamApi/fileDownloadDZ/mat-1",
                                    }
                                ],
                            },
                            {
                                "route": "hlasovania",
                                "children": [
                                    {
                                        "idBodProgramu": "bod-guid-1",
                                        "name": "1",
                                        "route": "1",
                                        "note": "Schválenie programu zasadnutia",
                                    }
                                ],
                            },
                        ],
                    }
                ],
            },
            {
                "name": "Prílohy rokovania",
                "children": [
                    {
                        "name": "Zápisnica z 10. riadneho zasadnutia.pdf",
                        "href": "/OSamApi/fileDownloadDZ/zap-1",
                    },
                    {
                        "name": "10. riadne - uznesenia.zip",
                        "href": "/OSamApi/fileDownloadDZ/uzn-1",
                    },
                ],
            },
        ]
    }
    specs, minutes_url, resolutions_url = parse_session_detail_tree(detail)
    assert len(specs) == 1
    assert specs[0]["id_bod"] == "bod-guid-1"
    assert specs[0]["agenda_item"] == "1. Schválenie programu"
    assert specs[0]["material_url"] == "https://osam.trnava-vuc.sk/OSamApi/fileDownloadDZ/mat-1"
    assert minutes_url == "https://osam.trnava-vuc.sk/OSamApi/fileDownloadDZ/zap-1"
    assert resolutions_url == "https://osam.trnava-vuc.sk/OSamApi/fileDownloadDZ/uzn-1"

    # Older minutes do not say so in the name
    detail["children"][1]["children"][0]["name"] = "7.riadne ZTTSK - 07.11.2018-01.pdf"
    assert parse_session_detail_tree(detail)[1:] == (minutes_url, resolutions_url)


def test_parse_vote_records_and_councilors() -> None:
    payload = {
        "children": [
            {
                "Name": "Agócs Gergely, Mgr.",
                "nepritomny": True,
                "za": False,
                "proti": False,
                "zdrzalSa": False,
                "nehlasoval": False,
            },
            {
                "Name": "Babičová Iveta, Ing.",
                "nepritomny": False,
                "za": True,
                "proti": False,
                "zdrzalSa": False,
                "nehlasoval": False,
            },
        ]
    }
    records, warnings = parse_vote_records(payload, vote_id="ttsk-1-1")
    assert warnings == []
    assert [(r.councilor_name, r.status) for r in records] == [
        ("Agócs Gergely, Mgr.", "NEPRITOMNY"),
        ("Babičová Iveta, Ing.", "ZA"),
    ]

    cs = parse_councilors_payload(
        {
            "Data": [
                {
                    "osobaId": "os-1",
                    "meno": "Gergely",
                    "priezvisko": "Agócs",
                    "vObvod": "Galanta",
                    "email": "gergely.agocs@trnava-vuc.sk",
                }
            ]
        },
        term_name="2022-2026",
    )
    assert len(cs) == 1
    assert cs[0].full_name == "Gergely Agócs"
    assert cs[0].group == "Okres Galanta"


def test_vote_records_drop_personal_numbers_and_repeated_rows() -> None:
    row = {"Name": "Agócs Gergely, Mgr., Osobné číslo:65", "za": True}
    records, warnings = parse_vote_records({"children": [row, row]}, vote_id="ttsk-1-1")
    assert warnings == []
    assert [r.councilor_name for r in records] == ["Agócs Gergely, Mgr."]
