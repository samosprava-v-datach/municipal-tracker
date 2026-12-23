from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

ARCGIS_ORG_BASE = "https://services-eu1.arcgis.com/qrtO0RIRViAdEN4F/arcgis/rest/services"
PORTAL_URL = "https://opendata.kosice.sk/"

# Official Open Data Kosice FeatureServer tables per electoral term, with the name
# of the column that holds the councilor's club
KOSICE_TERM_SERVICES: list[tuple[str, str, str]] = [
    ("2026-2030", "hlasovanie_2026_2030", "poslanec_klub"),
    ("2022-2026", "hlasovanie_2022_2026", "poslanec_klub"),
    (
        "2018-2022",
        "Hlasovanie_poslancov_MZ_-_volebné_obdobie_2018_-_2022",
        "poslanecky_klub",
    ),
]

_DATE_DOT_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")

_STATUS_MAP: dict[str, VoteStatus] = {
    "za": "ZA",
    "proti": "PROTI",
    "zdržal sa": "ZDRZAL_SA",
    "zdrzal sa": "ZDRZAL_SA",
    "nehlasoval": "NEHLASOVAL",
    "neprítomný": "NEPRITOMNY",
    "nepritomny": "NEPRITOMNY",
}


def parse_ke_date(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and value > 10_000_000_000:
        # ArcGIS epoch milliseconds of midnight in Slovakia, which is 22:00 or 23:00 UTC
        # of the previous day
        moment = datetime.fromtimestamp(value / 1000.0, tz=UTC) + timedelta(hours=2)
        return moment.date().isoformat()
    s = str(value).strip()
    m = _DATE_DOT_RE.search(s)
    if m:
        d, mo, y = (int(g) for g in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    return m_iso.group(1) if m_iso else None


def normalize_ke_status(value: object) -> tuple[VoteStatus | None, str]:
    raw = str(value or "").strip()
    if not raw:
        return None, ""
    return _STATUS_MAP.get(raw.casefold()), raw


def build_kosice_sessions_for_term(
    *,
    term_id: str,
    rows: list[dict[str, object]],
    jurisdiction_slug: str = "kosice",
    fetched_at_utc: str | None = None,
) -> tuple[dict[str, tuple[SessionStub, RawSession]], list[CouncilorMeta]]:
    """Group flat ArcGIS ballot rows into unified RawSessions and CouncilorMeta."""
    ts = fetched_at_utc or datetime.now(UTC).isoformat()

    councilors_by_name: dict[str, CouncilorMeta] = {}
    sessions_grouped: dict[str, dict[str, object]] = {}

    for row in rows:
        first = str(row.get("poslanec_meno") or "")
        last = str(row.get("poslanec_priezvisko") or "")
        full_name = " ".join(f"{first} {last}".split())
        if not full_name:
            continue

        club = " ".join(str(row.get("poslanec_klub") or "").split()) or None
        if full_name not in councilors_by_name or (
            club and not councilors_by_name[full_name].group
        ):
            cid = re.sub(r"[^a-z0-9]+", "-", full_name.casefold()).strip("-")
            councilors_by_name[full_name] = CouncilorMeta(
                councilor_id=cid,
                full_name=full_name,
                group=club,
                email=None,
                term_id=term_id,
                source_url=PORTAL_URL,
            )

        snum = str(row.get("zasadnutie_cislo") or "").strip() or "0"
        sname = " ".join(str(row.get("zasadnutie_nazov") or "").split())
        sdate = parse_ke_date(row.get("hlasovanie_datum"))
        session_id = f"{term_id}-z{snum}"

        s_entry = sessions_grouped.get(session_id)
        if s_entry is None:
            title = (
                f"{snum}. zasadnutie MsZ Košice — {sname}"
                if sname and not sname.startswith(f"{snum}.")
                else (sname or f"{snum}. zasadnutie MsZ Košice")
            )
            s_entry = {
                "session_id": session_id,
                "session_number": snum if snum != "0" else None,
                "session_date": sdate,
                "title": title,
                "votes": defaultdict(
                    lambda: {
                        "vote_number": 0,
                        "title": "",
                        "agenda_item": None,
                        "records": [],
                    }
                ),
            }
            sessions_grouped[session_id] = s_entry
        elif sdate and (not s_entry["session_date"] or sdate > str(s_entry["session_date"])):
            s_entry["session_date"] = sdate

        vnum_raw = str(row.get("hlasovanie_cislo") or "").strip()
        vnum = int(vnum_raw) if vnum_raw.isdigit() else 0
        bod_num = str(row.get("bod_cislo") or "").strip()
        bod_name = " ".join(str(row.get("bod_nazov") or "").split())
        agenda_item = (
            f"Bod {bod_num} {bod_name}".strip() if bod_num and bod_name else (bod_name or None)
        )
        pozn = " ".join(str(row.get("hlasovanie_poznamka") or "").split())
        kat = " ".join(str(row.get("hlasovanie_kategoria") or "").split())
        vtitle = pozn or kat or f"Hlasovanie č. {vnum or vnum_raw}"

        vkey = f"{vnum_raw}|{bod_num}|{vtitle[:60]}"
        v_entry = s_entry["votes"][vkey]
        v_entry["vote_number"] = vnum
        v_entry["title"] = vtitle
        if agenda_item and not v_entry["agenda_item"]:
            v_entry["agenda_item"] = agenda_item

        status, raw_st = normalize_ke_status(row.get("poslanec_hlasoval"))
        if status is None:
            continue
        v_entry["records"].append(
            CouncilorVote(
                councilor_name=full_name,
                status=status,
                raw_status=raw_st,
            )
        )

    assembled: dict[str, tuple[SessionStub, RawSession]] = {}
    for sid, s_entry in sessions_grouped.items():
        raw_votes: list[RawVote] = []
        ordered_votes = sorted(
            s_entry["votes"].values(),
            key=lambda x: int(x["vote_number"]),
        )
        for idx, v_entry in enumerate(ordered_votes, start=1):
            records = v_entry["records"]
            if not records:
                continue
            vnum = int(v_entry["vote_number"]) or idx
            vote_id = f"{jurisdiction_slug}-{sid}-{vnum}-{idx}"
            raw_votes.append(
                RawVote(
                    vote_id=vote_id,
                    vote_number=vnum,
                    title=str(v_entry["title"]),
                    result=None,
                    source_url=PORTAL_URL,
                    agenda_item=v_entry["agenda_item"],
                    material_url=None,
                    records=records,
                )
            )

        stub = SessionStub(
            session_id=sid,
            title=str(s_entry["title"]),
            session_date=s_entry["session_date"],
            source_url=PORTAL_URL,
        )
        raw_session = RawSession(
            jurisdiction_slug=jurisdiction_slug,
            session_id=sid,
            term_id=term_id,
            session_number=s_entry["session_number"],
            session_date=s_entry["session_date"],
            title=str(s_entry["title"]),
            source_url=PORTAL_URL,
            minutes_url=None,
            resolutions_url=None,
            video_url=None,
            fetched_at_utc=ts,
            votes=raw_votes,
            warnings=[],
        )
        assembled[sid] = (stub, raw_session)

    return assembled, list(councilors_by_name.values())


class KosiceScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Košiciach (Open Data Košice ArcGIS FeatureServer)."""

    def __init__(self, *args, page_size: int = 2000, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.page_size = page_size
        self._sessions_cache: dict[str, RawSession] = {}
        self._councilors_cache: list[CouncilorMeta] = []

    def _fetch_all_rows(
        self, client: httpx.Client, service_name: str, club_column: str
    ) -> list[dict[str, object]]:
        url = f"{ARCGIS_ORG_BASE}/{quote(service_name, safe='')}/FeatureServer/0/query"
        rows: list[dict[str, object]] = []
        offset = 0

        while True:
            resp = client.get(
                url,
                params={
                    "where": "1=1",
                    "outFields": (
                        "zasadnutie_cislo,zasadnutie_nazov,bod_cislo,bod_nazov,"
                        "hlasovanie_cislo,hlasovanie_poznamka,hlasovanie_kategoria,"
                        "hlasovanie_datum,poslanec_meno,poslanec_priezvisko,"
                        f"{club_column},poslanec_hlasoval"
                    ),
                    "orderByFields": "ObjectId ASC",
                    "resultOffset": str(offset),
                    "resultRecordCount": str(self.page_size),
                    "f": "json",
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            if "error" in payload:
                raise RuntimeError(f"ArcGIS error for {service_name}: {payload['error']}")
            features = payload.get("features") or []
            if not features:
                break
            for feature in features:
                row = feature["attributes"]
                row["poslanec_klub"] = row.pop(club_column)
                rows.append(row)
            if not payload.get("exceededTransferLimit") and len(features) < self.page_size:
                break
            offset += len(features)

        return rows

    def _preload_all(self, client: httpx.Client) -> list[SessionStub]:
        if self._sessions_cache:
            return [
                SessionStub(
                    session_id=s.session_id,
                    title=s.title,
                    session_date=s.session_date,
                    source_url=s.source_url,
                )
                for s in self._sessions_cache.values()
            ]

        stubs: list[SessionStub] = []
        self._councilors_cache.clear()

        for term_id, service_name, club_column in KOSICE_TERM_SERVICES:
            logger.info("[kosice] Downloading Open Data table for %s", term_id)
            rows = self._fetch_all_rows(client, service_name, club_column)
            if not rows:
                continue
            built, cs = build_kosice_sessions_for_term(
                term_id=term_id,
                rows=rows,
                jurisdiction_slug=self.jurisdiction.slug,
            )
            self._councilors_cache.extend(cs)
            for sid, (stub, raw_session) in built.items():
                self._sessions_cache[sid] = raw_session
                stubs.append(stub)

        return sorted(
            stubs,
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        self._preload_all(client)
        return list(self._councilors_cache)

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        return self._preload_all(client)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        return self._sessions_cache[stub.session_id]
