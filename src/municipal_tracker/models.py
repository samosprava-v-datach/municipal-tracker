from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal

JurisdictionLevel = Literal["city", "municipality", "region"]
VoteStatus = Literal["ZA", "PROTI", "ZDRZAL_SA", "NEHLASOVAL", "NEPRITOMNY"]


@dataclass(frozen=True)
class Jurisdiction:
    slug: str
    name: str
    body_name: str
    level: JurisdictionLevel
    okres: str | None
    kraj: str
    official_portal_url: str
    group_label: str = "Klub / Obvod"
    status: Literal["active", "planned"] = "planned"

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class CouncilorMeta:
    councilor_id: str
    full_name: str
    group: str | None = None
    email: str | None = None
    term_id: str | None = None
    source_url: str | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class CouncilorVote:
    councilor_name: str
    status: VoteStatus
    raw_status: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class RawVote:
    vote_id: str
    vote_number: int
    title: str
    result: str | None
    source_url: str
    agenda_item: str | None = None
    material_url: str | None = None
    records: list[CouncilorVote] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "vote_id": self.vote_id,
            "vote_number": self.vote_number,
            "title": self.title,
            "result": self.result,
            "source_url": self.source_url,
            "agenda_item": self.agenda_item,
            "material_url": self.material_url,
            "records": [r.as_dict() for r in self.records],
        }


@dataclass(frozen=True)
class RawSession:
    jurisdiction_slug: str
    session_id: str
    term_id: str
    session_number: str | None
    session_date: str | None  # ISO YYYY-MM-DD
    title: str
    source_url: str
    minutes_url: str | None = None
    resolutions_url: str | None = None
    video_url: str | None = None
    fetched_at_utc: str = ""
    votes: list[RawVote] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # True when the source lists only councilors who were present, so absences are derived.
    absences_inferred: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "jurisdiction_slug": self.jurisdiction_slug,
            "session_id": self.session_id,
            "term_id": self.term_id,
            "session_number": self.session_number,
            "session_date": self.session_date,
            "title": self.title,
            "source_url": self.source_url,
            "minutes_url": self.minutes_url,
            "resolutions_url": self.resolutions_url,
            "video_url": self.video_url,
            "fetched_at_utc": self.fetched_at_utc,
            "votes": [v.as_dict() for v in self.votes],
            "warnings": list(self.warnings),
            "absences_inferred": self.absences_inferred,
        }
