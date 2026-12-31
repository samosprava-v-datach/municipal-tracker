from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import polars as pl

from .processing import UNKNOWN_GROUP, slugify
from .registry import all_jurisdictions

WINDOWS = ("full", "180d")
# A new term enters the comparison of jurisdictions once it has this many sessions.
MIN_COMPARE_SESSIONS = 5
ABSENCE_MODES = ("abs0n", "abs0")
ACTIVE_VOTE_STATUSES = {"ZA", "PROTI", "ZDRZAL_SA"}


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
        # The page shows this as the range of the counted sessions
        first = min(d for d in dates if d >= cutoff)
        return filtered, {"key": "180d", "from_date": first, "to_date": max_date_str}

    return df, {"key": "full", "from_date": min_date_str, "to_date": max_date_str}


def _compute_session_trends(sub_df: pl.DataFrame, absence_mode: str) -> list[dict[str, object]]:
    if sub_df.is_empty():
        return []

    rows = (
        sub_df.group_by("session_id")
        .agg(
            session_date=pl.col("session_date").first(),
            session_title=pl.col("session_title").first(),
            votes_count=pl.col("vote_id").n_unique().cast(pl.Int64),
            councilors_count=pl.col("councilor_key").n_unique().cast(pl.Int64),
            total_records=pl.len().cast(pl.Int64),
            votes_absent=(pl.col("status") == "NEPRITOMNY").sum().cast(pl.Int64),
            votes_not_voting=(pl.col("status") == "NEHLASOVAL").sum().cast(pl.Int64),
        )
        .sort(["session_date", "session_id"], descending=[False, False], nulls_last=True)
        .to_dicts()
    )

    trends: list[dict[str, object]] = []
    for row in rows:
        total = int(row["total_records"])
        absent = int(row["votes_absent"])
        not_voting = int(row["votes_not_voting"])
        absences = (absent + not_voting) if absence_mode == "abs0n" else absent
        rate = (total - absences) / total if total > 0 else 0.0
        trends.append(
            {
                "session_id": row["session_id"],
                "session_date": row["session_date"],
                "title": row["session_title"],
                "votes_count": int(row["votes_count"]),
                "councilors_count": int(row["councilors_count"]),
                "participation_rate": round(rate, 6),
            }
        )
    return trends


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
            "session_trends": [],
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
        group_name = str(row["group"] or UNKNOWN_GROUP)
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
        gname = str(row["group"] or UNKNOWN_GROUP)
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

    session_trends = _compute_session_trends(sub_df, absence_mode)

    return {
        "term_id": term_id,
        "generated_at_utc": generated_at_utc,
        "window": window_meta,
        "absence_mode": absence_mode,
        "total_votes_in_window": total_votes_in_window,
        "sessions_in_window": sessions_in_window,
        "councilors": councilors,
        "groups": groups,
        "session_trends": session_trends,
    }


def _compute_voting_alignment(
    term_cv: pl.DataFrame,
    *,
    top_n: int = 5,
) -> dict[str, dict[str, object]]:
    """Compute pairwise voting agreement on contested (non-unanimous) votes per councilor."""
    if term_cv.is_empty():
        return {}

    active_df = term_cv.filter(pl.col("status").is_in(list(ACTIVE_VOTE_STATUSES)))
    if active_df.is_empty():
        return {}

    councilor_info: dict[str, tuple[str, str]] = {}
    votes_by_id: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for row in active_df.select(
        ["vote_id", "councilor_key", "councilor_name", "group", "status"]
    ).iter_rows():
        vid, ckey, cname, grp, st = row
        councilor_info.setdefault(ckey, (cname, grp or UNKNOWN_GROUP))
        votes_by_id[vid].append((ckey, st))

    # Keep only contested votes (at least 2 distinct active choices among councilors)
    contested_votes: list[list[tuple[str, str]]] = [
        recs for recs in votes_by_id.values() if len({st for _, st in recs}) >= 2
    ]
    contested_total = len(contested_votes)
    if contested_total == 0:
        return {
            ckey: {"contested_votes_total": 0, "allies": [], "opponents": []}
            for ckey in councilor_info
        }

    shared_counts: dict[tuple[str, str], int] = defaultdict(int)
    same_counts: dict[tuple[str, str], int] = defaultdict(int)

    for recs in contested_votes:
        n = len(recs)
        for i in range(n):
            k1, s1 = recs[i]
            for j in range(i + 1, n):
                k2, s2 = recs[j]
                pair = (k1, k2) if k1 < k2 else (k2, k1)
                shared_counts[pair] += 1
                if s1 == s2:
                    same_counts[pair] += 1

    min_shared = 5 if contested_total >= 10 else 1
    neighbors: dict[str, list[dict[str, object]]] = defaultdict(list)

    for (k1, k2), shared in shared_counts.items():
        if shared < min_shared:
            continue
        same = same_counts.get((k1, k2), 0)
        rate = round(same / shared, 4)
        n1, g1 = councilor_info[k1]
        n2, g2 = councilor_info[k2]
        neighbors[k1].append(
            {
                "councilor_key": k2,
                "councilor_name": n2,
                "group": g2,
                "agreement_rate": rate,
                "same_votes": same,
                "shared_votes": shared,
            }
        )
        neighbors[k2].append(
            {
                "councilor_key": k1,
                "councilor_name": n1,
                "group": g1,
                "agreement_rate": rate,
                "same_votes": same,
                "shared_votes": shared,
            }
        )

    result: dict[str, dict[str, object]] = {}
    # Everybody, also people who never voted: the total describes the term, not the person
    for ckey in term_cv.get_column("councilor_key").unique().to_list():
        peers = neighbors.get(ckey, [])
        allies = sorted(
            (p for p in peers if p["same_votes"]),
            key=lambda p: (
                -float(p["agreement_rate"]),
                -int(p["shared_votes"]),
                str(p["councilor_name"]),
            ),
        )[:top_n]
        opponents = sorted(
            (p for p in peers if p["same_votes"] != p["shared_votes"]),
            key=lambda p: (
                float(p["agreement_rate"]),
                -int(p["shared_votes"]),
                str(p["councilor_name"]),
            ),
        )[:top_n]
        result[ckey] = {
            "contested_votes_total": contested_total,
            "min_shared_votes": min_shared,
            "compared_councilors": len(peers),
            "allies": allies,
            "opponents": opponents,
        }
    return result


def _compute_votes_bundle(
    term_cv: pl.DataFrame, *, term_id: str, generated_at_utc: str
) -> dict[str, object]:
    """Build term-level votes index for topic search and controversial votes ranking."""
    if term_cv.is_empty():
        return {
            "term_id": term_id,
            "generated_at_utc": generated_at_utc,
            "total_votes": 0,
            "contested_votes_count": 0,
            "votes": [],
        }

    by_vote: dict[str, dict[str, object]] = {}
    for row in term_cv.iter_rows(named=True):
        vid = str(row["vote_id"])
        entry = by_vote.get(vid)
        if entry is None:
            entry = {
                "vote_id": vid,
                "session_id": row["session_id"],
                "session_date": row["session_date"],
                "session_title": row["session_title"],
                "vote_number": int(row["vote_number"] or 0),
                "vote_title": row["vote_title"],
                "agenda_item": row.get("agenda_item"),
                "source_url": row["vote_source_url"],
                "material_url": row.get("material_url"),
                "minutes_url": row.get("minutes_url"),
                "resolutions_url": row.get("resolutions_url"),
                "for_count": 0,
                "against_count": 0,
                "abstain_count": 0,
                "not_voting_count": 0,
                "absent_count": 0,
                "against_councilors": [],
                "abstain_councilors": [],
            }
            by_vote[vid] = entry

        st = str(row["status"])
        if st == "ZA":
            entry["for_count"] = int(entry["for_count"]) + 1
        elif st == "PROTI":
            entry["against_count"] = int(entry["against_count"]) + 1
            entry["against_councilors"].append(
                {"key": row["councilor_key"], "name": row["councilor_name"]}
            )
        elif st == "ZDRZAL_SA":
            entry["abstain_count"] = int(entry["abstain_count"]) + 1
            entry["abstain_councilors"].append(
                {"key": row["councilor_key"], "name": row["councilor_name"]}
            )
        elif st == "NEHLASOVAL":
            entry["not_voting_count"] = int(entry["not_voting_count"]) + 1
        elif st == "NEPRITOMNY":
            entry["absent_count"] = int(entry["absent_count"]) + 1

    votes_list: list[dict[str, object]] = []
    contested_count = 0
    for entry in by_vote.values():
        f_cnt = int(entry["for_count"])
        a_cnt = int(entry["against_count"])
        ab_cnt = int(entry["abstain_count"])
        active = f_cnt + a_cnt + ab_cnt
        dissent = a_cnt + ab_cnt
        # At least two different choices, as in _compute_voting_alignment
        entry["contested"] = sum(n > 0 for n in (f_cnt, a_cnt, ab_cnt)) >= 2
        contested_count += entry["contested"]
        if active > 0 and dissent > 0:
            dissent_ratio = round(dissent / active, 4)
            # Peaks at 1.0 when split 50/50 between ZA and (PROTI + ZDRZAL_SA)
            controversy_score = round(1.0 - abs(f_cnt - dissent) / active, 4)
        else:
            dissent_ratio = 0.0
            controversy_score = 0.0
        entry["dissent_ratio"] = dissent_ratio
        entry["controversy_score"] = controversy_score
        votes_list.append(entry)

    votes_list.sort(
        key=lambda v: (str(v.get("session_date") or ""), int(v.get("vote_number") or 0)),
        reverse=True,
    )
    return {
        "term_id": term_id,
        "generated_at_utc": generated_at_utc,
        "total_votes": len(votes_list),
        "contested_votes_count": contested_count,
        "votes": votes_list,
    }


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def build_site_data(
    processed_root: Path,
    out_assets_data_dir: Path,
) -> dict[str, object]:
    """Build browser-ready JSON bundles for all jurisdictions."""
    out_assets_data_dir.mkdir(parents=True, exist_ok=True)
    generated_at_utc = datetime.now(UTC).isoformat()
    jurisdictions_index: list[dict[str, object]] = []
    medians: dict[str, dict[str, float | None]] = {}  # typical attendance by council and term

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
        terms = [str(t) for t in meta.get("terms", []) if t]
        if not terms or int(meta.get("councilor_votes_total") or 0) == 0:
            entry["has_data"] = False
            entry["summary"] = None
            jurisdictions_index.append(entry)
            continue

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
        stale = set((j_out_dir / "terms").rglob("*.json"))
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

        def _write_term_json(path: Path, payload: object) -> None:
            _write_json(path, payload)
            stale.discard(path)

        term_overviews_full: dict[str, dict[str, object]] = {}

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
                    _write_term_json(term_dir / f"overview_{window}_{absence_mode}.json", ov)
                    if window == "full" and absence_mode == "abs0n":
                        term_overviews_full[term_id] = ov

            _write_term_json(
                term_dir / "sessions.json",
                {
                    "term_id": term_id,
                    "generated_at_utc": generated_at_utc,
                    "sessions": term_sessions,
                },
            )

            votes_bundle = _compute_votes_bundle(
                term_cv,
                term_id=term_id,
                generated_at_utc=generated_at_utc,
            )
            _write_term_json(term_dir / "votes.json", votes_bundle)

            alignment_by_councilor = _compute_voting_alignment(term_cv)

            # Build per-councilor detail bundles with direct source URLs + voting alignment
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
                _write_term_json(
                    term_dir / "councilors" / f"{ckey}.json",
                    {
                        "term_id": term_id,
                        "councilor_key": ckey,
                        "councilor_name": first["councilor_name"],
                        "group": first["group"],
                        "total_votes": total,
                        "counts": counts,
                        "alignment": alignment_by_councilor.get(
                            ckey,
                            {"contested_votes_total": 0, "allies": [], "opponents": []},
                        ),
                        # Titles, dates and links of the votes are in votes.json
                        "vote_statuses": {r["vote_id"]: r["status"] for r in rows},
                    },
                )

        # Drop bundles of councilors or terms that are no longer in the data
        for path in stale:
            path.unlink()

        medians[j.slug] = {
            term: _median([float(c["participation_rate"]) for c in ov["councilors"]])
            for term, ov in term_overviews_full.items()
        }
        # The page of a council opens on the newest term that has enough sessions
        compare_term = next(
            (
                t
                for t in terms
                if int(term_overviews_full[t]["sessions_in_window"]) >= MIN_COMPARE_SESSIONS
            ),
            default_term,
        )
        comp_ov = term_overviews_full[compare_term]
        comp_rates = [float(c["participation_rate"]) for c in comp_ov["councilors"]]
        med_rate = medians[j.slug][compare_term]
        avg_rate = sum(comp_rates) / len(comp_rates) if comp_rates else None

        entry["has_data"] = True
        entry["summary"] = {
            "sessions_with_votes": meta.get("sessions_with_votes", 0),
            "votes_total": meta.get("votes_total", 0),
            "default_term_id": default_term,
            "compare_term_id": compare_term,
            "compare_sessions": comp_ov["sessions_in_window"],
            "compare_votes": comp_ov["total_votes_in_window"],
            "compare_councilors": len(comp_rates),
            "median_participation": round(med_rate, 6) if med_rate is not None else None,
            "avg_participation": round(avg_rate, 6) if avg_rate is not None else None,
            "latest_session_date": comp_ov["window"].get("to_date"),
            "last_updated_utc": meta.get("last_updated_utc"),
        }
        jurisdictions_index.append(entry)

    # Councils reach their fifth session at different times. Lists that rank them use the newest
    # term that all of them have reached.
    with_data = [j for j in jurisdictions_index if j["has_data"]]
    common_term = min((j["summary"]["compare_term_id"] for j in with_data), default=None)
    for j in with_data:
        j["summary"]["common_median_participation"] = round(medians[j["slug"]][common_term], 6)

    index_payload = {
        "generated_at_utc": generated_at_utc,
        "common_term_id": common_term,
        "default_jurisdiction": next(
            (j["slug"] for j in jurisdictions_index if j.get("has_data")), "trnava"
        ),
        "jurisdictions": jurisdictions_index,
    }
    _write_json(out_assets_data_dir / "jurisdictions.json", index_payload)
    return index_payload
