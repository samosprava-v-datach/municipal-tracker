from __future__ import annotations

import logging
import re
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime

import httpx

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

PSK_API_BASE = "https://psk.sk/wp-json/psk/v1"
PSK_PORTAL_URL = "https://psk.sk/domov/samosprava/zpsk/hlasovanie-poslancov-z-psk/"

# Wrong dates in the API, by id_sitting. Session 15 took place on 26 August 2024 according to
# https://psk.sk/15-zasadnutie-zpsk-26082024/ and to later resolutions that cite its resolutions.
_DATE_CORRECTIONS = {"163": "2024-08-26"}

_TOTALS: dict[str, VoteStatus] = {
    "voters_aye": "ZA",
    "voters_no": "PROTI",
    "voters_abstained": "ZDRZAL_SA",
    "voters_not_voting": "NEHLASOVAL",
}

# The portal keeps an entry with this title, and even ballots, for a session without a quorum.
_NO_VOTE_RE = re.compile(r"neuskutočnilo\s+sa\s+žiadne\s+hlasovanie", re.I)
# The entry of such a session may have a usual title. On 24 July 2026 the council "nebolo
# uznášaniaschopné" and held 0 votes according to https://psk.sk/wp-json/psk/v1/dates/html
_NO_QUORUM_SESSIONS = {"2026-31"}

_VOTE_MAP: dict[str, tuple[VoteStatus, str]] = {
    "za": ("ZA", "Za"),
    "proti": ("PROTI", "Proti"),
    "zdržal(a) sa": ("ZDRZAL_SA", "Zdržal sa"),
    "zdržal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "zdrzal(a) sa": ("ZDRZAL_SA", "Zdržal sa"),
    "zdrzal sa": ("ZDRZAL_SA", "Zdržal sa"),
    "nehlasoval(a)": ("NEHLASOVAL", "Nehlasoval"),
    "nehlasoval": ("NEHLASOVAL", "Nehlasoval"),
    "neprítomný(á)": ("NEPRITOMNY", "Neprítomný"),
    "neprítomný": ("NEPRITOMNY", "Neprítomný"),
    "nepritomny(a)": ("NEPRITOMNY", "Neprítomný"),
    "nepritomny": ("NEPRITOMNY", "Neprítomný"),
}

_CLUB_LABELS: dict[str, str] = {
    "kl_kdh": "KDH",
    "kl_hlas": "HLAS-SD",
    "kl_smer": "SMER-SD",
    "kl_spolu": "SPOLU",
    "kl_neka": "Nezávislí kandidáti",
    "kl_nezar": "Nezaradení",
    "kl_nezas": "Nezaradení",
}


def normalize_psk_vote(raw: str | None) -> tuple[VoteStatus | None, str]:
    s = " ".join(str(raw or "").split())
    low = s.casefold()
    if low in _VOTE_MAP:
        return _VOTE_MAP[low]
    if "neprítomn" in low or "nepritomn" in low:
        return "NEPRITOMNY", "Neprítomný"
    if "nehlasov" in low:
        return "NEHLASOVAL", "Nehlasoval"
    if "zdržal" in low or "zdrzal" in low:
        return "ZDRZAL_SA", "Zdržal sa"
    if low.startswith("proti"):
        return "PROTI", "Proti"
    if low == "za":
        return "ZA", "Za"
    return None, s or "unknown"


def normalize_psk_club(raw: str | None) -> str | None:
    s = " ".join(str(raw or "").split())
    if not s or s.casefold().startswith("nezaraden"):
        return None
    low = s.casefold()
    if low in _CLUB_LABELS:
        return _CLUB_LABELS[low]
    if low.startswith("kl_"):
        return s[3:].strip() or None
    return s


def infer_psk_term(session_date: str | None) -> str:
    if not session_date:
        return "2022-2026"
    if session_date >= "2026-11-01":
        return "2026-2030"
    if session_date >= "2022-11-01":
        return "2022-2026"
    if session_date >= "2017-11-01":
        return "2017-2022"
    return "2013-2017"


def parse_psk_ballots(
    rows: list[dict[str, object]],
    *,
    session_id: str,
    jurisdiction_slug: str = "psk",
) -> tuple[list[RawVote], list[str]]:
    """Group flat /psk/v1/vote/html ballot rows into RawVote objects."""
    by_voting: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        vid = str(row.get("id_voting") or row.get("voting_number") or "")
        if vid:
            by_voting[vid].append(row)

    votes: list[RawVote] = []
    warnings: list[str] = []
    if session_id in _NO_QUORUM_SESSIONS:
        return votes, warnings

    def _sort_key(item: tuple[str, list[dict[str, object]]]) -> tuple[int, str]:
        first = item[1][0]
        try:
            vnum = int(str(first.get("voting_number") or 0))
        except ValueError:
            vnum = 0
        return (vnum, item[0])

    for vid_raw, vrows in sorted(by_voting.items(), key=_sort_key):
        first = vrows[0]
        try:
            vnum = int(str(first.get("voting_number") or 0))
        except ValueError:
            vnum = len(votes) + 1
        topic = " ".join(str(first.get("voting_topic_text") or "").split())
        comment = " ".join(str(first.get("voting_comment") or "").split())
        if comment and comment.casefold() not in topic.casefold():
            title = f"{topic} — {comment}" if topic else comment
        else:
            title = topic or f"Hlasovanie č. {vnum}"
        if _NO_VOTE_RE.search(title):
            continue

        vote_id = f"{jurisdiction_slug}-{session_id}-{vid_raw}"
        records: list[CouncilorVote] = []
        seen_names: set[str] = set()
        for r in vrows:
            name = " ".join(str(r.get("deputy") or "").split())
            if not name:
                fn = str(r.get("firstname") or "").strip()
                sn = str(r.get("surname") or "").strip()
                name = " ".join(p for p in (fn, sn) if p)
            if not name:
                continue
            nkey = name.casefold()
            if nkey in seen_names:
                continue
            seen_names.add(nkey)
            status, raw_label = normalize_psk_vote(
                str(r.get("vote")) if r.get("vote") is not None else None
            )
            if status is None:
                warnings.append(f"Vote {vote_id}: unrecognized vote '{raw_label}' for '{name}'")
                continue
            records.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw_label))

        if not records:
            continue

        printed = {s: int(str(first[k])) for k, s in _TOTALS.items() if first.get(k) is not None}
        counted = Counter(r.status for r in records)
        if any(counted[status] != total for status, total in printed.items()):
            read = {status: counted[status] for status in printed}
            warnings.append(f"Vote {vote_id}: names give {read}, the source prints {printed}")

        votes.append(
            RawVote(
                vote_id=vote_id,
                vote_number=vnum,
                title=title,
                result=None,
                source_url=PSK_PORTAL_URL,
                agenda_item=topic or None,
                material_url=None,
                records=records,
            )
        )

    return votes, warnings


class PskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Prešovského samosprávneho kraja (psk.sk WP REST API)."""

    parser_version = 4

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._sitting_meta: dict[str, dict[str, str]] = {}

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        out: list[CouncilorMeta] = []
        seen: set[tuple[str, str | None]] = set()
        for page in range(1, 20):
            resp = client.post(
                f"{PSK_API_BASE}/parliament-member/html",
                json={"page": page, "limit": 100},
            )
            if resp.status_code != 200:
                break
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                raw_name = " ".join(str(row.get("name") or "").split())
                # The portal tells apart repeated entries as "Mihaľ Patrik 2022"
                raw_name = re.sub(r"\s+\d{4}$", "", raw_name)
                if not raw_name:
                    continue
                # API returns "Surname Firstname"; flip if 2 words for display consistency
                parts = raw_name.split()
                display = f"{parts[1]} {parts[0]}" if len(parts) == 2 else raw_name
                tb = " ".join(str(row.get("title_before") or "").split())
                full_name = f"{tb} {display}".strip() if tb else display
                club = normalize_psk_club(str(row.get("parliamentary_club") or ""))
                pf = str(row.get("election_period_from") or "").strip()
                pt = str(row.get("election_period_to") or "").strip()
                term_id = f"{pf}-{pt}" if pf and pt else None
                key = (display.casefold(), term_id)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    CouncilorMeta(
                        councilor_id=str(row.get("id") or full_name),
                        full_name=full_name,
                        group=club,
                        email=str(row.get("email") or "").strip() or None,
                        term_id=term_id,
                        source_url=str(row.get("url") or "").strip() or None,
                    )
                )
            if len(rows) < 100:
                break
        return out

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        stubs: list[SessionStub] = []
        seen: set[str] = set()
        self._sitting_meta.clear()

        for year in range(datetime.now(UTC).year, 2021, -1):
            resp = client.post(
                f"{PSK_API_BASE}/sitting/html",
                json={"page": 1, "limit": 100, "year": str(year)},
            )
            resp.raise_for_status()
            payload = resp.json()
            for row in payload.get("sittings") or []:
                sdate = str(row.get("sitting_date") or "")[:10] or None
                if sdate and sdate < "2022-11-01":
                    continue
                n_sitting = str(row.get("n_sitting") or "").strip()
                yr = str(row.get("year") or year).strip()
                id_sitting = str(row.get("id_sitting") or row.get("id") or "").strip()
                if not n_sitting or not id_sitting:
                    continue
                sdate = _DATE_CORRECTIONS.get(id_sitting, sdate)
                sid = f"{yr}-{n_sitting}"
                if sid in seen:
                    continue
                seen.add(sid)
                label = str(row.get("sitting_label") or f"{n_sitting}/{yr}")
                title = f"{n_sitting}. zasadnutie Zastupiteľstva PSK ({label})"
                self._sitting_meta[sid] = {
                    "n_sitting": n_sitting,
                    "year": yr,
                    "voting_count": str(row.get("voting_count") or 0),
                    "term_id": infer_psk_term(sdate),
                }
                stubs.append(
                    SessionStub(
                        session_id=sid,
                        title=title,
                        session_date=sdate,
                        source_url=PSK_PORTAL_URL,
                    )
                )

        return sorted(stubs, key=lambda s: (s.session_date or "", s.session_id), reverse=True)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._sitting_meta.get(stub.session_id, {})
        n_sitting = meta.get("n_sitting") or stub.session_id.split("-")[-1]
        year = meta.get("year") or stub.session_id.split("-")[0]
        term_id = meta.get("term_id") or infer_psk_term(stub.session_date)

        all_rows: list[dict[str, object]] = []
        page = 1
        while True:
            resp: httpx.Response | None = None
            for attempt in range(4):
                time.sleep(0.4 if attempt == 0 else 2.0 * (attempt + 1))
                resp = client.post(
                    f"{PSK_API_BASE}/vote/html",
                    json={"page": page, "limit": 5000, "sitting": n_sitting, "year": year},
                )
                if resp.status_code not in (403, 429, 502, 503):
                    break
            assert resp is not None
            resp.raise_for_status()
            payload = resp.json()
            batch = payload.get("votes") or []
            if not batch:
                break
            all_rows.extend(batch)
            total = int(payload.get("total") or len(all_rows))
            if len(all_rows) >= total:
                break
            page += 1

        votes, warnings = parse_psk_ballots(
            all_rows,
            session_id=stub.session_id,
            jurisdiction_slug=self.jurisdiction.slug,
        )
        listed = int(meta.get("voting_count") or 0)
        if listed > len(votes):
            warnings.append(
                f"Session {stub.session_id}: {listed} votes listed, only {len(votes)} with names"
            )

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=n_sitting,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=None,
            resolutions_url=None,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
        )
