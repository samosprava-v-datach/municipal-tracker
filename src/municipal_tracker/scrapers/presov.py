from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from ..models import RawSession, RawVote
from .base import BaseScraper, SessionStub
from .pdf_voting import parse_slovak_voting_pdfs
from .ttsk import parse_iso_date, parse_session_detail_tree, parse_vote_records

logger = logging.getLogger(__name__)

DM_HOST = "https://www.digitalnemesto.sk"
API_BASE = f"{DM_HOST}/DmApi"
PORTAL_BASE = "https://presov.digitalnemesto.sk/zastupitelstvo/#mesto-presov/sk/view-zastupitelstvo-zasadnutia"
ORG_HASH = "mesto-presov"

_SESSION_NUM_RE = re.compile(r"^\s*(\d+)\.")


class PresovScraper(BaseScraper):
    """Scraper for Mestské zastupiteľstvo v Prešove (digitalnemesto.sk DmApi)."""

    parser_version = 3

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
        vote_specs, minutes_url, resolutions_url = parse_session_detail_tree(detail)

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

        # Voting PDFs in Prílohy rokovania; a session continued on another day has several
        voting_pdf_urls: list[str] = []
        for top in detail.get("children") or []:
            if not isinstance(top, dict):
                continue
            tname = str(top.get("name") or "").casefold()
            if "príloh" in tname or "priloh" in tname:
                for att in top.get("children") or []:
                    if not isinstance(att, dict) or not att.get("href"):
                        continue
                    aname = str(att.get("name") or "").casefold()
                    if "hlasovan" in aname and aname.endswith(".pdf"):
                        voting_pdf_urls.append(_fix_dm_url(str(att["href"])))

        votes: list[RawVote] = []
        warnings: list[str] = []

        if vote_specs:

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

            for idx, (spec, vpayload) in enumerate(zip(vote_specs, payloads), start=1):
                vote_id = f"{self.jurisdiction.slug}-{stub.session_id}-{idx}"
                records, vwarn = parse_vote_records(vpayload, vote_id=vote_id)
                warnings.extend(vwarn)
                if not records:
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

        m_num = _SESSION_NUM_RE.match(stub.title)
        return RawSession(
            jurisdiction_slug=self.jurisdiction.slug,
            session_id=stub.session_id,
            term_id=term_id,
            session_number=m_num.group(1) if m_num else None,
            session_date=stub.session_date,
            title=stub.title,
            source_url=stub.source_url,
            minutes_url=_fix_dm_url(minutes_url),
            resolutions_url=_fix_dm_url(resolutions_url),
            video_url=None,
            fetched_at_utc=datetime.now(UTC).isoformat(),
            votes=votes,
            warnings=warnings,
            absences_inferred=not vote_specs,
        )
