# municipal-tracker (Hlasovania v mestách a krajoch)

Modular Python + static-site pipeline to track attendance and voting records of Slovak municipal councils (*Mestské/Obecné zastupiteľstvá*) and regional parliaments (*Zastupiteľstvá samosprávnych krajov / VÚC*), inspired by [zltastopa/nrsr-dochadzka](https://github.com/zltastopa/nrsr-dochadzka).

Every municipality or VÚC has its own scraper under `src/municipal_tracker/scrapers/<slug>.py`, while all scrapers emit the exact same normalized JSON format into `data/raw/<slug>/`. A single shared processor, site-bundle builder, and static UI power every jurisdiction.

## Pipeline

1. **Collect raw data** → `data/raw/<slug>/`
2. **Process datasets** → `data/processed/<slug>/`
3. **Build static site bundle** → `site/assets/data/`
4. **Publish static site** → GitHub Pages (`site/`)

## Updating the published site

Data is collected on a local machine, because some council portals block GitHub's servers. With the [GitHub CLI](https://cli.github.com/) logged in, run:

```bash
uv run python scripts/publish.py
```

It collects new sessions into `data/raw/`, uploads them as the `data` release and starts the deploy workflow, which processes the data and publishes the site. A council whose portal fails keeps its previous data. Before uploading, the script compares the new data with the published data. It stops without publishing when a session lost votes, a vote title contains text of the results table, or the number of councilors in a term changed too much. If you checked the reported problems and the data is right, run it again with `--skip-collect --accept-problems`.

A single wrong value of a session is corrected in `src/municipal_tracker/corrections.json`, with the reason and the address of the official record. The corrections are applied to every session that is collected, so data collected earlier has to be corrected with them once.

The site shows for each council the date of its last successful collection. Use `--skip-collect` to upload the data as it is, or `--no-deploy` to upload only. Pushing to `main` redeploys the site with the last uploaded data.

## Requirements

- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/)

## Quick start

```bash
uv sync
uv run python scripts/collect.py --jurisdiction trnava
uv run python scripts/process_data.py --jurisdiction all
uv run python scripts/build_site_data.py --out-dir site/assets/data
python -m http.server --directory site 8000
```

Open `http://localhost:8000` in your browser.

## Design

The site uses the shared design of [Samospráva v dátach](https://github.com/samosprava-v-datach). `samosprava.css`, `theme.js`, `report.js`, `fonts/` and `logo/` in `site/assets/` are copies from the `design` repository. Change them there and copy them here. `site/assets/style.css` holds only what this site adds.

## Adding a new city, municipality, or VÚC

1. Register its metadata (`slug`, `name`, `body_name`, `level`, `okres`, `kraj`, `official_portal_url`, `group_label`, `status="active"`) in `src/municipal_tracker/registry.py`.
2. Create `src/municipal_tracker/scrapers/<slug>.py` subclassing `BaseScraper` and implementing `discover_sessions()` and `fetch_session()` (plus optional `fetch_councilors()`). Return `RawSession` / `RawVote` / `CouncilorVote` objects with normalized statuses: `ZA`, `PROTI`, `ZDRZAL_SA`, `NEHLASOVAL`, `NEPRITOMNY`.
   - If the source lists only councilors who were present, set `absences_inferred=True` on the `RawSession`. Processing then counts a councilor as absent for sessions they missed entirely, between their first and last recorded session of the term. Read official attendance lists in the scraper to record who was excused from the first or last sessions, as `trencin.py` does.
   - Check parsed ballots against totals printed in the source and add a warning on mismatch, as `pdf_voting.py` does. `collect.py` reports votes it could not read in the `warnings` of each session.
   - Bump the scraper's `parser_version` whenever its parsing changes. `collect.py` re-fetches sessions that were cached by an older version.
3. Register the scraper class in `src/municipal_tracker/scrapers/__init__.py`.
4. Run `collect.py`, `process_data.py`, and `build_site_data.py`.

## Tooling

```bash
uv run ruff check .
uv run pytest
```
