from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ..corrections import apply_corrections
from ..models import CouncilorMeta, Jurisdiction, RawSession
from ..processing import name_token_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionStub:
    session_id: str
    title: str
    session_date: str | None  # YYYY-MM-DD
    source_url: str


class BaseScraper(ABC):
    """Abstract base scraper for a Slovak municipality or regional council (VÚC)."""

    # Bump when parsing changes, so sessions cached by an older parser are fetched again.
    parser_version = 1

    def __init__(
        self,
        jurisdiction: Jurisdiction,
        raw_root: Path,
        *,
        timeout: float = 30.0,
        user_agent: str = "municipal-tracker/0.1 (+https://github.com/municipal-tracker)",
    ) -> None:
        self.jurisdiction = jurisdiction
        self.raw_dir = raw_root / jurisdiction.slug
        self.sessions_dir = self.raw_dir / "sessions"
        self.timeout = timeout
        self.user_agent = user_agent

    def _build_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    @abstractmethod
    def discover_sessions(self, client: httpx.Client) -> list[SessionStub]:
        """Return all known council sessions from the official portal."""

    @abstractmethod
    def fetch_session(self, client: httpx.Client, stub: SessionStub) -> RawSession:
        """Fetch and parse a single council session including its voting records."""

    def fetch_councilors(self, client: httpx.Client) -> list[CouncilorMeta]:
        """Optional: fetch councilor metadata (electoral district / political club)."""
        return []

    def collect(
        self,
        *,
        force: bool = False,
        limit: int | None = None,
        skip_future: bool = True,
    ) -> dict[str, int]:
        """Idempotently scrape sessions and councilors into data/raw/<slug>/."""
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        today_iso = datetime.now(UTC).date().isoformat()
        counts = {
            "discovered": 0,
            "fetched": 0,
            "skipped_cached": 0,
            "skipped_future": 0,
            "votes": 0,
        }

        with self._build_client() as client:
            councilors = self.fetch_councilors(client)
            if councilors:
                self._save_councilors(councilors)

            stubs = self.discover_sessions(client)
            counts["discovered"] = len(stubs)
            if not stubs and any(self.sessions_dir.glob("*.json")):
                raise RuntimeError("The portal lists no sessions, its layout has probably changed")

            for stub in stubs:
                if skip_future and stub.session_date and stub.session_date > today_iso:
                    counts["skipped_future"] += 1
                    continue

                out_path = self.sessions_dir / f"{stub.session_id}.json"
                if out_path.exists() and not force:
                    existing = json.loads(out_path.read_text(encoding="utf-8"))
                    # Re-fetch sessions that previously had 0 votes (may be published now)
                    current = existing.get("parser_version", 1) == self.parser_version
                    if existing.get("votes") and current:
                        counts["skipped_cached"] += 1
                        counts["votes"] += len(existing["votes"])
                        continue

                if limit is not None and counts["fetched"] >= limit:
                    break

                logger.info(
                    "[%s] Fetching session %s (%s)",
                    self.jurisdiction.slug,
                    stub.session_id,
                    stub.session_date or "no-date",
                )
                session = self.fetch_session(client, stub)
                payload = apply_corrections(self.jurisdiction.slug, session.as_dict())
                self._write_json(out_path, {**payload, "parser_version": self.parser_version})
                counts["fetched"] += 1
                counts["votes"] += len(session.votes)

        self._write_json(
            self.raw_dir / "_state.json",
            {
                "jurisdiction_slug": self.jurisdiction.slug,
                "last_run_utc": datetime.now(UTC).isoformat(),
                "counts": counts,
            },
        )
        return counts

    def _save_councilors(self, councilors: list[CouncilorMeta]) -> None:
        """Merge into councilors.json, keeping one entry per councilor and term.

        Sources often publish only the current term, and incremental runs see only new sessions,
        so entries collected earlier must survive.
        """
        path = self.raw_dir / "councilors.json"
        previous = (
            json.loads(path.read_text(encoding="utf-8"))["councilors"] if path.exists() else []
        )
        merged = {
            (name_token_key(c["full_name"]), c["term_id"]): c
            for c in [*previous, *(c.as_dict() for c in councilors)]
        }
        self._write_json(
            path,
            {
                "jurisdiction_slug": self.jurisdiction.slug,
                "fetched_at_utc": datetime.now(UTC).isoformat(),
                "councilors": list(merged.values()),
            },
        )

    @staticmethod
    def _write_json(path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
