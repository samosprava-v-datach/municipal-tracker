from __future__ import annotations

import json
from pathlib import Path

from municipal_tracker.processing import name_token_key, process_jurisdiction
from municipal_tracker.site_data import build_site_data


def test_name_token_key_matches_reversed_and_titled_names() -> None:
    assert name_token_key("Fuzák Juraj") == name_token_key("Juraj Fuzák")
    assert name_token_key("Mgr. Ing. Marián Galbavý") == name_token_key("Galbavý Marián")
    assert name_token_key("Katarína Ďurková, PhD.") == name_token_key("Ďurková Katarína")


def test_end_to_end_processing_and_site_bundle(tmp_path: Path) -> None:
    raw_root = tmp_path / "raw"
    proc_root = tmp_path / "processed"
    site_out = tmp_path / "site_data"

    trnava_sessions = raw_root / "trnava" / "sessions"
    trnava_sessions.mkdir(parents=True)

    (raw_root / "trnava" / "councilors.json").write_text(
        json.dumps(
            {
                "jurisdiction_slug": "trnava",
                "councilors": [
                    {
                        "councilor_id": "juraj-fuzak",
                        "full_name": "Juraj Fuzák",
                        "group": "Volebný obvod č. 1: Trnava – stred",
                        "email": "juraj.fuzak@trnava.sk",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    (trnava_sessions / "318.json").write_text(
        json.dumps(
            {
                "jurisdiction_slug": "trnava",
                "session_id": "318",
                "term_id": "2022-2026",
                "session_number": "17",
                "session_date": "2025-09-16",
                "title": "17. riadne zasadnutie MsZ",
                "source_url": "https://www.trnava.sk/zasadnutie/318",
                "minutes_url": "https://www.trnava.sk/download.dat?id=Z1",
                "resolutions_url": None,
                "video_url": None,
                "fetched_at_utc": "2026-01-01T00:00:00+00:00",
                "warnings": [],
                "votes": [
                    {
                        "vote_id": "trnava-318-1",
                        "vote_number": 1,
                        "title": "Rozpočet",
                        "result": None,
                        "source_url": "https://www.trnava.sk/zasadnutie/318#v1",
                        "records": [
                            {"councilor_name": "Fuzák Juraj", "status": "ZA", "raw_status": "[Za]"},
                            {
                                "councilor_name": "Kramár Branislav",
                                "status": "NEHLASOVAL",
                                "raw_status": "[Nehlasoval(a)]",
                            },
                        ],
                    },
                    {
                        "vote_id": "trnava-318-2",
                        "vote_number": 2,
                        "title": "Doprava",
                        "result": None,
                        "source_url": "https://www.trnava.sk/zasadnutie/318#v2",
                        "records": [
                            {"councilor_name": "Fuzák Juraj", "status": "ZA", "raw_status": "[Za]"},
                            {
                                "councilor_name": "Kramár Branislav",
                                "status": "NEPRITOMNY",
                                "raw_status": "[Chýbal(a)]",
                            },
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    meta = process_jurisdiction("trnava", raw_root, proc_root)
    assert meta["votes_total"] == 2
    assert meta["councilor_votes_total"] == 4

    index = build_site_data(proc_root, site_out)
    assert index["default_jurisdiction"] == "trnava"

    ov_abs0n = json.loads(
        (site_out / "trnava" / "terms" / "2022-2026" / "overview_full_abs0n.json").read_text(
            encoding="utf-8"
        )
    )
    ov_abs0 = json.loads(
        (site_out / "trnava" / "terms" / "2022-2026" / "overview_full_abs0.json").read_text(
            encoding="utf-8"
        )
    )

    by_name_0n = {c["councilor_name"]: c for c in ov_abs0n["councilors"]}
    by_name_0 = {c["councilor_name"]: c for c in ov_abs0["councilors"]}

    # Matched district + clean display name from councilors.json
    assert by_name_0n["Juraj Fuzák"]["group"] == "Volebný obvod č. 1: Trnava – stred"
    assert by_name_0n["Juraj Fuzák"]["participation_rate"] == 1.0

    # Kramár: 1 NEHLASOVAL + 1 NEPRITOMNY -> 0.0 under abs0n, 0.5 under abs0
    assert by_name_0n["Kramár Branislav"]["participation_rate"] == 0.0
    assert by_name_0["Kramár Branislav"]["participation_rate"] == 0.5

    # Session trends & votes bundle & cross-city summary
    assert len(ov_abs0n["session_trends"]) == 1
    assert ov_abs0n["session_trends"][0]["session_date"] == "2025-09-16"

    votes_bundle = json.loads(
        (site_out / "trnava" / "terms" / "2022-2026" / "votes.json").read_text(encoding="utf-8")
    )
    assert votes_bundle["total_votes"] == 2

    trnava_idx = next(j for j in index["jurisdictions"] if j["slug"] == "trnava")
    assert trnava_idx["summary"]["median_participation"] == 0.5
    assert trnava_idx["summary"]["compare_term_id"] == "2022-2026"
