from __future__ import annotations

import json
from pathlib import Path

import pytest

from municipal_tracker import collection, corrections
from municipal_tracker.models import CouncilorMeta, CouncilorVote, RawSession, RawVote
from municipal_tracker.registry import get_jurisdiction
from municipal_tracker.scrapers.base import BaseScraper, SessionStub


class FakeScraper(BaseScraper):
    councilors: list[CouncilorMeta] = []

    def fetch_councilors(self, client):
        return self.councilors

    def discover_sessions(self, client):
        return [SessionStub("1", "1. zasadnutie", "2025-01-01", "https://example.test/1")]

    def fetch_session(self, client, stub):
        vote = RawVote("v1", 1, "Rozpočet", None, "u", records=[CouncilorVote("A B", "ZA", "Za")])
        return RawSession("nitra", "1", "2022-2026", "1", "2025-01-01", "t", "u", votes=[vote])


def collect(tmp_path: Path, *, version: int = 1, councilors: tuple[CouncilorMeta, ...] = ()):
    scraper = FakeScraper(get_jurisdiction("nitra"), tmp_path)
    scraper.parser_version = version
    scraper.councilors = list(councilors)
    return scraper.collect()


def test_cached_sessions_are_refetched_after_a_parser_change(tmp_path: Path) -> None:
    assert collect(tmp_path)["fetched"] == 1
    assert collect(tmp_path)["skipped_cached"] == 1
    assert collect(tmp_path, version=2)["fetched"] == 1
    assert collect(tmp_path, version=2)["skipped_cached"] == 1


def test_councilors_from_earlier_runs_and_terms_are_kept(tmp_path: Path) -> None:
    def meta(name: str, group: str, term: str) -> CouncilorMeta:
        return CouncilorMeta(name, name, group=group, term_id=term)

    collect(
        tmp_path,
        councilors=(meta("Jana Nová", "A", "2022-2026"), meta("Peter Starý", "A", "2022-2026")),
    )
    collect(
        tmp_path,
        councilors=(
            meta("Jana Nová", "B", "2026-2030"),
            meta("Mgr. Peter Starý", "C", "2022-2026"),
        ),
    )
    saved = json.loads((tmp_path / "nitra" / "councilors.json").read_text(encoding="utf-8"))
    assert {(c["full_name"], c["term_id"], c["group"]) for c in saved["councilors"]} == {
        ("Jana Nová", "2022-2026", "A"),
        ("Jana Nová", "2026-2030", "B"),
        ("Mgr. Peter Starý", "2022-2026", "C"),
    }


def test_portal_that_suddenly_lists_no_sessions_keeps_its_last_update_time(tmp_path: Path) -> None:
    class EmptyScraper(FakeScraper):
        def discover_sessions(self, client):
            return []

    collect(tmp_path)
    state = tmp_path / "nitra" / "_state.json"
    before = state.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="no sessions"):
        EmptyScraper(get_jurisdiction("nitra"), tmp_path).collect()
    assert state.read_text(encoding="utf-8") == before


def test_failing_portal_does_not_stop_the_others_or_lose_data(tmp_path: Path, monkeypatch) -> None:
    class BlockedScraper(FakeScraper):
        def discover_sessions(self, client):
            raise ConnectionError("403 Forbidden")

    def create(slug: str, raw_dir: Path) -> BaseScraper:
        scraper = BlockedScraper if slug == blocked else FakeScraper
        return scraper(get_jurisdiction(slug), raw_dir)

    monkeypatch.setattr(collection, "create_scraper", create)
    slugs = ["bratislava", "nitra"]
    blocked = None
    assert collection.collect_jurisdictions(slugs, tmp_path) == []
    blocked = "bratislava"
    (tmp_path / "nitra" / "sessions" / "1.json").unlink()
    assert collection.collect_jurisdictions(slugs, tmp_path) == ["bratislava"]
    assert (tmp_path / "bratislava" / "sessions" / "1.json").exists()
    assert (tmp_path / "nitra" / "sessions" / "1.json").exists()


def test_corrections_change_ballots_and_titles_of_a_collected_session(monkeypatch) -> None:
    def vote(tail: str) -> dict:
        record = {"councilor_name": "Ing. Ján Malý", "status": "NEPRITOMNY", "raw_status": "x"}
        return {"vote_id": f"nitra-1-{tail}", "title": "štátny d ik", "records": [record]}

    def corrected(**correction) -> dict:
        rules = {"nitra": {"1": [{"why": "", "source": [], **correction}]}}
        monkeypatch.setattr(corrections, "_load", lambda: rules)
        session = {"session_id": "1", "title": "t", "votes": [vote("1-1"), vote("2-2")]}
        return corrections.apply_corrections("nitra", session)

    everywhere = corrected(title="T", votes={"*": {"ballots": {"Eva Nová": "ZA"}}})
    assert everywhere["title"] == "T"
    assert [len(v["records"]) for v in everywhere["votes"]] == [2, 2]

    change = {"ballots": {"Ján Malý": "ZA"}, "replace_in_title": ["d ik", "podnik"]}
    first, second = corrected(votes={"2-2": change})["votes"]
    assert (first["title"], first["records"][0]["status"]) == ("štátny d ik", "NEPRITOMNY")
    assert second["title"] == "štátny podnik"
    assert [r["status"] for r in second["records"]] == ["ZA"]

    with pytest.raises(ValueError, match="no vote 3-3"):
        corrected(votes={"3-3": {"title": "x"}})
