from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from ..models import CouncilorMeta, CouncilorVote, RawSession, RawVote, VoteStatus
from .base import BaseScraper, SessionStub
from .pdf_voting import parse_slovak_voting_pdfs, parse_vote_table_pdf

logger = logging.getLogger(__name__)

OSAM_HOST = "https://osam.trnava-vuc.sk"
API_BASE = f"{OSAM_HOST}/OSamApi"
PORTAL_BASE = f"{OSAM_HOST}/eSluzby/zastupitelstvo/#sk/view-zastupitelstvo-zasadnutia"
ORG_HASH = "vuctrnava"
COUNCILORS_MENU_ID = 100

_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")
_PERSONAL_NUMBER_RE = re.compile(r",?\s*Osobné číslo:\s*\d+", re.I)


def parse_iso_date(value: str | None) -> str | None:
    if not value:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(value).strip())
    return m.group(1) if m else None


def normalize_ttsk_vote_status(row: dict[str, object]) -> tuple[VoteStatus | None, str]:
    """Map TTSK GetDZHlas boolean flags to the unified VoteStatus."""
    if row.get("za"):
        return "ZA", "Za"
    if row.get("proti"):
        return "PROTI", "Proti"
    if row.get("zdrzalSa"):
        return "ZDRZAL_SA", "Zdržal sa"
    if row.get("nehlasoval"):
        return "NEHLASOVAL", "Nehlasoval"
    if row.get("nepritomny"):
        return "NEPRITOMNY", "Neprítomný"
    return None, "unknown"


def _file_url(href: str | None) -> str | None:
    if not href:
        return None
    href = str(href).strip()
    if href.startswith("http"):
        return href
    return f"{OSAM_HOST}/{href.lstrip('/')}"


def parse_session_detail_tree(
    detail_payload: dict[str, object],
) -> tuple[list[dict[str, object]], str | None, str | None]:
    """Extract vote descriptors, minutes URL, and resolutions URL from GetDZZaKoDet."""
    vote_specs: list[dict[str, object]] = []
    minutes_url: str | None = None
    resolutions_url: str | None = None

    for top in detail_payload.get("children") or []:
        if not isinstance(top, dict):
            continue
        top_name = str(top.get("name") or "").strip().casefold()

        if top_name == "program":
            for item in top.get("children") or []:
                if not isinstance(item, dict):
                    continue
                agenda_item = " ".join(str(item.get("name") or "").split())
                bod_route = str(item.get("route") or "")

                material_url: str | None = None
                vote_nodes: list[dict[str, object]] = []

                for sub in item.get("children") or []:
                    if not isinstance(sub, dict):
                        continue
                    route = str(sub.get("route") or "").casefold()
                    if route == "materialy":
                        for doc in sub.get("children") or []:
                            if isinstance(doc, dict) and doc.get("href"):
                                material_url = _file_url(str(doc["href"]))
                                break
                    elif route == "hlasovania":
                        for vnode in sub.get("children") or []:
                            if isinstance(vnode, dict) and vnode.get("idBodProgramu"):
                                vote_nodes.append(vnode)

                for vnode in vote_nodes:
                    vote_specs.append(
                        {
                            "id_bod": str(vnode["idBodProgramu"]),
                            "vote_name": str(vnode.get("name") or ""),
                            "note": " ".join(str(vnode.get("note") or "").split()),
                            "bod_route": bod_route,
                            "vote_route": str(vnode.get("route") or vnode.get("name") or ""),
                            "agenda_item": agenda_item or None,
                            "material_url": material_url,
                        }
                    )

        elif "príloh" in top_name or "priloh" in top_name:
            for att in top.get("children") or []:
                if not isinstance(att, dict) or not att.get("href"):
                    continue
                aname = str(att.get("name") or "").casefold()
                url = _file_url(str(att["href"]))
                if not minutes_url and ("zápisnic" in aname or "zapisnic" in aname):
                    minutes_url = url
                elif not resolutions_url and "uznesen" in aname:
                    resolutions_url = url

    return vote_specs, minutes_url, resolutions_url


def find_voting_attachments(detail_payload: dict[str, object]) -> list[str]:
    """Return voting PDFs attached to a session, used when votes are not in the API."""
    urls: list[str] = []
    for top in detail_payload.get("children") or []:
        if "priloh" not in str(top.get("name") or "").casefold().replace("í", "i"):
            continue
        for att in top.get("children") or []:
            name = str(att.get("name") or "").casefold()
            if att.get("href") and "hlasovan" in name and name.endswith(".pdf"):
                urls.append(_file_url(str(att["href"])))
    return urls


def parse_vote_records(
    vote_payload: dict[str, object],
    *,
    vote_id: str,
) -> tuple[list[CouncilorVote], list[str]]:
    """Parse GetDZHlas JSON into unified CouncilorVote records + warnings."""
    records: list[CouncilorVote] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for row in vote_payload.get("children") or []:
        if not isinstance(row, dict):
            continue
        name = " ".join(_PERSONAL_NUMBER_RE.sub("", str(row.get("Name") or "")).split())
        if not name or name in seen:  # the API returns some votes twice
            continue
        seen.add(name)
        status, raw_label = normalize_ttsk_vote_status(row)
        if status is None:
            warnings.append(f"Vote {vote_id}: unrecognized status flags for '{name}'")
            continue
        records.append(CouncilorVote(councilor_name=name, status=status, raw_status=raw_label))
    return records, warnings


def parse_councilors_payload(
    payload: dict[str, object],
    *,
    term_name: str,
) -> list[CouncilorMeta]:
    """Parse GetOSamWebPerson JSON into CouncilorMeta objects grouped by okres."""
    out: list[CouncilorMeta] = []
    for row in payload.get("Data") or []:
        if not isinstance(row, dict):
            continue
        first = str(row.get("meno") or "").strip()
        last = str(row.get("priezvisko") or "").strip()
        full_name = " ".join(p for p in (first, last) if p)
        if not full_name:
            continue
        obvod = str(row.get("vObvod") or "").strip()
        group = f"Okres {obvod}" if obvod else None
        osoba_id = str(row.get("osobaId") or row.get("id") or "")
        out.append(
            CouncilorMeta(
                councilor_id=osoba_id,
                full_name=full_name,
                group=group,
                email=row.get("email") if isinstance(row.get("email"), str) else None,
                term_id=term_name,
                source_url=f"{OSAM_HOST}/eSluzby/zastupitelstvo/#sk/view-zastupitelstvo-poslanci/{term_name}",
            )
        )
    return out


class TtskScraper(BaseScraper):
    """Scraper for Zastupiteľstvo Trnavského samosprávneho kraja (osam.trnava-vuc.sk)."""

    parser_version = 2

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

    def _fetch_terms(self, client: httpx.Client) -> list[dict[str, str]]:
        data = self._get_json(client, f"GetOSamVolebneObdobia/{ORG_HASH}")
        return [
            {"id": str(t["id"]), "nazov": str(t["nazov"])}
            for t in (data.get("Data") or [])
            if t.get("id") and t.get("nazov")
        ]

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        terms = self._fetch_terms(client)
        seen_names: set[tuple[str, str]] = set()
        all_councilors: list[CouncilorMeta] = []

        for term in terms:
            payload = self._get_json(
                client,
                f"GetOSamWebPerson/{ORG_HASH}/{term['id']}/{COUNCILORS_MENU_ID}",
            )
            for c in parse_councilors_payload(payload, term_name=term["nazov"]):
                key = (c.full_name.casefold(), term["nazov"])
                if key in seen_names:
                    continue
                seen_names.add(key)
                all_councilors.append(c)

        return all_councilors

    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        terms = self._fetch_terms(client)
        stubs: list[SessionStub] = []
        seen: set[str] = set()

        for term in terms:
            term_name = term["nazov"]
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
        vote_specs, minutes_url, resolutions_url = parse_session_detail_tree(detail)

        def _load_one(spec: dict[str, object]) -> dict[str, object]:
            bod_id = quote(str(spec["id_bod"]), safe="")
            vname = quote(str(spec["vote_name"]), safe="")
            resp = client.get(
                f"{API_BASE}/GetDZHlas/{bod_id}/{vname}",
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            return resp.json()

        payloads: list[dict[str, object]] = []
        if vote_specs:
            with ThreadPoolExecutor(max_workers=self.max_vote_workers) as pool:
                payloads = list(pool.map(_load_one, vote_specs))

        votes: list[RawVote] = []
        warnings: list[str] = []
        for idx, (spec, vpayload) in enumerate(zip(vote_specs, payloads), start=1):
            vote_id = f"{self.jurisdiction.slug}-{stub.session_id}-{idx}"
            records, vwarn = parse_vote_records(vpayload, vote_id=vote_id)
            warnings.extend(vwarn)
            if not records:
                warnings.append(f"Vote {vote_id} had 0 parsed councilor records")
                continue

            vtitle = str(spec["note"]) or f"Hlasovanie č. {spec['vote_name']}"
            bod_route = quote(str(spec["bod_route"]), safe="")
            vote_route = quote(str(spec["vote_route"]), safe="")
            vote_url = (
                f"{PORTAL_BASE}/{quote(term_id)}/{quote(session_route)}"
                f"/{bod_route}/hlasovania/{vote_route}"
            )
            votes.append(
                RawVote(
                    vote_id=vote_id,
                    vote_number=idx,
                    title=vtitle,
                    result=None,
                    source_url=vote_url,
                    agenda_item=spec["agenda_item"]
                    if isinstance(spec["agenda_item"], str)
                    else None,
                    material_url=(
                        spec["material_url"] if isinstance(spec["material_url"], str) else None
                    ),
                    records=records,
                )
            )

        attachments = [] if vote_specs else find_voting_attachments(detail)
        if attachments:
            documents: list[tuple[str, bytes]] = []
            for url in attachments:
                resp = client.get(url)
                resp.raise_for_status()
                documents.append((url, resp.content))
            votes, warnings = parse_slovak_voting_pdfs(
                documents, session_id=stub.session_id, jurisdiction_slug=self.jurisdiction.slug
            )
            if not votes:
                tables = [
                    parse_vote_table_pdf(
                        content,
                        session_id=stub.session_id,
                        voting_pdf_url=url,
                        jurisdiction_slug=self.jurisdiction.slug,
                    )
                    for url, content in documents
                ]
                votes = [vote for table in tables for vote in table]
                warnings = [] if votes else warnings

        m_num = _SESSION_NUM_RE.match(stub.title)
        session_number = m_num.group(1) if m_num else None

        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=session_number,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=minutes_url,
            resolutions_url=resolutions_url,
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=bool(attachments),
        )
