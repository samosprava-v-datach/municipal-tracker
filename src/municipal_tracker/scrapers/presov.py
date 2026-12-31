from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from difflib import get_close_matches
from urllib.parse import quote

import httpx
import pymupdf

from ..models import CouncilorVote, RawSession, RawVote, VoteStatus
from ..processing import TITLES_RE, name_token_key, strip_diacritics
from .base import BaseScraper, SessionStub
from .pdf_voting import add_excused_councilors, is_valid_person_name, parse_slovak_voting_pdfs
from .ttsk import parse_iso_date, parse_session_detail_tree, parse_vote_records

logger = logging.getLogger(__name__)

DM_HOST = "https://www.digitalnemesto.sk"
API_BASE = f"{DM_HOST}/DmApi"
PORTAL_BASE = "https://presov.digitalnemesto.sk/zastupitelstvo/#mesto-presov/sk/view-zastupitelstvo-zasadnutia"
ORG_HASH = "mesto-presov"

_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")

# File names below are matched without diacritics, in lower case and without the extension
_FILE_DATE_RE = re.compile(r"(\d{1,2})\. ?(\d{1,2})\. ?\d{4}")
_FILE_NUM_RE = re.compile(r"(\d+)\.[ _]*(?:\(?mimoriadn\w+ )?(?:zasadnuti|[mpu]?msz)")
# "Zápisnica z 30. MsZ", "22.MsZ_zápisnica", and the minutes that do not say so in the name:
# "29.MsZ_Z_16.9.2021", "19.MsZ_15.12.2020", "Ustanovujúce MsZ"
_MINUTES_RE = re.compile(
    r"zapisnica\b.*"
    r"|(?:\d+\.[ _]*)?[mpu]?msz_zapisnica.*"
    r"|(?:\d+\.[ _]*)?[mpu]?msz(?: pokracovanie)?(?:_z)?_"
    + _FILE_DATE_RE.pattern
    + r"(?:_pokracovanie)?(?:\(\d+\))?"
    r"|ustanovujuce msz"
)
# "Uznesenia MsZ_27.4.2016", "Uznesenie zo 7. zasadnutia MsZ", "MsZ-28-uznesenia"; neither reports
# on a resolution nor single resolutions ("Uznesenie_269-2020")
_RESOLUTIONS_RE = re.compile(r"uznesenia\b.*|uznesenie zo? .*|(?:\d+\.[ _]*)?[mpu]?msz.*uznesenia")
# "18. MsZ_uznesenia.pdf" of 26. 2. 2025 has only resolutions 702 and 704,
# "18.MsZ_uznesenia.pdf" (49d1cbe0-...) next to it has all of them, 698 to 750
_PARTIAL_FILES = ("6c92fc7a-",)


_MARK_VOTE_RE = re.compile(r"^Číslo\s+hlasovania\s*:\s*(\d+)\s*(.*)", re.I)
# Distance of the ballot columns from the "Prez." column, in points
_MARK_COLUMNS: tuple[tuple[float, VoteStatus, str], ...] = (
    (36.0, "ZA", "Za"),
    (74.0, "PROTI", "Proti"),
    (112.0, "ZDRZAL_SA", "Zdržal sa"),
    (151.0, "NEHLASOVAL", "Nehlasoval"),
)


# "14. Ing. Juraj Hudáč OP": X is present, a dash absent, OP absent with a written excuse
_ATTENDANCE_RE = re.compile(r"\d{1,2}\.\s*([^\W\d][^\d]*?)\s+(X|OP|[-–—―_]+)(?=\s+\d{1,2}\.|\s*$)")


def _compact(name: str) -> str:
    return re.sub(r"[^a-z]", "", strip_diacritics(TITLES_RE.sub(" ", name)).casefold())


def find_session_file(
    files: Iterable[tuple[str, str]],
    kind: re.Pattern[str],
    title: str,
    session_date: str | None,
) -> str | None:
    """Return the first of the (name, URL) attachments of a kind that belongs to the session.

    The portal attaches also files of the city board (MsR) and of other days on which the session
    continued, so the number and the day in the name must not contradict the session. The year is
    not compared, the portal has it wrong in several names ("3.MsZ_Z_29.12.2023" of 2022).
    """
    continued = "pokrac" in strip_diacritics(title).casefold()
    session_number = _SESSION_NUM_RE.match(title)
    for name, url in files:
        stem = strip_diacritics(name).casefold().rpartition(".")[0].strip()
        if (
            not kind.fullmatch(stem)
            or not re.search(r"msz|mestskeho zastupitelstva", stem)
            or re.search(r"msr|mestskej rady|vzn", stem)
            or ("pokrac" in stem) != continued
            or url.rpartition("/")[2].startswith(_PARTIAL_FILES)
        ):
            continue
        day = _FILE_DATE_RE.search(stem)
        if (
            day
            and session_date
            and (int(day[2]), int(day[1])) != (int(session_date[5:7]), int(session_date[8:10]))
        ):
            continue
        number = _FILE_NUM_RE.search(_FILE_DATE_RE.sub("", stem))
        if number and session_number and int(number[1]) != int(session_number[1]):
            continue
        return url
    return None


def parse_mark_table_pdf(
    pdf_bytes: bytes,
    *,
    session_id: str,
    voting_pdf_url: str,
    known_names: Iterable[str] = (),
    jurisdiction_slug: str = "presov",
) -> tuple[list[RawVote], list[str]]:
    """Parse inaugural sessions: a row per councilor with an X under "Prez." and the ballot.

    Columns are found by distance from the "Prez." mark, because the 2022 file is a scan whose
    embedded text layer has an unreadable table header. That layer also misreads names, so on
    scanned pages only councilors in `known_names` are accepted.

    The table has a row for everybody who has taken the oath, also for those absent. A substitute
    sworn in later in the session is missing from the earlier votes and was not absent from them.
    """
    known = {_compact(name): name for name in sorted(known_names)}
    votes: list[RawVote] = []
    warnings: list[str] = []
    title: list[str] = []
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page_no, page in enumerate(doc, start=1):
            scanned = bool(page.get_images())
            cells = [
                (line["bbox"], " ".join("".join(s["text"] for s in line["spans"]).split()))
                for block in page.get_text("dict")["blocks"]
                for line in block.get("lines", [])
            ]
            cells = [(box, text) for box, text in cells if text]
            marks = [box for box, text in cells if text == "X"]
            in_title = False
            for box, text in cells:
                if m := _MARK_VOTE_RE.match(text):
                    number = int(m[1])
                    title = [m[2]] if m[2] else []
                    in_title = True
                    votes.append(
                        RawVote(
                            vote_id=f"{jurisdiction_slug}-{session_id}-{number}",
                            vote_number=number,
                            title="",
                            result=None,
                            source_url=f"{voting_pdf_url}#page={page_no}",
                        )
                    )
                    continue
                if in_title:
                    if (
                        re.match(r"^P\.?\s*(?:č|n)", text)
                        or text == "Meno a priezvisko poslanca MsZ"
                    ):
                        in_title = False
                    elif not scanned or (text.count(" ") >= 3 and box[0] < 75):
                        title.append(text)
                        continue
                    votes[-1] = replace(
                        votes[-1],
                        title=re.sub(r"^Bod programu:\s*", "", " ".join(title))
                        or f"Hlasovanie č. {votes[-1].vote_number}",
                    )
                    continue
                if not votes or not 95 <= box[0] <= 125:
                    continue
                name = text
                if scanned:
                    match = get_close_matches(_compact(text), known, n=1, cutoff=0.85)
                    if match:
                        name = known[match[0]]
                    elif is_valid_person_name(text):
                        warnings.append(f"Vote {votes[-1].vote_id}: unknown councilor {text}")
                        continue
                if not is_valid_person_name(name):
                    continue
                row = sorted(mark[0] for mark in marks if abs(mark[1] - box[1]) < 9.0)
                if not row:
                    votes[-1].records.append(CouncilorVote(name, "NEPRITOMNY", "Neprítomný"))
                    continue
                ballots = [
                    (status, label)
                    for x in row[1:]
                    for offset, status, label in _MARK_COLUMNS
                    if abs(x - row[0] - offset) < 15.0
                ]
                if len(ballots) != 1:
                    warnings.append(f"Vote {votes[-1].vote_id}: unclear ballot of {name}")
                    continue
                votes[-1].records.append(CouncilorVote(name, *ballots[0]))
    return [vote for vote in votes if vote.records], warnings


def parse_absent_councilors(documents: Iterable[bytes]) -> list[CouncilorVote]:
    """Return councilors whom every attendance list of the session marks as absent.

    A session continued on another day has a list for each day.
    """
    absent: dict[str, CouncilorVote] = {}
    present: set[str] = set()
    for content in documents:
        with pymupdf.open(stream=content, filetype="pdf") as doc:
            text = " ".join(" ".join(page.get_text() for page in doc).split())
        for name, mark in _ATTENDANCE_RE.findall(text.partition("Legenda")[0]):
            key = name_token_key(name)
            if mark == "X":
                present.add(key)
            else:
                absent.setdefault(key, CouncilorVote(name, "NEPRITOMNY", mark))
    return [record for key, record in absent.items() if key not in present]


class PresovScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Prešove (digitalnemesto.sk DmApi)."""

    parser_version = 6

    def __init__(self, *args, max_vote_workers: int = 6, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.max_vote_workers = max_vote_workers
        self._session_meta: dict[str, dict[str, str]] = {}

    def _get_json(self, client: httpx.Client, path: str, params: dict[str, str] | None = None):
        resp = client.get(
            f"{API_BASE}/{path.lstrip('/')}",
            params=params,
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    def _cached_names(self, term_id: str) -> set[str]:
        """Return councilor names recorded in cached sessions of a term."""
        names: set[str] = set()
        for path in self.sessions_dir.glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["term_id"] == term_id:
                names |= {r["councilor_name"] for v in data["votes"] for r in v["records"]}
        return names

    def _fetch_terms(self, client: httpx.Client) -> list[dict[str, str]]:
        data = self._get_json(client, f"GetOSamVolebneObdobia/{ORG_HASH}")
        return [
            {"id": str(t["id"]), "nazov": str(t["nazov"])}
            for t in (data.get("Data") or [])
            if t.get("id") and t.get("nazov")
        ]

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        terms = self._fetch_terms(client)
        stubs: list[SessionStub] = []
        seen: set[str] = set()

        for term in terms:
            term_name = term["nazov"]
            if not re.fullmatch(r"\d{4}-\d{4}", term_name):
                continue
            tree = self._get_json(
                client,
                f"GetDZZasadnutie/mz/{ORG_HASH}",
                params={"VolebneObdobie": term_name},
            )
            for folder in tree.get("children") or []:
                for s in folder.get("children") or []:
                    sid = str(s.get("Id") or "").strip()
                    if not sid or sid in seen:
                        continue
                    seen.add(sid)
                    title = " ".join(str(s.get("name") or "").split())
                    sdate = parse_iso_date(s.get("termin"))
                    route = str(s.get("route") or sid)
                    source_url = f"{PORTAL_BASE}/{quote(term_name)}/{quote(route)}"
                    self._session_meta[sid] = {
                        "term_id": term_name,
                        "session_route": route,
                    }
                    stubs.append(
                        SessionStub(
                            session_id=sid,
                            title=title,
                            session_date=sdate,
                            source_url=source_url,
                        )
                    )

        return sorted(
            stubs,
            key=lambda s: (s.session_date or "", s.session_id),
            reverse=True,
        )

    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        meta = self._session_meta.get(stub.session_id, {})
        term_id = meta.get("term_id") or "unknown"
        session_route = meta.get("session_route") or stub.session_id

        detail = self._get_json(client, f"GetDZZaKoDet/{stub.session_id}")
        vote_specs, _, _ = parse_session_detail_tree(detail)

        def _fix_dm_url(u: str | None) -> str | None:
            if not u:
                return None
            if u.startswith("https://osam.trnava-vuc.sk/"):
                return u.replace("https://osam.trnava-vuc.sk/OSamApi/", f"{API_BASE}/").replace(
                    "https://osam.trnava-vuc.sk/", f"{DM_HOST}/"
                )
            if u.startswith("/"):
                return f"{DM_HOST}{u}"
            return u

        files: list[tuple[str, str]] = []
        # Voting PDFs in Prílohy rokovania; a session continued on another day has several
        voting_pdf_urls: list[str] = []
        attendance_urls: list[str] = []
        for top in detail.get("children") or []:
            if not isinstance(top, dict):
                continue
            tname = str(top.get("name") or "").casefold()
            if "príloh" in tname or "priloh" in tname:
                for att in top.get("children") or []:
                    if not isinstance(att, dict) or not att.get("href"):
                        continue
                    files.append((str(att.get("name") or ""), _fix_dm_url(str(att["href"]))))
                    aname = files[-1][0].casefold()
                    if "hlasovan" in aname and aname.endswith(".pdf"):
                        voting_pdf_urls.append(files[-1][1])
                    elif aname.startswith("účasť") and aname.endswith(".pdf"):
                        attendance_urls.append(files[-1][1])

        votes: list[RawVote] = []
        warnings: list[str] = []
        absences_inferred = not vote_specs

        if vote_specs:
            # The portal groups votes by agenda item, their names are the official vote numbers
            vote_specs.sort(key=lambda spec: int(str(spec["vote_name"])))

            def _load_one(spec: dict[str, object]) -> dict[str, object]:
                bod_id = quote(str(spec["id_bod"]), safe="")
                vname = quote(str(spec["vote_name"]), safe="")
                resp = client.get(
                    f"{API_BASE}/GetDZHlas/{bod_id}/{vname}",
                    headers={"Accept": "application/json"},
                )
                resp.raise_for_status()
                return resp.json()

            with ThreadPoolExecutor(max_workers=self.max_vote_workers) as pool:
                payloads = list(pool.map(_load_one, vote_specs))

            for spec, vpayload in zip(vote_specs, payloads):
                number = int(str(spec["vote_name"]))
                vote_id = f"{self.jurisdiction.slug}-{stub.session_id}-{number}"
                records, vwarn = parse_vote_records(vpayload, vote_id=vote_id)
                warnings.extend(vwarn)
                if not records:
                    continue

                note = str(spec["note"])
                if not note or note == "import z xml":  # left there by the import of the votes
                    note = str(spec["agenda_item"] or f"Hlasovanie č. {number}")
                bod_route = quote(str(spec["bod_route"]), safe="")
                vote_route = quote(str(spec["vote_route"]), safe="")
                vote_url = (
                    f"{PORTAL_BASE}/{quote(term_id)}/{quote(session_route)}"
                    f"/{bod_route}/hlasovania/{vote_route}"
                )
                votes.append(
                    RawVote(
                        vote_id=vote_id,
                        vote_number=number,
                        title=note,
                        result=None,
                        source_url=vote_url,
                        agenda_item=(
                            spec["agenda_item"] if isinstance(spec["agenda_item"], str) else None
                        ),
                        material_url=_fix_dm_url(
                            spec["material_url"] if isinstance(spec["material_url"], str) else None
                        ),
                        records=records,
                    )
                )
        elif voting_pdf_urls:
            documents: list[tuple[str, bytes]] = []
            for url in voting_pdf_urls:
                pdf_resp = client.get(url)
                pdf_resp.raise_for_status()
                documents.append((url, pdf_resp.content))
            votes, warnings = parse_slovak_voting_pdfs(
                documents,
                session_id=stub.session_id,
                jurisdiction_slug=self.jurisdiction.slug,
            )
            if not votes and len(documents) == 1:
                url, content = documents[0]
                marked, mark_warnings = parse_mark_table_pdf(
                    content,
                    session_id=stub.session_id,
                    voting_pdf_url=url,
                    known_names=self._cached_names(term_id),
                )
                if marked:
                    votes, warnings = marked, mark_warnings
                    absences_inferred = False
            if votes and absences_inferred:
                attendance: list[bytes] = []
                for url in attendance_urls:
                    attendance_resp = client.get(url)
                    attendance_resp.raise_for_status()
                    attendance.append(attendance_resp.content)
                votes = add_excused_councilors(votes, parse_absent_councilors(attendance))

        m_num = _SESSION_NUM_RE.match(stub.title)
        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=m_num.group(1) if m_num else None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=find_session_file(files, _MINUTES_RE, stub.title, stub.session_date),
            resolutions_url=find_session_file(
                files, _RESOLUTIONS_RE, stub.title, stub.session_date
            ),
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=absences_inferred,
        )
