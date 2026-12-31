from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

BSK_HOST = "https://zastupitelstvo.bratislavskykraj.sk"
PERIODS_API = f"{BSK_HOST}/wp-json/bsk/v1/open-data/volebne-obdobia"
EXPORT_BASE = f"{BSK_HOST}/otvorene-data/export"

_VOTE_VALUE_MAP: dict[str, tuple[VoteStatus, str]] = {
    "aye": ("ZA", "Za"),
    "no": ("PROTI", "Proti"),
    "abstained": ("ZDRZAL_SA", "Zdržal sa"),
    "not_voting": ("NEHLASOVAL", "Nehlasoval"),
    "missing": ("NEPRITOMNY", "Neprítomný"),
}
# For councilors without a ballot when the record tells neither who was absent nor who did not vote
_UNCLEAR: tuple[VoteStatus, str] = (
    "NEHLASOVAL",
    "Nehlasoval alebo neprítomný (záznam to nerozlišuje)",
)

# What the minutes say about councilors without a ballot in the online sessions of 2020 and 2021,
# whose record names only those who voted: (term, session) -> ballot value -> name -> vote numbers.
# "unclear" is for people whom the printed totals make absent although the minutes contradict it.
_STATED_IN_MINUTES: dict[tuple[str, str], dict[str, dict[str, range | tuple[int, ...]]]] = {
    # https://zastupitelstvo.bratislavskykraj.sk/d/782CFBD2063D532E/
    ("2017-2022", "21"): {
        # Spoke during or right after the vote about trouble with the system
        "not_voting": {
            "Juraj Pátek": (4,),
            "Ing. Martin Chren": (2,),
            "Marian Greksa": (3,),
        },
    },
    # https://zastupitelstvo.bratislavskykraj.sk/d/314D2A7695C4CA82/
    ("2017-2022", "22"): {
        "missing": {
            "Juraj Pátek": range(1, 18),
            "Zuzana Rattajová": range(1, 18),
            # Excused until she joins; the totals show that she was still absent in vote 6
            "Katarína Augustinič": range(1, 7),
        },
        # The chair saw him on the screen most of the time, he said he was too slow for the votes
        "unclear": {"Dušan Pekár": (5, 6, 16)},
    },
    # https://zastupitelstvo.bratislavskykraj.sk/d/FBB20B5D048C2DED/
    ("2017-2022", "23"): {
        "missing": {"JUDr. Štefan Gašparovič": range(1, 29)},
        # Spoke during the vote, because the system did not take their ballots
        "not_voting": {
            "Ivan Patoprstý": (1, 2, 3),
            "Mgr. Oliver Solga": (1, 2),
            "Ing. Zuzana Schwartzová": (2, 3),
            "Juraj Pátek": (2, 3),
            "Lýdia Ovečková": (2,),
            "Peter Buzáš": (3,),
        },
    },
    # https://zastupitelstvo.bratislavskykraj.sk/d/13679B5F43486D9F/
    ("2017-2022", "24"): {
        # Excused until she joins, which she did before vote 5
        "missing": {"Jana Hrehorová": range(1, 5)},
        # Asked during the vote why the system did not take his ballot
        "not_voting": {"Juraj Pátek": (6,)},
    },
}

_RESULT_MAP: dict[str, str] = {
    "accepted": "PRIJATE",
    "approved": "PRIJATE",
    "passed": "PRIJATE",
    "rejected": "NEPRIJATE",
    "failed": "NEPRIJATE",
}


def normalize_bsk_vote_value(value: str | None) -> tuple[VoteStatus | None, str]:
    key = str(value or "").strip().casefold()
    if key in _VOTE_VALUE_MAP:
        return _VOTE_VALUE_MAP[key]
    return None, str(value or "unknown")


def _session_id_from_url(identifier: str, fallback: str) -> str:
    path = urlparse(identifier).path.strip("/")
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", path).strip("-")
    return slug or fallback


def _is_council_meeting(meeting: dict[str, object]) -> bool:
    """Tell the main regional council from its committees and commissions."""
    body_type = str(meeting.get("body_type") or "").casefold()
    body_name = str(meeting.get("body_name") or "").casefold()
    return (
        body_type in {"", "council", "assembly", "zastupitelstvo"}
        or "zastupiteľstvo" in body_name
        or "zastupitelstvo" in body_name
    )


def _ballot_names(ballots: list[dict[str, object]]) -> list[str]:
    names = (" ".join(str(b.get("person_name") or "").split()) for b in ballots)
    return [name for name in names if name]


def _roster_around(date: str, full_rosters: list[tuple[str, list[str]]]) -> list[str]:
    """Return the councilors of a session, or nothing when they changed around it.

    `full_rosters` holds the date and the names of every vote that lists all councilors, by date.
    """
    before = [names for d, names in full_rosters if d < date]
    after = [names for d, names in full_rosters if d > date]
    if before and after and set(before[-1]) == set(after[0]):
        return before[-1]
    return []


def _missing_ballots(
    vote: dict[str, object],
    named: set[str],
    roster: list[str],
    stated: dict[str, str],
) -> list[CouncilorVote]:
    """Return a record for every councilor of the roster whom the vote does not name.

    `stated` holds what the minutes say about some of them. For the others the printed totals
    decide, but only when they leave a single possibility.
    """
    rest = [name for name in roster if name not in named]
    known = {name: stated[name] for name in rest if name in stated}
    values = list(known.values())

    present, absent, not_voting = (
        int(vote.get(key) or 0) for key in ("present_count", "missing_count", "not_voting_count")
    )
    others = _UNCLEAR
    # Some votes print 0 present although dozens voted
    if present == len(named) + not_voting and present + absent == len(roster):
        if not_voting <= values.count("not_voting"):
            others = _VOTE_VALUE_MAP["missing"]
        elif absent <= values.count("missing"):
            others = _VOTE_VALUE_MAP["not_voting"]

    out = []
    for name in rest:
        status, raw = _VOTE_VALUE_MAP.get(known[name], _UNCLEAR) if name in known else others
        out.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw))
    return out


def parse_bsk_councilors(rows: list[dict[str, object]], *, period: str) -> list[CouncilorMeta]:
    """Convert BSK open-data poslanci.json rows into unified CouncilorMeta objects."""
    out: list[CouncilorMeta] = []
    for row in rows:
        name = " ".join(str(row.get("name") or "").split())
        if not name:
            continue
        district = " ".join(str(row.get("electoral_district") or "").split()) or None
        cid = str(row.get("identifier") or name)
        out.append(
            CouncilorMeta(
                councilor_id=cid,
                full_name=name,
                group=district,
                email=None,
                term_id=period,
                source_url=str(row.get("profile_url") or "") or None,
            )
        )
    return out


def build_bsk_sessions_for_period(
    *,
    period: str,
    meetings: list[dict[str, object]],
    program: list[dict[str, object]],
    documents: list[dict[str, object]],
    votes: list[dict[str, object]],
    ballots: list[dict[str, object]],
    jurisdiction_slug: str = "bsk",
    fetched_at_utc: str | None = None,
) -> dict[str, tuple[SessionStub, RawSession]]:
    """Join BSK open-data JSON tables for one electoral period into unified RawSessions."""
    ts = fetched_at_utc or datetime.now(UTC).isoformat()

    # Agenda item lookup: identifier -> "Bod <num>: <title>"
    agenda_titles: dict[str, str] = {}
    for item in program:
        aid = str(item.get("identifier") or "")
        if not aid:
            continue
        num = str(item.get("item_number") or "").strip()
        title = " ".join(str(item.get("title") or "").split())
        agenda_titles[aid] = f"Bod {num}: {title}" if num and title else (title or num)

    # Document lookup: minutes by meeting, main_material by agenda_item
    minutes_by_meeting: dict[str, str] = {}
    material_by_agenda: dict[str, str] = {}
    for doc in documents:
        dtype = str(doc.get("document_type") or "").casefold()
        otype = str(doc.get("owner_type") or "").casefold()
        oid = str(doc.get("owner_identifier") or "")
        url = str(doc.get("url") or "")
        if not oid or not url:
            continue
        if dtype == "minutes" and otype == "meeting" and oid not in minutes_by_meeting:
            # The record of the election commission has the same type as the minutes
            if "volebnej komisie" not in str(doc.get("title") or "").casefold():
                minutes_by_meeting[oid] = url
        elif dtype == "main_material" and otype == "agenda_item" and oid not in material_by_agenda:
            material_by_agenda[oid] = url

    # Ballots grouped by vote_identifier
    ballots_by_vote: dict[str, list[dict[str, object]]] = defaultdict(list)
    for b in ballots:
        vid = str(b.get("vote_identifier") or "")
        if vid:
            ballots_by_vote[vid].append(b)

    # Votes grouped by meeting_identifier
    votes_by_meeting: dict[str, list[dict[str, object]]] = defaultdict(list)
    for v in votes:
        mid = str(v.get("meeting_identifier") or "")
        if mid:
            votes_by_meeting[mid].append(v)

    # Every council vote that names all councilors, by date
    full_rosters: list[tuple[str, list[str]]] = []
    for m in meetings:
        if not _is_council_meeting(m):
            continue
        for v in votes_by_meeting.get(str(m.get("identifier") or m.get("url") or ""), []):
            names = _ballot_names(ballots_by_vote.get(str(v.get("identifier") or ""), []))
            if len(names) == v.get("deputies_total"):
                full_rosters.append((str(m.get("date") or "")[:10], names))
    full_rosters.sort(key=lambda r: r[0])

    assembled: dict[str, tuple[SessionStub, RawSession]] = {}
    for idx_m, m in enumerate(meetings, start=1):
        if not _is_council_meeting(m):
            continue

        mid = str(m.get("identifier") or m.get("url") or "")
        if not mid:
            continue
        url = str(m.get("url") or mid)
        session_id = _session_id_from_url(url, f"{period}-{idx_m}")
        title = " ".join(str(m.get("title") or "").split())
        sdate = str(m.get("date") or "")[:10] or None
        snum = str(m.get("number") or "").strip() or None
        video_url = str(m.get("video_url") or "").strip() or None

        raw_votes: list[RawVote] = []
        warnings: list[str] = []
        roster = _roster_around(sdate or "", full_rosters)
        stated = _STATED_IN_MINUTES.get((period, snum or ""), {})
        unclear_ballots = 0
        meeting_votes = votes_by_meeting.get(mid, [])
        for v_idx, v in enumerate(meeting_votes, start=1):
            vid_urn = str(v.get("identifier") or "")
            vid_tail = vid_urn.rsplit(":", 1)[-1] if ":" in vid_urn else str(v_idx)
            vote_id = f"{jurisdiction_slug}-{period}-{vid_tail}"
            vtitle = " ".join(str(v.get("title") or "").split()) or f"Hlasovanie #{v_idx}"

            aid = str(v.get("agenda_item_identifier") or "")
            agenda_item = agenda_titles.get(aid)
            material_url = material_by_agenda.get(aid)

            records: list[CouncilorVote] = []
            ballots_of_vote = ballots_by_vote.get(vid_urn, [])
            for b in ballots_of_vote:
                pname = " ".join(str(b.get("person_name") or "").split())
                if not pname:
                    continue
                st, raw_label = normalize_bsk_vote_value(
                    str(b.get("vote_value")) if b.get("vote_value") is not None else None
                )
                if st is None:
                    warnings.append(
                        f"Vote {vote_id}: unknown vote_value '{raw_label}' for '{pname}'"
                    )
                    continue
                records.append(CouncilorVote(councilor_name=pname, status=st, raw_status=raw_label))

            if not records:
                continue

            named = set(_ballot_names(ballots_of_vote))
            if len(named) < int(v.get("deputies_total") or 0):
                if named <= set(roster):
                    stated_now = {
                        name: value
                        for value, people in stated.items()
                        for name, numbers in people.items()
                        if v_idx in numbers
                    }
                    added = _missing_ballots(v, named, roster, stated_now)
                    unclear_ballots += sum(r.raw_status == _UNCLEAR[1] for r in added)
                    records.extend(added)
                else:
                    warnings.append(
                        f"Vote {vote_id}: names {len(named)} of {v['deputies_total']} councilors"
                    )

            res_raw = str(v.get("result") or "").strip().casefold()
            result = _RESULT_MAP.get(res_raw)
            vote_source = aid if aid.startswith("http") else url

            raw_votes.append(
                RawVote(
                    vote_id=vote_id,
                    vote_number=v_idx,
                    title=vtitle,
                    result=result,
                    source_url=vote_source,
                    agenda_item=agenda_item,
                    material_url=material_url,
                    records=records,
                )
            )

        if unclear_ballots:
            warnings.append(
                f"{unclear_ballots} ballots: the source does not tell whether the councilor was "
                "absent or did not vote"
            )

        stub = SessionStub(
            session_id=session_id,
            title=title,
            session_date=sdate,
            source_url=url,
        )
        raw_session = RawSession(
            jurisdiction_slug=jurisdiction_slug,
            session_id=session_id,
            term_id=period,
            session_number=snum,
            session_date=sdate,
            title=title,
            source_url=url,
            minutes_url=minutes_by_meeting.get(mid),
            resolutions_url=None,
            video_url=video_url,
            fetched_at_utc=ts,
            votes=raw_votes,
            warnings=warnings,
        )
        assembled[session_id] = (stub, raw_session)

    return assembled


class BskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Bratislavského samosprávneho kraja (CC BY 4.0 Open Data)."""

    parser_version = 3

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._sessions_cache: dict[str, RawSession] = {}

    def _fetch_periods(self, client: httpx.Client) -> list[str]:
        resp = client.get(PERIODS_API)
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        return [str(r["slug"]) for r in rows if r.get("slug")]

    def _fetch_export(self, client: httpx.Client, period: str, dataset: str) -> list[dict]:
        resp = client.get(f"{EXPORT_BASE}/{period}/{dataset}.json")
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        payload = resp.json()
        return list(payload.get("data") or [])

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        periods = self._fetch_periods(client)
        seen: set[tuple[str, str]] = set()
        councilors: list[CouncilorMeta] = []
        for period in periods:
            rows = self._fetch_export(client, period, "poslanci")
            for c in parse_bsk_councilors(rows, period=period):
                key = (c.full_name.casefold(), period)
                if key in seen:
                    continue
                seen.add(key)
                councilors.append(c)
        return councilors

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        periods = self._fetch_periods(client)
        stubs: list[SessionStub] = []
        self._sessions_cache.clear()

        for period in periods:
            meetings = self._fetch_export(client, period, "zasadnutia")
            if not meetings:
                continue
            program = self._fetch_export(client, period, "program")
            documents = self._fetch_export(client, period, "dokumenty")
            votes = self._fetch_export(client, period, "hlasovania")
            ballots = self._fetch_export(client, period, "hlasy-poslancov")

            built = build_bsk_sessions_for_period(
                period=period,
                meetings=meetings,
                program=program,
                documents=documents,
                votes=votes,
                ballots=ballots,
                jurisdiction_slug=self.jurisdiction.slug,
            )
            for sid, (stub, raw_session) in built.items():
                self._sessions_cache[sid] = raw_session
                stubs.append(stub)

        return sorted(
            stubs,
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        if stub.session_id not in self._sessions_cache:
            raise KeyError(f"BSK session '{stub.session_id}' missing from preloaded export cache")
        return self._sessions_cache[stub.session_id]
