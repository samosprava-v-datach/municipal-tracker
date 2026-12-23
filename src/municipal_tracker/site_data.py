from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl

from .processing import slugify
from .registry import all_jurisdictions

WINDOWS = ("full", "180d")
ABSENCE_MODES = ("abs0n", "abs0")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def _filter_window(df: pl.DataFrame, window: str) -> tuple[pl.DataFrame, dict[str, object]]:
    if df.is_empty():
        return df, {"key": window, "from_date": None, "to_date": None}

    dates = [d for d in df.get_column("session_date").drop_nulls().to_list() if d]
    if not dates:
        return df, {"key": window, "from_date": None, "to_date": None}

    max_date_str = max(dates)
    min_date_str = min(dates)
    if window == "180d":
        cutoff = (date.fromisoformat(max_date_str) - timedelta(days=180)).isoformat()
        filtered = df.filter(pl.col("session_date") >= cutoff)
        return filtered, {"key": "180d", "from_date": cutoff, "to_date": max_date_str}

    return df, {"key": "full", "from_date": min_date_str, "to_date": max_date_str}


def _compute_overview(
    cv_df: pl.DataFrame,
    *,
    term_id: str,
    window: str,
    absence_mode: str,
    generated_at_utc: str,
) -> dict[str, object]:
    sub_df, window_meta = _filter_window(cv_df, window)
    if sub_df.is_empty():
        return {
            "term_id": term_id,
            "generated_at_utc": generated_at_utc,
            "window": window_meta,
            "absence_mode": absence_mode,
            "total_votes_in_window": 0,
            "sessions_in_window": 0,
            "councilors": [],
            "groups": [],
        }

    total_votes_in_window = int(sub_df.get_column("vote_id").n_unique())
    sessions_in_window = int(sub_df.get_column("session_id").n_unique())

    grouped = (
        sub_df.group_by("councilor_key")
        .agg(
            councilor_name=pl.col("councilor_name").first(),
            group=pl.col("group").first(),
            total_votes=pl.len().cast(pl.Int64),
            votes_for=(pl.col("status") == "ZA").sum().cast(pl.Int64),
            votes_against=(pl.col("status") == "PROTI").sum().cast(pl.Int64),
            votes_abstain=(pl.col("status") == "ZDRZAL_SA").sum().cast(pl.Int64),
            votes_not_voting=(pl.col("status") == "NEHLASOVAL").sum().cast(pl.Int64),
            votes_absent=(pl.col("status") == "NEPRITOMNY").sum().cast(pl.Int64),
        )
        .to_dicts()
    )

    councilors: list[dict[str, object]] = []
    for row in grouped:
        total = int(row["total_votes"])
        absent = int(row["votes_absent"])
        not_voting = int(row["votes_not_voting"])
        absences = (absent + not_voting) if absence_mode == "abs0n" else absent
        participated = total - absences
        rate = participated / total if total > 0 else 0.0
        group_name = str(row["group"] or "(nezaradený)")
        councilors.append(
            {
                "councilor_key": row["councilor_key"],
                "councilor_name": row["councilor_name"],
                "group": group_name,
                "group_key": slugify(group_name),
                "total_votes": total,
                "participated": participated,
                "absences": absences,
                "participation_rate": round(rate, 6),
                "votes_for": int(row["votes_for"]),
                "votes_against": int(row["votes_against"]),
                "votes_abstain": int(row["votes_abstain"]),
                "votes_not_voting": not_voting,
                "votes_absent": absent,
            }
        )

    councilors.sort(key=lambda c: (-float(c["participation_rate"]), str(c["councilor_name"])))

    grp_df = (
        sub_df.group_by("group")
        .agg(
            councilors_count=pl.col("councilor_key").n_unique().cast(pl.Int64),
            total_votes=pl.len().cast(pl.Int64),
            votes_absent=(pl.col("status") == "NEPRITOMNY").sum().cast(pl.Int64),
            votes_not_voting=(pl.col("status") == "NEHLASOVAL").sum().cast(pl.Int64),
        )
        .to_dicts()
    )

    groups: list[dict[str, object]] = []
    for row in grp_df:
        total = int(row["total_votes"])
        absent = int(row["votes_absent"])
        not_voting = int(row["votes_not_voting"])
        absences = (absent + not_voting) if absence_mode == "abs0n" else absent
        rate = (total - absences) / total if total > 0 else 0.0
        gname = str(row["group"] or "(nezaradený)")
        groups.append(
            {
                "group": gname,
                "group_key": slugify(gname),
                "councilors_count": int(row["councilors_count"]),
                "total_votes": total,
                "absences": absences,
                "participation_rate": round(rate, 6),
            }
        )
    groups.sort(key=lambda g: (-float(g["participation_rate"]), str(g["group"])))

    return {
        "term_id": term_id,
        "generated_at_utc": generated_at_utc,
        "window": window_meta,
        "absence_mode": absence_mode,
        "total_votes_in_window": total_votes_in_window,
        "sessions_in_window": sessions_in_window,
        "councilors": councilors,
        "groups": groups,
    }


def build_site_data(
    processed_root: Path,
    out_assets_data_dir: Path,
    *,
    recent_votes_per_councilor: int | None = None,
) -> dict[str, object]:
    """Build browser-ready JSON bundles for all jurisdictions."""
    out_assets_data_dir.mkdir(parents=True, exist_ok=True)
    generated_at_utc = datetime.now(UTC).isoformat()
    jurisdictions_index: list[dict[str, object]] = []

    for j in all_jurisdictions():
        proc_dir = processed_root / j.slug
        meta_path = proc_dir / "metadata.json"
        entry = j.as_dict()

        if not meta_path.exists():
            entry["has_data"] = False
            entry["summary"] = None
            jurisdictions_index.append(entry)
            continue

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cv_df = pl.read_ndjson(
            proc_dir / "councilor_votes.jsonl",
            schema_overrides={
                "jurisdiction_slug": pl.Utf8,
                "term_id": pl.Utf8,
                "session_id": pl.Utf8,
                "session_date": pl.Utf8,
                "session_title": pl.Utf8,
                "vote_id": pl.Utf8,
                "vote_number": pl.Int64,
                "vote_title": pl.Utf8,
                "agenda_item": pl.Utf8,
                "material_url": pl.Utf8,
                "minutes_url": pl.Utf8,
                "resolutions_url": pl.Utf8,
                "vote_source_url": pl.Utf8,
                "councilor_key": pl.Utf8,
                "councilor_name": pl.Utf8,
                "group": pl.Utf8,
                "status": pl.Utf8,
            },
        )
        sessions_df = pl.read_ndjson(
            proc_dir / "sessions.jsonl",
            schema_overrides={
                "jurisdiction_slug": pl.Utf8,
                "session_id": pl.Utf8,
                "term_id": pl.Utf8,
                "session_number": pl.Utf8,
                "session_date": pl.Utf8,
                "title": pl.Utf8,
                "source_url": pl.Utf8,
                "minutes_url": pl.Utf8,
                "resolutions_url": pl.Utf8,
                "video_url": pl.Utf8,
                "votes_count": pl.Int64,
            },
        )
        terms = [str(t) for t in meta.get("terms", []) if t]

        if not terms or cv_df.is_empty():
            entry["has_data"] = False
            entry["summary"] = None
            jurisdictions_index.append(entry)
            continue

        j_out_dir = out_assets_data_dir / j.slug
        default_term = terms[0]

        _write_json(
            j_out_dir / "manifest.json",
            {
                "schema_version": int(meta.get("schema_version") or 1),
                "jurisdiction": j.as_dict(),
                "last_updated_utc": meta.get("last_updated_utc"),
                "terms": terms,
                "default_term_id": default_term,
            },
        )

        for term_id in terms:
            term_cv = cv_df.filter(pl.col("term_id") == term_id)
            term_sessions = (
                sessions_df.filter((pl.col("term_id") == term_id) & (pl.col("votes_count") > 0))
                .sort(["session_date", "session_id"], descending=[True, True], nulls_last=True)
                .to_dicts()
            )
            term_dir = j_out_dir / "terms" / term_id

            for window in WINDOWS:
                for absence_mode in ABSENCE_MODES:
                    ov = _compute_overview(
                        term_cv,
                        term_id=term_id,
                        window=window,
                        absence_mode=absence_mode,
                        generated_at_utc=generated_at_utc,
                    )
                    _write_json(term_dir / f"overview_{window}_{absence_mode}.json", ov)

            _write_json(
                term_dir / "sessions.json",
                {
                    "term_id": term_id,
                    "generated_at_utc": generated_at_utc,
                    "sessions": term_sessions,
                },
            )

            # Build per-councilor detail bundles with direct source URLs for every vote
            sorted_cv = term_cv.sort(
                ["session_date", "vote_number"], descending=[True, True], nulls_last=True
            )
            for (ckey,), grp in sorted_cv.group_by(["councilor_key"], maintain_order=True):
                rows = grp.to_dicts()
                first = rows[0]
                total = len(rows)
                counts = {
                    "ZA": sum(1 for r in rows if r["status"] == "ZA"),
                    "PROTI": sum(1 for r in rows if r["status"] == "PROTI"),
                    "ZDRZAL_SA": sum(1 for r in rows if r["status"] == "ZDRZAL_SA"),
                    "NEHLASOVAL": sum(1 for r in rows if r["status"] == "NEHLASOVAL"),
                    "NEPRITOMNY": sum(1 for r in rows if r["status"] == "NEPRITOMNY"),
                }
                vote_slice = (
                    rows[:recent_votes_per_councilor]
                    if recent_votes_per_councilor is not None
                    else rows
                )
                recent = [
                    {
                        "session_id": r["session_id"],
                        "session_date": r["session_date"],
                        "session_title": r["session_title"],
                        "vote_number": r["vote_number"],
                        "vote_title": r["vote_title"],
                        "agenda_item": r.get("agenda_item"),
                        "material_url": r.get("material_url"),
                        "minutes_url": r.get("minutes_url"),
                        "resolutions_url": r.get("resolutions_url"),
                        "status": r["status"],
                        "source_url": r["vote_source_url"],
                    }
                    for r in vote_slice
                ]
                _write_json(
                    term_dir / "councilors" / f"{ckey}.json",
                    {
                        "term_id": term_id,
                        "councilor_key": ckey,
                        "councilor_name": first["councilor_name"],
                        "group": first["group"],
                        "total_votes": total,
                        "counts": counts,
                        "recent_votes": recent,
                    },
                )

        entry["has_data"] = True
        entry["summary"] = {
            "sessions_with_votes": meta.get("sessions_with_votes", 0),
            "votes_total": meta.get("votes_total", 0),
            "default_term_id": default_term,
            "last_updated_utc": meta.get("last_updated_utc"),
        }
        jurisdictions_index.append(entry)

    index_payload = {
        "generated_at_utc": generated_at_utc,
        "default_jurisdiction": next(
            (j["slug"] for j in jurisdictions_index if j.get("has_data")), "trnava"
        ),
        "jurisdictions": jurisdictions_index,
    }
    _write_json(out_assets_data_dir / "jurisdictions.json", index_payload)
    return index_payload
