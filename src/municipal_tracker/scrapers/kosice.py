from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from ..processing import TITLES_RE, name_token_key, strip_diacritics
from .base import BaseScraper, SessionStub

logger = logging.getLogger(__name__)

ARCGIS_ORG_BASE = "https://services-eu1.arcgis.com/qrtO0RIRViAdEN4F/arcgis/rest/services"
PORTAL_URL = "https://opendata.kosice.sk/"
CITY_COUNCIL_URL = "https://www.kosice.sk/mesto/samosprava/mestske-zastupitelstvo"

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


def _vote_title(note: str, category: str) -> str:
    """Return the note of a vote, after its category when the note is only a number or a letter."""
    if note and category and not re.search(r"[^\W\d_]{3}", note):
        return f"{category} - {note.lstrip('- ')}"
    return note or category


# A ballot declared aloud and written by hand into the note: "p. Zemková - ZA". Capitals tell it
# from ordinary text such as "podľa návrhu p. Špaka za ...".
_DECLARED_BALLOT = r"[\s,–-]*\b(ZA|PROTI|ZDRZAL SA)\b"

# Typos in the open data: name of the session -> name at
# https://www.kosice.sk/mesto/samosprava/mestske-zastupitelstvo/2022-2026
_SESSION_NAME_CORRECTIONS = {
    "XXXVIII. (mimoriedne) zasadnutie MZ": "XXXVIII. (mimoriadne) zasadnutie MZ",
}

# Vote reports on the city site, one vote per page. A line with only a number ends the title just
# before "Za hlasovalo", otherwise it belongs to the title: "... na sezónu 2026 -\n2027".
_PAGE_HEAD_RE = re.compile(
    r"^Výsledok hlasovania č\.\s*(\d+)\s*-\s*Bod č\.\s*(.*?)\s+-\s+(.*?)\s*"
    r"^(?:\(Poznámka:\s*(.*?)\)\s*$|(?:\d+\s+)?Za hlasovalo)",
    re.M | re.S,
)
_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50}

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


def declared_ballot(note: str, surname: str) -> VoteStatus | None:
    """Return the ballot that the note says a councilor declared by hand."""
    if not note:
        return None
    pattern = rf"\b{re.escape(strip_diacritics(surname).strip())}\b{_DECLARED_BALLOT}"
    m = re.search(pattern, strip_diacritics(note))
    return _STATUS_MAP[m[1].casefold()] if m else None


def _make_record(full_name: str, surname: str, raw: object, note: str) -> CouncilorVote | None:
    """The machine record of a ballot, unless the council noted a different one by hand."""
    status, raw_status = normalize_ke_status(raw)
    if status is None:
        return None  # secret ballot
    declared = declared_ballot(note, surname)
    if declared and declared != status:
        status, raw_status = declared, f"{raw_status}, ručne {declared.replace('_', ' ')}"
    return CouncilorVote(councilor_name=full_name, status=status, raw_status=raw_status)


def pdf_page_texts(content: bytes) -> list[str]:
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return [page.get_text() for page in doc]


def _read_rows(table: str) -> tuple[list[tuple[str, str, str]], int]:
    """Return (name, club, ballot) of each councilor, and the number of rows in the table."""
    found: list[tuple[str, str, str]] = []
    cells: list[str] = []
    rows, in_row = 0, False
    for line in (ln.strip() for ln in table.splitlines()):
        if line.isdigit() and not cells:
            # Row number, then the number of the voting card, which absent councilors lack
            rows += not in_row
            in_row = True
        elif line and normalize_ke_status(line)[0] is None:
            cells.append(line)
        elif line and cells:
            name = " ".join(TITLES_RE.sub(" ", cells[0]).split()).strip(" ,.")
            found.append((name.split(",")[0].strip(), " ".join(cells[1:]), line))
            cells, in_row = [], False
    return found, rows


def printed_clubs(pages: list[str]) -> dict[str, str]:
    """Return the clubs in the vote reports, which print them only for some councilors."""
    return {
        name: club
        for text in pages
        for name, club, _ in _read_rows(text.partition("Hlasoval(a)")[2])[0]
        if club
    }


def parse_kosice_vote_pages(
    pages: list[str], *, pdf_url: str, session_id: str, jurisdiction_slug: str = "kosice"
) -> tuple[list[RawVote], list[str]]:
    """Parse a vote report of the city site: a table with a row per councilor on every page."""
    votes: list[RawVote] = []
    warnings: list[str] = []
    for page_number, text in enumerate(pages, start=1):
        head = _PAGE_HEAD_RE.search(text)
        _, found, table = text.partition("Hlasoval(a)")
        if not head or not found:
            if text.strip():
                warnings.append(f"{pdf_url}#page={page_number}: not a vote report")
            continue
        number = int(head[1])
        note = " ".join((head[4] or "").split())
        ballots, rows = _read_rows(table)
        records = [
            record
            for name, _, ballot in ballots
            if (record := _make_record(name, name.split(" ", 1)[-1], ballot, note))
        ]
        if not records or len(records) != rows:
            warnings.append(f"Vote {number} skipped: read {len(records)} of {rows} rows, {pdf_url}")
            continue
        votes.append(
            RawVote(
                vote_id=f"{jurisdiction_slug}-{session_id}-{number}-{number}",
                vote_number=number,
                title=note or f"Hlasovanie č. {number}",
                result=None,
                source_url=f"{pdf_url}#page={page_number}",
                agenda_item=" ".join(f"Bod {head[2]} {head[3]}".split()),
                records=records,
            )
        )
    return votes, warnings


def _session_number(title: str) -> int | None:
    """Read "XVIII. (mimoriadne) zasadnutie" as 18; the constituent session has no numeral."""
    if "ustanovujúce" in title.casefold():
        return 1
    m = re.search(r"\b([IVXL]+)\.", title)
    if not m:
        return None
    digits = [_ROMAN[ch] for ch in m[1]]
    return sum(-d if d < max(digits[i:]) else d for i, d in enumerate(digits))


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
        sname = _SESSION_NAME_CORRECTIONS.get(sname, sname)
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
        elif sdate and (not s_entry["session_date"] or sdate < str(s_entry["session_date"])):
            # A session continued on another day is listed by the city under its first day.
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
        vtitle = _vote_title(pozn, kat) or f"Hlasovanie č. {vnum or vnum_raw}"

        vkey = f"{vnum_raw}|{bod_num}|{vtitle[:60]}"
        v_entry = s_entry["votes"][vkey]
        v_entry["vote_number"] = vnum
        v_entry["title"] = vtitle
        if agenda_item and not v_entry["agenda_item"]:
            v_entry["agenda_item"] = agenda_item

        if record := _make_record(full_name, last, row.get("poslanec_hlasoval"), pozn):
            v_entry["records"].append(record)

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
    """Scraper for Mestské zastupiteľstvo v Košiciach (Open Data Košice ArcGIS FeatureServer).

    The open data follow a session with a delay of weeks. Until then, the newest sessions are read
    from the vote reports on the city site.
    """

    parser_version = 3

    def __init__(self, *args, page_size: int = 2000, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.page_size = page_size
        self._sessions_cache: dict[str, RawSession] = {}
        self._councilors_cache: list[CouncilorMeta] = []
        self._stubs: list[SessionStub] = []
        self._city_pages: dict[str, list[str]] = {}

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
        if self._stubs:
            return self._stubs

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

        newest_term = KOSICE_TERM_SERVICES[0][0]
        self._drop_superseded_copies(newest_term)
        stubs.extend(self._discover_on_city_site(client, newest_term))
        self._stubs = sorted(
            stubs,
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )
        return self._stubs

    def _drop_superseded_copies(self, term_id: str) -> None:
        """Forget a session read from the city site once the open data have it."""
        for path in self.sessions_dir.glob(f"{term_id}-*.json"):
            if path.stem in self._sessions_cache:
                cached = json.loads(path.read_text(encoding="utf-8"))
                if cached["source_url"] != PORTAL_URL:
                    path.unlink()

    def _discover_on_city_site(self, client: httpx.Client, term_id: str) -> list[SessionStub]:
        """List the sessions of a term that are not in the open data yet."""
        list_url = f"{CITY_COUNCIL_URL}/{term_id}"
        resp = client.get(list_url)
        resp.raise_for_status()
        found: dict[str, SessionStub] = {}
        listed = 0
        for row in BeautifulSoup(resp.text, "html.parser").select("tr"):
            link = next(
                (a for a in row.select("a[href]") if re.search(r"/zasadnutie/\d+$", a["href"])),
                None,
            )
            title = " ".join(link.get_text().split()) if link else ""
            number = _session_number(title)
            if number is None:
                continue
            listed += 1
            session_id = f"{term_id}-z{number}"
            if session_id in self._sessions_cache:
                continue
            url = urljoin(list_url, str(link["href"]))
            # Newest first, so the first day of a continued session comes last.
            self._city_pages.setdefault(session_id, []).insert(0, url)
            found[session_id] = SessionStub(
                session_id=session_id,
                title=f"{number}. zasadnutie MsZ Košice — {title}",
                session_date=parse_ke_date(row.get_text(" ")),
                source_url=url,
            )
        if not listed:
            logger.warning("[kosice] No sessions listed at %s", list_url)
        return list(found.values())

    def _save_printed_clubs(self, term_id: str, clubs: dict[str, str], source_url: str) -> None:
        """Add the clubs of councilors who are not in the open data yet, such as substitutes."""
        listed = [c for c in self._councilors_cache if c.term_id == term_id]
        known = {name_token_key(c.full_name) for c in listed}
        added = []
        for name, printed in clubs.items():
            if name_token_key(name) in known:
                continue
            # The reports cut long names: "Koalícia PS, Demokrati, Za ľudí,"
            matches = {c.group for c in listed if c.group and c.group.startswith(printed)}
            if len(matches) != 1:
                logger.warning("[kosice] Unknown club %r of %s", printed, name)
                continue
            added.append(
                CouncilorMeta(
                    councilor_id=re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-"),
                    full_name=name,
                    group=matches.pop(),
                    email=None,
                    term_id=term_id,
                    source_url=source_url,
                )
            )
        if added:
            self._save_councilors(added)

    def _fetch_from_city_site(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        term_id, _, number = stub.session_id.rpartition("-z")
        votes: dict[int, RawVote] = {}
        warnings: list[str] = []
        for page_url in self._city_pages[stub.session_id]:
            page = client.get(page_url)
            page.raise_for_status()
            links = BeautifulSoup(page.text, "html.parser").select("a[href*='/meeting/vote/']")
            for pdf_url in dict.fromkeys(str(a["href"]) for a in links):
                pdf = client.get(pdf_url)
                pdf.raise_for_status()
                pages = pdf_page_texts(pdf.content)
                self._save_printed_clubs(term_id, printed_clubs(pages), pdf_url)
                parsed, pdf_warnings = parse_kosice_vote_pages(
                    pages,
                    pdf_url=pdf_url,
                    session_id=stub.session_id,
                    jurisdiction_slug=self.jurisdiction.slug,
                )
                warnings.extend(pdf_warnings)
                for vote in parsed:
                    votes.setdefault(vote.vote_number, vote)
        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=number,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=[votes[n] for n in sorted(votes)],
            warnings=warnings,
        )

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        self._preload_all(client)
        return list(self._councilors_cache)

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        return self._preload_all(client)

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        if stub.session_id in self._city_pages:
            return self._fetch_from_city_site(client, stub)
        return self._sessions_cache[stub.session_id]
