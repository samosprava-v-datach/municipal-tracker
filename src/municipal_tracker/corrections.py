"""Values that a person or an agent corrected by reading the official records.

`corrections.json` maps a council and a session to its corrections. Each says why, with the source.
A correction has fields of the session, or `votes`: the end of the vote_id, or "*" for all votes,
mapped to fields of the vote, to `replace_in_title` and to `ballots` by name.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

from .processing import name_token_key

PATH = Path(__file__).with_suffix(".json")
RAW_STATUS = "Opravené podľa zápisu"


@cache
def _load() -> dict[str, dict[str, list[dict]]]:
    return json.loads(PATH.read_text(encoding="utf-8"))


def _set(target: dict, values: dict) -> None:
    if unknown := values.keys() - target.keys():
        raise ValueError(f"Unknown fields in {PATH.name}: {sorted(unknown)}")
    target.update(values)


def _correct_vote(vote: dict, change: dict) -> None:
    fields = dict(change)
    ballots = fields.pop("ballots", {})
    if replaced := fields.pop("replace_in_title", None):
        # Not found when the scraper reads the title right by now
        vote["title"] = vote["title"].replace(*replaced)
    _set(vote, fields)
    for name, status in ballots.items():
        record = {"councilor_name": name, "status": status, "raw_status": RAW_STATUS}
        key = name_token_key(name)
        others = [r for r in vote["records"] if name_token_key(r["councilor_name"]) != key]
        vote["records"] = [*others, record]


def apply_corrections(slug: str, session: dict) -> dict:
    """Correct a collected session in place and return it."""
    prefix = f"{slug}-{session['session_id']}-"
    votes = {v["vote_id"].removeprefix(prefix): v for v in session["votes"]}
    for correction in _load().get(slug, {}).get(session["session_id"], []):
        fields = {k: v for k, v in correction.items() if k not in ("why", "source", "votes")}
        _set(session, fields)
        for key, change in correction.get("votes", {}).items():
            if key != "*" and key not in votes:
                raise ValueError(f"{PATH.name}: {slug} {session['session_id']} has no vote {key}")
            for vote in votes.values() if key == "*" else [votes[key]]:
                _correct_vote(vote, change)
    return session
