from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import polars as pl

from .registry import get_jurisdiction

SCHEMA_VERSION = 1

TITLES_RE = re.compile(
    r"(?-i:\b(?:[A-Z]\.\s?){2,}(?:[A-Z]\b\.?)?)"  # B.S.B.A., LL.M. is covered below
    r"|\b(?:mgr|mrg|mmag|mag|ing|phd|mudr|mddr|mvdr|judr|rndr|phdr|paeddr|paedr|pddr|thdr|rsdr"
    r"|bc|doc|dac|prof|dr|csc|mba|dba|mpa|mph|mha|msc|mphil|mjur|ll|m|arch|art|dis|(?-i:MA|et))\b\.?",
    re.I,
)
# The source does not state the group for that term; officially unaffiliated councilors
# have a group of their own, e.g. "Nezaradení"
UNKNOWN_GROUP = "(neuvedené)"

# Other names of the same person, after a change of surname or a typo in the official record:
# other name key -> name to use
COUNCILOR_ALIASES: dict[str, dict[str, str]] = {
    "nsk": {
        "holeckova-martina": "Bajo Holečková Martina",
        "ildiko-korosi": "Agócs Kőrösi Ildikó",
    },
    "presov": {"tkackova-zuzana": "Zuzana Tkáčová"},  # typo in vote 30 of 25 March 2021
    "zilina": {"filipova-jana": "Mgr. Jana Barčák Filipová"},
}

# Councils that write "Surname Firstname" in all ballots, and those that do so in their lists of
# councilors too. The last word is the given name: no councilor there has two of them.
SURNAME_FIRST_BALLOTS = {"bratislava", "nsk", "trnava"}
SURNAME_FIRST_LISTS = {"bratislava", "nsk"}
# "Hudáč Juraj, Ing.": only reports sorted by surname put these degrees behind the name
SURNAME_FIRST_RE = re.compile(r",[^,]*\b(?:Bc|Ing|Mgr|doc|prof|[A-Za-z]{2,5}Dr)\.?$")
# Shown names that cannot be read from the sources: name key -> name
SHOWN_NAMES: dict[str, dict[str, str]] = {
    # "Mag" is a part of the surname here, not a degree:
    # https://www.bbsk.sk/storage/app/media/dokumenty/zastupite%C4%BEstvo/oznamenia-verejnych-funkcionarov/2025/2025-mag-fodor.pdf
    "bbsk": {"eniko-fodor": "Enikö Mag Fodor"},
    # Degrees that TITLES_RE does not know. Adding them there would change the keys of these people.
    "psk": {"artd-bochna-juraj": "Juraj Bochňa"},
    "tsk": {"bakova-efogebcog-zuzana": "Zuzana Baková"},
    # A typo in the list of councilors, all ballots have "Árpád"
    "ttsk": {"arpad-ersek": "Árpád Érsek"},
}


# Groups that the source does not state right: term -> group -> people. The page of councilors of
# Trnava has only the current districts. Results of 2022: https://www.trnava.sk/aktualita/12171/
COUNCILOR_GROUPS: dict[str, dict[str, dict[str, str]]] = {
    "trnava": {
        "2022-2026": {
            "Volebný obvod č. 1: Trnava – stred": (
                "Branislav Baroš, Katarína Ďurková, Milan Sokolovský, Marcel Krajčo, Juraj Novota"
            ),
            "Volebný obvod č. 2: Trnava – západ": (
                "Matej Lančarič, Tibor Pekarčík, Gabriela Cabanová, Andrej Farkaš, Martin Uhlík, "
                "Ivan Kopčík, Marián Schwarz"
            ),
            # Pavol Hluchý took the seat of Marek Neštický
            "Volebný obvod č. 3: Trnava – sever": (
                "Vladimír Ekhardt, Marek Neštický, Branislav Kramár, Ľubica Horváthová, "
                "Juraj Baďura, Juraj Fuzák, Richard Sládek, Pavol Hluchý"
            ),
            "Volebný obvod č. 4: Trnava – východ": (
                "Eva Nemčovská, Dušan Zaťko, Šimon Štefunko, Marián Galbavý, Ondrej Štefánik, "
                "Jozef Šúst"
            ),
            "Volebný obvod č. 5 Trnava – juh": (
                "Tatiana Vavrová, Rastislav Mráz, Stanislav Hric, Miloš Krištofík, Jaroslav Holeček"
            ),
            "Volebný obvod č. 6 Trnava – Modranka": "Juraj Šarmír",
        }
    },
    # They left their club during the term, and the open data keep the club of the first sessions.
    # Attendance of 5 October 2026:
    # https://www.kosice.sk/mesto/samosprava/mestske-zastupitelstvo/2022-2026/zasadnutie/39
    "kosice": {"2022-2026": {"Nezaradení": "Tibor Bačinský, Marcel Vrchota"}},
    # The source has "Nezávislá poslankyňa" for her, the same group as the others
    "nsk": {"2022-2026": {"Nezávislý poslanec": "Marta Balážová"}},
}
# Councilors whom the source lists as absent or not voting before they took the oath: the date and
# number of the last vote before it, according to the minutes or resolutions of the council.
LAST_VOTE_BEFORE_OATH: dict[str, dict[str, tuple[str, int]]] = {
    "bbsk": {
        "Ján Beljak": ("2022-12-19", 5),
        "Viera Dubačová": ("2022-12-19", 5),
        "Elena Kaliská": ("2026-11-16", 3),
        "David Kapusta": ("2026-11-16", 3),
    },
    "bratislava": {
        "Igor Polakovič": ("2018-12-19", 11),
        "Drahan Petrovič": ("2020-09-24", 10),
    },
    "bsk": {
        "Mária Kisková": ("2018-01-26", 3),
        "Peter Cmorej": ("2022-12-16", 3),
        "Martin Smeja": ("2022-12-16", 3),
        "Peter Švaral": ("2022-12-16", 3),
        "Oskar Dvořák": ("2026-12-04", 3),
        "Ľuboslav Farkaš": ("2026-12-04", 3),
        "Jozef Krúpa": ("2026-12-04", 3),
        "Natália Nash": ("2026-12-04", 3),
        "Michal Sabo": ("2026-12-04", 3),
    },
    "ksk": {"Dušan Tomaško": ("2026-11-20", 4)},
    "trnava": {
        "Vladimír Ekhardt": ("2018-11-21", 6),
        "Juraj Fuzák": ("2022-12-13", 2),
        "Tibor Pekarčík": ("2022-12-13", 2),
        "Pavol Hluchý": ("2023-11-02", 4),
    },
    "ttsk": {
        "László Miklós": ("2016-10-19", 1),
        "Klaudia Zríniová": ("2025-11-12", 2),
    },
    "zsk": {
        "Magdaléna Zmarzláková": ("2024-02-26", 3),
        "Ján Blcháč": ("2026-12-14", 17),  # had not taken the oath by the end of the session
    },
}
# Tests of the voting device and checks of who is present are in the records of votes, but nobody
# decides anything in them. "Prezentácia projektu ..." is a real vote.
NOT_A_VOTE_RE = re.compile(
    r"\bskus(?:ka|obne) hlasova|^prezen(?:cia|tacia)(?: poslancov)?(?: [/–-] .*)?$"
    # Bratislava, several times until enough councilors are in the room: "2. prezenčné hlasovanie"
    r"|^(?:\d\. )?(?:prezenc|kontroln)\w+ hlasovan|^kontrola uznasaniaschopnosti"
)
# Bullets of symbol fonts have codes that no other font can show
SYMBOL_FONT_RE = re.compile("[\uf000-\uf8ff]")


def strip_diacritics(value: str) -> str:
    nfkd = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def slugify(value: str) -> str:
    s = strip_diacritics(value).casefold()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return re.sub(r"-{2,}", "-", s).strip("-") or "unknown"


def name_token_key(name: str) -> str:
    """Canonical order-independent key for matching 'Surname Firstname' and 'Firstname Surname'."""
    cleaned = TITLES_RE.sub(" ", name)
    cleaned = strip_diacritics(cleaned).casefold()
    tokens = sorted(re.findall(r"[a-z]+", cleaned))
    return "-".join(tokens) if tokens else slugify(name)


def _plain_name(name: str, *, surname_first: bool) -> str:
    """Return "Firstname Surname" without degrees."""
    words = re.sub(r"[,;.]", " ", TITLES_RE.sub(" ", name)).split()
    if surname_first:
        words = [*words[-1:], *words[:-1]]
    return " ".join(words) or name


def _shown_names(slug: str, sessions: list[dict], listed: list[str]) -> dict[str, str]:
    """Choose one form of the name for each person of a council: name key -> name.

    `listed` holds the names in councilors.json. They come first, then the most frequent spelling
    in the ballots. Degrees are left out, because the sources state them only sometimes, change
    them over the years and attach some to the wrong person.
    """
    ballots: dict[str, Counter[str]] = defaultdict(Counter)
    for s in sessions:
        for v in s.get("votes") or []:
            names = [str(r.get("councilor_name") or "").strip() for r in v["records"]]
            by_surname = sum(bool(SURNAME_FIRST_RE.search(n)) for n in names)
            surname_first = slug in SURNAME_FIRST_BALLOTS or by_surname * 2 > len(names)
            for name in filter(None, names):
                ballots[name_token_key(name)][_plain_name(name, surname_first=surname_first)] += 1

    official: dict[str, set[str]] = defaultdict(set)
    for name in listed:
        plain = _plain_name(name, surname_first=slug in SURNAME_FIRST_LISTS)
        official[name_token_key(name)].add(plain)

    shown = {
        key: max(
            official.get(key) or counts,
            key=lambda n: (counts[n], sum(not ch.isascii() for ch in n), n),
        )
        for key, counts in ballots.items()
    }
    return shown | SHOWN_NAMES.get(slug, {})


def _known_groups(slug: str) -> dict[tuple[str, str], str]:
    return {
        (name_token_key(name), term): group
        for term, groups in COUNCILOR_GROUPS.get(slug, {}).items()
        for group, names in groups.items()
        for name in names.split(", ")
    }


def _apply_aliases(slug: str, sessions: list[dict]) -> None:
    """List each person under one name in all sessions."""
    aliases = COUNCILOR_ALIASES.get(slug)
    if not aliases:
        return
    for s in sessions:
        for v in s.get("votes") or []:
            for r in v["records"]:
                name = r["councilor_name"]
                r["councilor_name"] = aliases.get(name_token_key(name), name)


def _drop_records_before_oath(slug: str, sessions: list[dict]) -> None:
    """Remove absences of elected people who were not councilors yet, in the term of the oath."""
    oaths = {name_token_key(n): last for n, last in LAST_VOTE_BEFORE_OATH.get(slug, {}).items()}
    if not oaths:
        return
    terms = {s["session_date"]: s["term_id"] for s in sessions}
    for s in sessions:
        for v in s.get("votes") or []:
            now = (s["session_date"], v["vote_number"])
            v["records"] = [
                r
                for r in v["records"]
                if r["status"] not in ("NEPRITOMNY", "NEHLASOVAL")
                or not (last := oaths.get(name_token_key(r["councilor_name"])))
                or now > last
                or terms.get(last[0]) != s["term_id"]
            ]


def _load_councilor_lookup(raw_dir: Path) -> dict[tuple[str, str | None], dict[str, str | None]]:
    """Index councilors.json by (name key, term)."""
    path = raw_dir / "councilors.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    lookup: dict[tuple[str, str | None], dict[str, str | None]] = {}
    for c in data.get("councilors", []):
        full_name = str(c.get("full_name") or "").strip()
        if not full_name:
            continue
        entry = {
            "full_name": full_name,
            "group": c.get("group"),
            "email": c.get("email"),
            "source_url": c.get("source_url"),
        }
        lookup[name_token_key(full_name), c.get("term_id")] = entry
    return lookup


def _session_order(session: dict) -> tuple[str, int, str]:
    number = re.search(r"\d+", session.get("session_number") or "")
    return (
        session.get("session_date") or "",
        int(number.group()) if number else 0,
        str(session["session_id"]),
    )


def _drop_absences_before_first_ballot(votes: list[dict], newcomers: set[str]) -> None:
    """Remove derived absences of people who may have taken the oath during the session."""
    waiting = newcomers & {
        name_token_key(r["councilor_name"])
        for v in votes
        for r in v["records"]
        if r["status"] != "NEPRITOMNY"
    }
    for v in votes:
        waiting -= {
            name_token_key(r["councilor_name"]) for r in v["records"] if r["status"] != "NEPRITOMNY"
        }
        if not waiting:
            return
        v["records"] = [
            r for r in v["records"] if name_token_key(r["councilor_name"]) not in waiting
        ]


def _add_whole_session_absences(sessions: list[dict]) -> None:
    """Record councilors who missed an entire session, for sources that list only those present.

    Within a term, a councilor counts as a member from the first to the last session they appear
    in, so people who joined or left mid-term are not reported absent outside their mandate.
    Who joined during a session is not reported absent before their first ballot in it.
    """
    by_term: dict[object, list[dict]] = {}
    for s in sessions:
        if s.get("votes"):
            by_term.setdefault(s.get("term_id"), []).append(s)

    for term_sessions in by_term.values():
        term_sessions.sort(key=_session_order)
        rosters = [
            {
                name_token_key(r["councilor_name"]): r["councilor_name"]
                for v in s["votes"]
                for r in v["records"]
            }
            for s in term_sessions
        ]
        names: dict[str, str] = {}
        first: dict[str, int] = {}
        last: dict[str, int] = {}
        for i, roster in enumerate(rosters):
            for key, name in roster.items():
                names[key] = name
                first.setdefault(key, i)
                last[key] = i
        for i, (s, roster) in enumerate(zip(term_sessions, rosters)):
            if not s.get("absences_inferred"):
                continue
            if i:
                newcomers = {key for key in roster if first[key] == i}
                _drop_absences_before_first_ballot(s["votes"], newcomers)
            absent = [
                {"councilor_name": name, "status": "NEPRITOMNY", "raw_status": "Neprítomný"}
                for key, name in sorted(names.items())
                if key not in roster and first[key] < i < last[key]
            ]
            for v in s["votes"]:
                v["records"].extend(absent)


def _write_jsonl(path: Path, df: pl.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.write_ndjson(path)


def _read_sessions(slug: str, raw_dir: Path) -> list[dict]:
    files = sorted((raw_dir / "sessions").glob("*.json"))
    sessions = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    for s in sessions:
        s["votes"] = [
            v
            for v in s.get("votes") or []
            if not NOT_A_VOTE_RE.search(strip_diacritics(v.get("title") or "").casefold())
        ]
    _apply_aliases(slug, sessions)
    return sessions


def _correct_absences(slug: str, sessions: list[dict]) -> None:
    _add_whole_session_absences(sessions)
    _drop_records_before_oath(slug, sessions)


def load_sessions(slug: str, raw_dir: Path) -> list[dict]:
    """Load the collected sessions, with one name key per person and with derived absences."""
    sessions = _read_sessions(slug, raw_dir)
    _correct_absences(slug, sessions)
    return sessions


def _last_collected_utc(raw_dir: Path) -> str | None:
    """Time of the last successful collection; a portal that fails keeps its earlier time."""
    path = raw_dir / "_state.json"
    return json.loads(path.read_text(encoding="utf-8"))["last_run_utc"] if path.exists() else None


def process_jurisdiction(slug: str, raw_root: Path, processed_root: Path) -> dict[str, object]:
    """Transform data/raw/<slug>/ into analysis-ready JSONL tables under data/processed/<slug>/."""
    jurisdiction = get_jurisdiction(slug)
    raw_dir = raw_root / slug
    out_dir = processed_root / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    councilor_lookup = _load_councilor_lookup(raw_dir)
    known_groups = _known_groups(slug)

    session_rows: list[dict[str, object]] = []
    vote_rows: list[dict[str, object]] = []
    councilor_vote_rows: list[dict[str, object]] = []
    warnings_count = 0

    sessions = _read_sessions(slug, raw_dir)
    # Before the derived absences: they copy names between votes with a different word order
    shown_names = _shown_names(
        slug, sessions, [str(c["full_name"]) for c in councilor_lookup.values()]
    )
    _correct_absences(slug, sessions)

    for sdata in sessions:
        votes = sdata.get("votes") or []
        warnings_count += len(sdata.get("warnings") or [])

        session_id = str(sdata["session_id"])
        term_id = str(sdata.get("term_id") or "unknown")
        session_date = sdata.get("session_date")
        session_title = str(sdata.get("title") or "")
        session_url = str(sdata.get("source_url") or "")

        session_rows.append(
            {
                "jurisdiction_slug": slug,
                "session_id": session_id,
                "term_id": term_id,
                "session_number": sdata.get("session_number"),
                "session_date": session_date,
                "title": session_title,
                "source_url": session_url,
                "minutes_url": sdata.get("minutes_url"),
                "resolutions_url": sdata.get("resolutions_url"),
                "video_url": sdata.get("video_url"),
                "votes_count": len(votes),
            }
        )

        for v in votes:
            records = v.get("records") or []
            status_counts = {"ZA": 0, "PROTI": 0, "ZDRZAL_SA": 0, "NEHLASOVAL": 0, "NEPRITOMNY": 0}
            for rec in records:
                st = str(rec.get("status") or "")
                if st in status_counts:
                    status_counts[st] += 1

            vote_id = str(v["vote_id"])
            vote_title = SYMBOL_FONT_RE.sub("•", str(v.get("title") or ""))
            agenda_item = v.get("agenda_item")
            if agenda_item:
                agenda_item = SYMBOL_FONT_RE.sub("•", agenda_item)
            material_url = v.get("material_url")
            vote_url = str(v.get("source_url") or session_url)
            vote_number = int(v.get("vote_number") or 0)

            vote_rows.append(
                {
                    "jurisdiction_slug": slug,
                    "vote_id": vote_id,
                    "session_id": session_id,
                    "term_id": term_id,
                    "session_date": session_date,
                    "session_title": session_title,
                    "vote_number": vote_number,
                    "title": vote_title,
                    "agenda_item": agenda_item,
                    "material_url": material_url,
                    "result": v.get("result"),
                    "for_count": status_counts["ZA"],
                    "against_count": status_counts["PROTI"],
                    "abstain_count": status_counts["ZDRZAL_SA"],
                    "not_voting_count": status_counts["NEHLASOVAL"],
                    "absent_count": status_counts["NEPRITOMNY"],
                    "present_count": (
                        status_counts["ZA"]
                        + status_counts["PROTI"]
                        + status_counts["ZDRZAL_SA"]
                        + status_counts["NEHLASOVAL"]
                    ),
                    "total_records": len(records),
                    "source_url": vote_url,
                }
            )

            for rec in records:
                raw_name = str(rec.get("councilor_name") or "").strip()
                if not raw_name:
                    continue
                ckey = name_token_key(raw_name)
                term_meta = councilor_lookup.get((ckey, term_id))
                # Clubs change between terms, so only the entry of this term counts
                group = known_groups.get((ckey, term_id)) or str(
                    (term_meta or {}).get("group") or UNKNOWN_GROUP
                )
                status = str(rec.get("status") or "NEPRITOMNY")

                councilor_vote_rows.append(
                    {
                        "jurisdiction_slug": slug,
                        "term_id": term_id,
                        "session_id": session_id,
                        "session_date": session_date,
                        "session_title": session_title,
                        "vote_id": vote_id,
                        "vote_number": vote_number,
                        "vote_title": vote_title,
                        "agenda_item": agenda_item,
                        "material_url": material_url,
                        "minutes_url": sdata.get("minutes_url"),
                        "resolutions_url": sdata.get("resolutions_url"),
                        "vote_source_url": vote_url,
                        "councilor_key": ckey,
                        "councilor_name": shown_names[ckey],
                        "group": group,
                        "status": status,
                    }
                )

    sessions_df = pl.DataFrame(
        session_rows,
        schema={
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
    ).sort(["session_date", "session_id"], descending=[True, True], nulls_last=True)

    votes_df = pl.DataFrame(
        vote_rows,
        schema={
            "jurisdiction_slug": pl.Utf8,
            "vote_id": pl.Utf8,
            "session_id": pl.Utf8,
            "term_id": pl.Utf8,
            "session_date": pl.Utf8,
            "session_title": pl.Utf8,
            "vote_number": pl.Int64,
            "title": pl.Utf8,
            "agenda_item": pl.Utf8,
            "material_url": pl.Utf8,
            "result": pl.Utf8,
            "for_count": pl.Int64,
            "against_count": pl.Int64,
            "abstain_count": pl.Int64,
            "not_voting_count": pl.Int64,
            "absent_count": pl.Int64,
            "present_count": pl.Int64,
            "total_records": pl.Int64,
            "source_url": pl.Utf8,
        },
    ).sort(["session_date", "vote_number"], descending=[True, False], nulls_last=True)

    cv_df = pl.DataFrame(
        councilor_vote_rows,
        schema={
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
    ).unique(  # official records sometimes list a person twice in one vote, the real vote first
        ["vote_id", "councilor_key"], keep="first", maintain_order=True
    )

    councilor_att_df = _aggregate_councilor_attendance(cv_df)
    group_att_df = _aggregate_group_attendance(cv_df)

    _write_jsonl(out_dir / "sessions.jsonl", sessions_df)
    _write_jsonl(out_dir / "votes.jsonl", votes_df)
    _write_jsonl(out_dir / "councilor_votes.jsonl", cv_df)
    _write_jsonl(out_dir / "councilor_attendance.jsonl", councilor_att_df)
    _write_jsonl(out_dir / "group_attendance.jsonl", group_att_df)

    terms = sorted(
        {str(t) for t in votes_df.get_column("term_id").unique().to_list() if t},
        reverse=True,
    )
    metadata: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "jurisdiction": jurisdiction.as_dict(),
        "last_updated_utc": _last_collected_utc(raw_dir),
        "sessions_total": sessions_df.height,
        "sessions_with_votes": int(sessions_df.filter(pl.col("votes_count") > 0).height),
        "votes_total": votes_df.height,
        "councilor_votes_total": cv_df.height,
        "terms": terms,
        "warnings_count": warnings_count,
    }
    (out_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return metadata


def _aggregate_councilor_attendance(cv_df: pl.DataFrame) -> pl.DataFrame:
    if cv_df.is_empty():
        return pl.DataFrame(
            schema={
                "term_id": pl.Utf8,
                "councilor_key": pl.Utf8,
                "councilor_name": pl.Utf8,
                "group": pl.Utf8,
                "total_votes": pl.Int64,
                "votes_for": pl.Int64,
                "votes_against": pl.Int64,
                "votes_abstain": pl.Int64,
                "votes_not_voting": pl.Int64,
                "votes_absent": pl.Int64,
                "participation_rate_abs0": pl.Float64,
                "participation_rate_abs0n": pl.Float64,
            }
        )

    return (
        cv_df.group_by(["term_id", "councilor_key"])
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
        .with_columns(
            participation_rate_abs0=(
                (pl.col("total_votes") - pl.col("votes_absent")) / pl.col("total_votes")
            ),
            participation_rate_abs0n=(
                (pl.col("total_votes") - pl.col("votes_absent") - pl.col("votes_not_voting"))
                / pl.col("total_votes")
            ),
        )
        .sort(
            ["term_id", "participation_rate_abs0n", "councilor_name"],
            descending=[True, True, False],
        )
    )


def _aggregate_group_attendance(cv_df: pl.DataFrame) -> pl.DataFrame:
    if cv_df.is_empty():
        return pl.DataFrame(
            schema={
                "term_id": pl.Utf8,
                "group": pl.Utf8,
                "councilors_count": pl.Int64,
                "total_votes": pl.Int64,
                "votes_absent": pl.Int64,
                "votes_not_voting": pl.Int64,
                "participation_rate_abs0": pl.Float64,
                "participation_rate_abs0n": pl.Float64,
            }
        )

    return (
        cv_df.group_by(["term_id", "group"])
        .agg(
            councilors_count=pl.col("councilor_key").n_unique().cast(pl.Int64),
            total_votes=pl.len().cast(pl.Int64),
            votes_absent=(pl.col("status") == "NEPRITOMNY").sum().cast(pl.Int64),
            votes_not_voting=(pl.col("status") == "NEHLASOVAL").sum().cast(pl.Int64),
        )
        .with_columns(
            participation_rate_abs0=(
                (pl.col("total_votes") - pl.col("votes_absent")) / pl.col("total_votes")
            ),
            participation_rate_abs0n=(
                (pl.col("total_votes") - pl.col("votes_absent") - pl.col("votes_not_voting"))
                / pl.col("total_votes")
            ),
        )
        .sort(["term_id", "participation_rate_abs0n", "group"], descending=[True, True, False])
    )
