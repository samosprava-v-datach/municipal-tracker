from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from municipal_tracker.processing import UNKNOWN_GROUP, name_token_key, process_jurisdiction
from municipal_tracker.site_data import build_site_data

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="the site's code needs Node")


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
                        "group": "Volebný obvod č. 3: Trnava – sever",
                        "email": "juraj.fuzak@trnava.sk",
                        "term_id": "2022-2026",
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
    assert by_name_0n["Juraj Fuzák"]["group"] == "Volebný obvod č. 3: Trnava – sever"
    assert by_name_0n["Juraj Fuzák"]["participation_rate"] == 1.0

    # Kramár: 1 NEHLASOVAL + 1 NEPRITOMNY -> 0.0 under abs0n, 0.5 under abs0
    assert by_name_0n["Branislav Kramár"]["participation_rate"] == 0.0
    assert by_name_0["Branislav Kramár"]["participation_rate"] == 0.5

    # Session trends & votes bundle & cross-city summary
    assert len(ov_abs0n["session_trends"]) == 1
    assert ov_abs0n["session_trends"][0]["session_date"] == "2025-09-16"

    votes_bundle = json.loads(
        (site_out / "trnava" / "terms" / "2022-2026" / "votes.json").read_text(encoding="utf-8")
    )
    assert votes_bundle["total_votes"] == 2
    # Profiles refer to the votes of the term instead of repeating their details
    profile = json.loads(
        (
            site_out
            / "trnava"
            / "terms"
            / "2022-2026"
            / "councilors"
            / f"{by_name_0n['Branislav Kramár']['councilor_key']}.json"
        ).read_text(encoding="utf-8")
    )
    assert profile["vote_statuses"].keys() == {v["vote_id"] for v in votes_bundle["votes"]}
    assert sorted(profile["vote_statuses"].values()) == ["NEHLASOVAL", "NEPRITOMNY"]

    trnava_idx = next(j for j in index["jurisdictions"] if j["slug"] == "trnava")
    assert trnava_idx["summary"]["median_participation"] == 0.5
    assert trnava_idx["summary"]["compare_term_id"] == "2022-2026"


def write_session(raw_dir: Path, number: int, term: str, voters: dict[str, str], **extra) -> None:
    session = {
        "session_id": str(number),
        "term_id": term,
        "session_date": f"2025-{number:02d}-01",
        "votes": [
            {
                "vote_id": f"v{number}",
                "vote_number": 1,
                "records": [{"councilor_name": n, "status": st} for n, st in voters.items()],
            }
        ],
        **extra,
    }
    path = raw_dir / "sessions" / f"{number}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(session), encoding="utf-8")


def read_attendance(proc_root: Path, slug: str) -> dict[tuple[str, str], dict]:
    path = proc_root / slug / "councilor_attendance.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return {(r["term_id"], r["councilor_name"]): r for r in rows}


def test_missing_a_whole_session_counts_as_absence_only_during_membership(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "nitra"
    lists = [
        ["Jana Nová", "Peter Starý"],
        ["Peter Starý"],
        ["Jana Nová", "Eva Mladá"],
    ]
    for number, names in enumerate(lists, start=1):
        voters = dict.fromkeys(names, "ZA")
        write_session(raw_dir, number, "2022-2026", voters, absences_inferred=True)

    process_jurisdiction("nitra", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "nitra")
    totals = {name: (r["total_votes"], r["votes_absent"]) for (_, name), r in rows.items()}
    # Nová skipped session 2; Starý left after it and Mladá joined later
    assert totals == {"Jana Nová": (3, 1), "Peter Starý": (2, 0), "Eva Mladá": (1, 0)}


def test_absences_use_members_known_from_sessions_with_complete_rosters(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "ttsk"
    both = dict.fromkeys(["Jana Nová", "Peter Starý"], "ZA")
    write_session(raw_dir, 1, "2022-2026", both)
    write_session(raw_dir, 2, "2022-2026", {"Jana Nová": "ZA"}, absences_inferred=True)
    write_session(raw_dir, 3, "2022-2026", both)

    process_jurisdiction("ttsk", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "ttsk")
    assert rows["2022-2026", "Peter Starý"]["votes_absent"] == 1
    assert rows["2022-2026", "Jana Nová"]["votes_absent"] == 0


def test_trials_of_the_voting_device_and_attendance_checks_do_not_count(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "zsk"
    write_session(raw_dir, 1, "2022-2026", {"Jana Nová": "NEHLASOVAL"})
    path = raw_dir / "sessions" / "1.json"
    session = json.loads(path.read_text(encoding="utf-8"))
    session["votes"] = [
        {**session["votes"][0], "vote_id": title, "title": title}
        for title in (
            "Skúška hlasovacieho zariadenia",
            "Skušobné hlasovanie )",
            "Prezentácia",
            "prezencia",
            "prezentácia / zmätočné hlasovanie",
            "prezentácia poslancov – Nie sú uznášania schopní.",
            "prezenčné hlasovanie po obedovej prestávke",
            "2. prezenčné hlasovanie",
            "kontrolne hlasovanie",
            "kontrola uznášaniaschopnosti",
            "Skúšky v škole",
            "Prezentácia projektu výstavby novej nemocnice",
        )
    ]
    path.write_text(json.dumps(session), encoding="utf-8")

    process_jurisdiction("zsk", tmp_path / "raw", tmp_path / "processed")
    assert (
        read_attendance(tmp_path / "processed", "zsk")["2022-2026", "Jana Nová"]["total_votes"] == 2
    )


def test_a_replacement_is_not_absent_before_the_first_ballot(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "presov"
    for number, first in ((1, None), (2, "Eva Mladá"), (3, None)):
        write_session(raw_dir, number, "2022-2026", {"Jana Nová": "ZA"}, absences_inferred=True)
        path = raw_dir / "sessions" / f"{number}.json"
        session = json.loads(path.read_text(encoding="utf-8"))
        ballot = session["votes"][0]
        statuses = ("NEPRITOMNY", "ZA", "NEPRITOMNY") if first else ("ZA",)
        session["votes"] = [
            {**ballot, "vote_id": f"{number}-{i}", "records": [*ballot["records"]]}
            for i in range(len(statuses))
        ]
        for vote, status in zip(session["votes"], statuses):
            if first:
                vote["records"].append({"councilor_name": first, "status": status})
        path.write_text(json.dumps(session), encoding="utf-8")

    process_jurisdiction("presov", tmp_path / "raw", tmp_path / "processed")
    row = read_attendance(tmp_path / "processed", "presov")["2022-2026", "Eva Mladá"]
    # The oath may have come after the first vote; the absence from the last one counts.
    assert (row["total_votes"], row["votes_absent"]) == (2, 1)


def test_sessions_of_one_day_keep_the_order_of_their_numbers(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "presov"
    day = {"session_date": "2026-11-11", "absences_inferred": True}
    write_session(
        raw_dir, 1, "2026-2030", {"Jana Nová": "ZA"}, session_id="z", session_number="1", **day
    )
    write_session(
        raw_dir, 2, "2026-2030", {"Peter Starý": "ZA"}, session_id="a", session_number="2", **day
    )
    both = dict.fromkeys(["Jana Nová", "Peter Starý"], "ZA")
    write_session(raw_dir, 3, "2026-2030", both, session_date="2026-12-11")

    process_jurisdiction("presov", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "presov")
    # Nová was a member at session 2, Starý is not known to be one at session 1.
    assert rows["2026-2030", "Jana Nová"]["votes_absent"] == 1
    assert rows["2026-2030", "Peter Starý"]["votes_absent"] == 0


def test_person_listed_twice_in_one_vote_has_one_ballot(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "bsk"
    write_session(raw_dir, 1, "2022-2026", {"Mgr. Karol Haas": "ZA", "Haas Karol": "NEHLASOVAL"})
    process_jurisdiction("bsk", tmp_path / "raw", tmp_path / "processed")

    ballots = (tmp_path / "processed" / "bsk" / "councilor_votes.jsonl").read_text("utf-8")
    assert [json.loads(line)["status"] for line in ballots.splitlines()] == ["ZA"]


def test_complete_rosters_are_not_extended(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "bsk"
    for number, names in enumerate([["Jana Nová"], ["Peter Starý"], ["Jana Nová"]], start=1):
        write_session(raw_dir, number, "2022-2026", dict.fromkeys(names, "ZA"))

    process_jurisdiction("bsk", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "bsk")
    assert rows["2022-2026", "Jana Nová"]["total_votes"] == 2


def test_site_reports_when_the_data_was_collected_not_when_it_was_built(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "bsk"
    write_session(raw_dir, 1, "2022-2026", {"Jana Nová": "ZA"})
    collected = "2025-03-01T10:00:00+00:00"
    (raw_dir / "_state.json").write_text(json.dumps({"last_run_utc": collected}), encoding="utf-8")
    process_jurisdiction("bsk", tmp_path / "raw", tmp_path / "processed")
    index = build_site_data(tmp_path / "processed", tmp_path / "site")
    bsk = next(j for j in index["jurisdictions"] if j["slug"] == "bsk")
    assert bsk["summary"]["last_updated_utc"] == collected


def test_group_comes_from_the_term_of_the_vote(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "kosice"
    write_session(raw_dir, 1, "2022-2026", {"Jana Nová": "ZA"})
    write_session(raw_dir, 2, "2026-2030", {"Jana Nová": "ZA"})
    write_session(raw_dir, 3, "2018-2022", {"Nová Jana": "ZA"})
    (raw_dir / "councilors.json").write_text(
        json.dumps(
            {
                "councilors": [
                    {"full_name": "Jana Nová", "group": "Klub B", "term_id": "2026-2030"},
                    {"full_name": "Jana Nová", "group": "Klub A", "term_id": "2022-2026"},
                ]
            }
        ),
        encoding="utf-8",
    )
    process_jurisdiction("kosice", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "kosice")
    assert rows["2022-2026", "Jana Nová"]["group"] == "Klub A"
    assert rows["2026-2030", "Jana Nová"]["group"] == "Klub B"
    # A club of another term is not reported for a term without club data
    assert rows["2018-2022", "Jana Nová"]["group"] == UNKNOWN_GROUP


def test_districts_of_trnava_come_from_the_election_of_the_term(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "trnava"
    for number, term in enumerate(("2022-2026", "2026-2030"), start=1):
        write_session(raw_dir, number, term, {"Neštický Marek": "ZA"})
    entries = [
        {"full_name": "Marek Neštický", "group": "Volebný obvod č. 2: Trnava – západ", "term_id": t}
        for t in ("2022-2026", "2026-2030")
    ]
    (raw_dir / "councilors.json").write_text(json.dumps({"councilors": entries}), encoding="utf-8")
    process_jurisdiction("trnava", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "trnava")
    assert rows["2022-2026", "Marek Neštický"]["group"] == "Volebný obvod č. 3: Trnava – sever"
    assert rows["2026-2030", "Marek Neštický"]["group"] == "Volebný obvod č. 2: Trnava – západ"


def test_nobody_is_absent_before_the_oath(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "trnava"
    statuses = ["NEPRITOMNY", "NEHLASOVAL", "ZA", "NEPRITOMNY"]
    sessions = [
        ("2018-2022", "2022-06-01", 1, "NEPRITOMNY"),  # a councilor of the previous term
        ("2022-2026", "2022-11-28", 20, "NEPRITOMNY"),
        *(("2022-2026", "2022-12-13", n, st) for n, st in enumerate(statuses, start=1)),
    ]
    for number, (term, day, vote_number, status) in enumerate(sessions, start=1):
        vote = {
            "vote_id": f"v{number}",
            "vote_number": vote_number,
            "records": [
                {"councilor_name": "Fuzák Juraj", "status": status},
                {"councilor_name": "Nová Eva", "status": "NEPRITOMNY"},
            ],
        }
        write_session(raw_dir, number, term, {}, session_date=day, votes=[vote])

    process_jurisdiction("trnava", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "trnava")
    # Fuzák took the oath on 13 December 2022 after vote 2, and was absent once since then
    now = rows["2022-2026", "Juraj Fuzák"]
    assert (now["total_votes"], now["votes_for"], now["votes_absent"]) == (2, 1, 1)
    assert rows["2018-2022", "Juraj Fuzák"]["votes_absent"] == 1
    assert rows["2022-2026", "Eva Nová"]["votes_absent"] == 5


def test_vote_under_a_misspelled_name_replaces_the_derived_absence(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "presov"
    voters = {"Zuzana Tkáčková": "ZA", "Zuzana Tkáčová": "NEPRITOMNY"}
    write_session(raw_dir, 1, "2018-2022", voters)
    process_jurisdiction("presov", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "presov")
    assert list(rows) == [("2018-2022", "Zuzana Tkáčová")]
    assert rows["2018-2022", "Zuzana Tkáčová"]["votes_for"] == 1
    assert rows["2018-2022", "Zuzana Tkáčová"]["total_votes"] == 1


def shown_names(
    tmp_path: Path, slug: str, votes: list[list[str]], listed: tuple[str, ...] = (), **extra
) -> dict[str, set[str]]:
    """Process one session per list of names and return the shown names by key."""
    raw_dir = tmp_path / "raw" / slug
    for number, names in enumerate(votes, start=1):
        write_session(raw_dir, number, "2022-2026", dict.fromkeys(names, "ZA"), **extra)
    entries = [{"full_name": n, "group": None, "term_id": "2022-2026"} for n in listed]
    (raw_dir / "councilors.json").write_text(json.dumps({"councilors": entries}), encoding="utf-8")
    process_jurisdiction(slug, tmp_path / "raw", tmp_path / "processed")
    path = tmp_path / "processed" / slug / "councilor_votes.jsonl"
    shown: dict[str, set[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        shown.setdefault(row["councilor_key"], set()).add(row["councilor_name"])
    return shown


def test_a_person_has_one_name_without_degrees_in_all_votes(tmp_path: Path) -> None:
    votes = [
        [
            "Mgr. Lucia Gurbaľová",
            "dac. PhDr. Branislav Kováčik, PhD.",
            "PhD., LL. M. Mgr. Denis Cáder",
        ],
        ["Mgr. Lucia Gurbáľová", "doc. PhDr. Branislav Kováčik", "Mgr. Denis Cáder"],
        ["Mgr. Lucia Gurbáľová", "Mgr. Magdaléna Kováč Mergová"],
    ]
    assert shown_names(tmp_path, "ksk", votes) == {
        "gurbalova-lucia": {"Lucia Gurbáľová"},
        "branislav-kovacik": {"Branislav Kováčik"},
        "cader-denis": {"Denis Cáder"},
        "kovac-magdalena-mergova": {"Magdaléna Kováč Mergová"},
    }


def test_equally_frequent_spellings_prefer_diacritics(tmp_path: Path) -> None:
    votes = [["Peter Steinhubl"], ["Peter Steinhübl"]]
    assert shown_names(tmp_path, "ksk", votes) == {"peter-steinhubl": {"Peter Steinhübl"}}


def test_reports_sorted_by_surname_show_the_first_name_first(tmp_path: Path) -> None:
    # Prešov, 2015 to 2018. Who has no degree is turned like the others in the vote, and the
    # absence derived for the second session copies the name in the order of the first one.
    by_surname = ["Hudáč Juraj, Ing.", "Ďurišin, PhD. Martin, PhDr.", "Janko Vasiľ"]
    votes = [by_surname, ["Ing. Juraj Hudáč", "PhDr. Martin Ďurišin"], by_surname]
    assert shown_names(tmp_path, "presov", votes, absences_inferred=True) == {
        "hudac-juraj": {"Juraj Hudáč"},
        "durisin-martin": {"Martin Ďurišin"},
        "janko-vasil": {"Vasiľ Janko"},
    }


def test_councils_that_always_write_the_surname_first(tmp_path: Path) -> None:
    votes = [["Agócs Kőrösi Ildikó", "Viola Miklós"]]
    assert shown_names(tmp_path, "nsk", votes, listed=("Agócs Kőrösi Ildikó",)) == {
        "agocs-ildiko-korosi": {"Ildikó Agócs Kőrösi"},
        "miklos-viola": {"Miklós Viola"},
    }
    # The page of the councilors of Trnava has the first name first
    votes = [["Karol Peter", "Šarmír Juraj"]]
    assert shown_names(tmp_path, "trnava", votes, listed=("Peter Karol",)) == {
        "karol-peter": {"Peter Karol"},
        "juraj-sarmir": {"Juraj Šarmír"},
    }


def test_list_of_councilors_decides_the_spelling(tmp_path: Path) -> None:
    votes = [["Marek Kandrac"], ["Marek Kandrac"]]
    listed = ("Mgr. Marek Kandráč",)
    assert shown_names(tmp_path, "zsk", votes, listed) == {"kandrac-marek": {"Marek Kandráč"}}


def test_name_that_looks_like_a_degree_is_kept(tmp_path: Path) -> None:
    assert shown_names(tmp_path, "bbsk", [["Enikö Mag Fodor"]]) == {
        "eniko-fodor": {"Enikö Mag Fodor"}
    }


def test_changed_surname_does_not_split_a_person(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "zilina"
    write_session(raw_dir, 1, "2022-2026", {"Mgr. Jana Filipová": "ZA"})
    write_session(raw_dir, 2, "2022-2026", {"Mgr. Jana Barčák Filipová": "PROTI"})
    process_jurisdiction("zilina", tmp_path / "raw", tmp_path / "processed")
    rows = read_attendance(tmp_path / "processed", "zilina")
    assert list(rows) == [("2022-2026", "Jana Barčák Filipová")]
    assert rows["2022-2026", "Jana Barčák Filipová"]["total_votes"] == 2


def test_rebuild_removes_profiles_of_people_no_longer_in_the_data(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "bsk"
    site = tmp_path / "site"
    profiles = site / "bsk" / "terms" / "2022-2026" / "councilors"
    for names in (["Jana Nová", "MESTO PREŠOV"], ["Jana Nová"]):
        write_session(raw_dir, 1, "2022-2026", dict.fromkeys(names, "ZA"))
        process_jurisdiction("bsk", tmp_path / "raw", tmp_path / "processed")
        build_site_data(tmp_path / "processed", site)
    assert [p.name for p in profiles.iterdir()] == ["jana-nova.json"]
    assert (site / "bsk" / "terms" / "2022-2026" / "votes.json").exists()


def build_term(tmp_path: Path, votes: list[dict[str, str]]) -> Path:
    """Build a term with one vote on the first day of each month and return its folder."""
    for number, voters in enumerate(votes, start=1):
        write_session(tmp_path / "raw" / "bsk", number, "2022-2026", voters)
    process_jurisdiction("bsk", tmp_path / "raw", tmp_path / "processed")
    build_site_data(tmp_path / "processed", tmp_path / "site")
    return tmp_path / "site" / "bsk" / "terms" / "2022-2026"


def read_alignment(term: Path, key: str) -> dict:
    path = term / "councilors" / f"{key}.json"
    return json.loads(path.read_text(encoding="utf-8"))["alignment"]


def test_divided_votes_are_counted_the_same_way_for_the_list_and_the_profiles(
    tmp_path: Path,
) -> None:
    term = build_term(
        tmp_path,
        [
            {"Jana Nová": "PROTI", "Peter Starý": "ZDRZAL_SA"},  # nobody was for
            {"Jana Nová": "PROTI", "Peter Starý": "PROTI"},
            {"Jana Nová": "ZA", "Peter Starý": "ZA"},
            {"Jana Nová": "ZA", "Peter Starý": "PROTI"},
        ],
    )
    bundle = json.loads((term / "votes.json").read_text(encoding="utf-8"))
    assert {v["vote_id"] for v in bundle["votes"] if v["contested"]} == {"v1", "v4"}
    assert bundle["contested_votes_count"] == 2
    assert read_alignment(term, "jana-nova")["contested_votes_total"] == 2


def test_who_always_voted_the_same_is_not_among_those_who_vote_differently(tmp_path: Path) -> None:
    voters = {"Jana Nová": "ZA", "Eva Mladá": "ZA", "Peter Starý": "PROTI"}
    align = read_alignment(build_term(tmp_path, [voters]), "jana-nova")
    assert [p["councilor_name"] for p in align["allies"]] == ["Eva Mladá"]
    assert [p["councilor_name"] for p in align["opponents"]] == ["Peter Starý"]


def test_profile_of_a_councilor_who_never_voted_knows_about_divided_votes(tmp_path: Path) -> None:
    voters = {"Jana Nová": "ZA", "Peter Starý": "PROTI", "Eva Mladá": "NEPRITOMNY"}
    align = read_alignment(build_term(tmp_path, [voters]), "eva-mlada")
    assert (align["contested_votes_total"], align["compared_councilors"]) == (1, 0)


def test_range_of_the_last_180_days_starts_at_the_first_counted_session(tmp_path: Path) -> None:
    term = build_term(tmp_path, [{"Jana Nová": "ZA"}] * 9)
    window = json.loads((term / "overview_180d_abs0n.json").read_text(encoding="utf-8"))["window"]
    # 180 days before 1 September is 5 March
    assert (window["from_date"], window["to_date"]) == ("2025-04-01", "2025-09-01")


def run_site_js(tmp_path: Path, expression: str) -> object:
    """Evaluate an expression with the functions of site/assets/common.js as `site`."""
    module = tmp_path / "common.mjs"
    shutil.copy(Path(__file__).parents[1] / "site" / "assets" / "common.js", module)
    code = f"import * as site from {json.dumps(module.as_uri())};"
    code += f"console.log(JSON.stringify({expression}));"
    done = subprocess.run(
        ["node", "--input-type=module", "-e", code], check=True, capture_output=True, text=True
    )
    return json.loads(done.stdout)


@needs_node
def test_page_of_a_councilor_who_left_early_counts_the_same_180_days_as_the_list(
    tmp_path: Path,
) -> None:
    # Peter votes from January to June, the data of the term end on 1 September
    both = {"Jana Nová": "ZA", "Peter Starý": "ZA"}
    term = build_term(tmp_path, [both] * 6 + [{"Jana Nová": "ZA"}] * 3)
    overview, bundle, profile = (
        json.loads((term / name).read_text(encoding="utf-8"))
        for name in ("overview_180d_abs0n.json", "votes.json", "councilors/peter-stary.json")
    )
    votes = f"site.joinCouncilorVotes({json.dumps(bundle['votes'])}, "
    votes += f"{json.dumps(profile['vote_statuses'])})"
    window = json.dumps(overview["window"])
    page = run_site_js(tmp_path, f"site.votesInWindow({votes}, {window}).map(v => v.session_date)")
    assert page == ["2025-06-01", "2025-05-01", "2025-04-01"]
    listed = {c["councilor_key"]: c["total_votes"] for c in overview["councilors"]}
    assert listed["peter-stary"] == len(page)


@needs_node
def test_button_for_more_rows_agrees_with_the_number(tmp_path: Path) -> None:
    assert run_site_js(tmp_path, "[1, 2, 4, 5, 22].map(site.showMoreLabel)") == [
        "Zobraziť ďalšie (zostáva 1)",
        "Zobraziť ďalšie (zostávajú 2)",
        "Zobraziť ďalšie (zostávajú 4)",
        "Zobraziť ďalšie (zostáva 5)",
        "Zobraziť ďalšie (zostáva 22)",
    ]


def test_comparison_uses_the_newest_term_with_at_least_five_sessions(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw" / "bsk"

    def compared_term(new_sessions: int) -> str:
        for number in range(1, 6 + new_sessions):
            term = "2022-2026" if number <= 5 else "2026-2030"
            write_session(raw_dir, number, term, {"Jana Nová": "ZA"})
        process_jurisdiction("bsk", tmp_path / "raw", tmp_path / "processed")
        index = build_site_data(tmp_path / "processed", tmp_path / "site")
        return next(j for j in index["jurisdictions"] if j["slug"] == "bsk")["summary"][
            "compare_term_id"
        ]

    assert compared_term(new_sessions=4) == "2022-2026"
    assert compared_term(new_sessions=5) == "2026-2030"


def test_councils_are_ranked_over_the_newest_term_that_all_have_reached(tmp_path: Path) -> None:
    def build(new_sessions: dict[str, int]) -> tuple[str, dict[str, tuple[str, float]]]:
        for slug, count in new_sessions.items():
            for number in range(1, 6 + count):
                # Everybody votes in the old term, one of two is absent in the new one
                new = number > 5
                statuses = ["ZA", "NEPRITOMNY" if new else "ZA"]
                voters = dict(zip(["Jana Nová", "Peter Starý"], statuses))
                term = "2026-2030" if new else "2022-2026"
                write_session(tmp_path / "raw" / slug, number, term, voters)
            process_jurisdiction(slug, tmp_path / "raw", tmp_path / "processed")
        index = build_site_data(tmp_path / "processed", tmp_path / "site")
        summaries = {j["slug"]: j["summary"] for j in index["jurisdictions"] if j["has_data"]}
        return index["common_term_id"], {
            slug: (s["compare_term_id"], s["common_median_participation"])
            for slug, s in summaries.items()
        }

    assert build({"bsk": 5, "nitra": 4}) == (
        "2022-2026",
        {"bsk": ("2026-2030", 1.0), "nitra": ("2022-2026", 1.0)},
    )
    assert build({"bsk": 5, "nitra": 5}) == (
        "2026-2030",
        {"bsk": ("2026-2030", 0.5), "nitra": ("2026-2030", 0.5)},
    )
