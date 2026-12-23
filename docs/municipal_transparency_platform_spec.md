# Project Specification: Municipal Parliament Tracker (Slovakia)

## 1. Project Overview
Build a multi-municipality web platform inspired by *Žltá stopa* to track Slovak municipal councils (*Mestské zastupiteľstvá* - MsZ). The platform will aggregate attendance, voting records, proposals/interpelations, and meeting summaries.

* **MVP Target City:** Trnava (`trnava.sk/zasadnutia/msz`)
* **Future Expansion:** Bratislava, Košice, Nitra, Žilina, and other major Slovak cities.
* **Core Principle:** Modular ingestion layer (city-specific scrapers/parsers) feeding into a **unified database schema** and a **shared frontend UI**.

---

## 2. Recommended Tech Stack
* **Backend / Data Pipeline:** Python 3.11+ (FastAPI for API, `httpx` + `BeautifulSoup4` for scraping, `pdfplumber` or `pymupdf` for PDF parsing).
* **Database:** PostgreSQL (SQLAlchemy or Prisma ORM).
* **Frontend:** Next.js (App Router, TypeScript, Tailwind CSS) or Vite + React.
* **Charts/UI:** Recharts or Tremor for attendance/voting analytics.

---

## 3. Core Database Schema (Unified Multi-City)

```sql
-- 1. Municipalities
CREATE TABLE municipalities (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(50) UNIQUE NOT NULL, -- e.g., 'trnava', 'bratislava'
    name VARCHAR(100) NOT NULL,
    region VARCHAR(100),
    official_portal_url TEXT
);

-- 2. Councilors (Poslanci)
CREATE TABLE councilors (
    id SERIAL PRIMARY KEY,
    municipality_id INT REFERENCES municipalities(id),
    full_name VARCHAR(150) NOT NULL,
    political_group VARCHAR(150),
    term_start DATE,
    term_end DATE,
    is_active BOOLEAN DEFAULT TRUE
);

-- 3. Council Sessions (Zasadnutia MsZ)
CREATE TABLE sessions (
    id SERIAL PRIMARY KEY,
    municipality_id INT REFERENCES municipalities(id),
    session_number VARCHAR(50),
    session_date DATE NOT NULL,
    title TEXT,
    source_url TEXT NOT NULL,         -- Direct link to trnava.sk session page
    minutes_pdf_url TEXT,
    video_url TEXT
);

-- 4. Votes / Agenda Items (Body rokovania / Hlasovania)
CREATE TABLE votes (
    id SERIAL PRIMARY KEY,
    session_id INT REFERENCES sessions(id),
    item_number VARCHAR(20),
    title TEXT NOT NULL,
    description TEXT,
    result VARCHAR(50),               -- 'PRIJATE' | 'NEPRIJATE' | 'STIAHNUTE'
    source_pdf_url TEXT               -- Direct link to specific voting PDF
);

-- 5. Individual Vote Records & Attendance
CREATE TABLE vote_records (
    id SERIAL PRIMARY KEY,
    vote_id INT REFERENCES votes(id),
    councilor_id INT REFERENCES councilors(id),
    status VARCHAR(30) NOT NULL       -- 'ZA' | 'PROTI' | 'ZDRZAL_SA' | 'NEHLASOVAL' | 'NEPRITOMNY'
);

-- 6. Statements / Interpelations (Phase 2)
CREATE TABLE statements (
    id SERIAL PRIMARY KEY,
    session_id INT REFERENCES sessions(id),
    councilor_id INT REFERENCES councilors(id),
    topic TEXT,
    summary TEXT,
    video_timestamp_sec INT
);
```

---

## 4. Phase 1: MVP Implementation Plan (Trnava)

### Step 1: Project Scaffolding
Set up a monorepo or clean directory structure:
```text
/project-root
  /backend
    /scrapers
      base.py          # Abstract base class for city scrapers
      trnava.py        # Trnava-specific scraper & PDF parser
    /db
      models.py        # SQLAlchemy models
      database.py      # DB connection setup
    main.py            # FastAPI endpoints
  /frontend            # Next.js / React dashboard
```

### Step 2: Trnava Ingestion Pipeline (`backend/scrapers/trnava.py`)
1. Scrape session listing from `https://www.trnava.sk/zasadnutia/msz`.
2. Extract metadata for each session: Date, Title, Link to Minutes (*Zápisnica*), Voting records (*Hlasovania*), and Video Archive.
3. Download voting PDFs locally (cache in `/data/raw/trnava/`).
4. Parse PDF tables with `pdfplumber` / `pymupdf` to extract:
   * Agenda item title & result.
   * Individual councilor names mapped to standardized statuses: `ZA`, `PROTI`, `ZDRZAL_SA`, `NEHLASOVAL`, `NEPRITOMNY`.
5. Upsert parsed records into PostgreSQL.
6. **Important:** Always preserve exact source URLs (`source_pdf_url`) for transparency and verification.

### Step 3: API Endpoints (`backend/main.py`)
* `GET /api/municipalities` – List available cities.
* `GET /api/{city_slug}/councilors` – List councilors with computed attendance % and voting counts.
* `GET /api/{city_slug}/councilors/{id}` – Individual profile, recent votes, and attendance history.
* `GET /api/{city_slug}/sessions` – List of sessions with vote summaries and source links.

### Step 4: Frontend Dashboard
* **City Selector:** Dropdown/switcher (Trnava active; others marked "Coming soon").
* **Leaderboard / Overview:** Table showing Councilors, Party/Club, Attendance %, Total Votes Cast, and Absences.
* **Councilor Detail Page:** Voting breakdown chart (For/Against/Abstained/Absent) + searchable log of recent votes with direct links to official PDFs.

---

## 5. Quality & Trust Rules for the Coding Agent
* **Data Verification:** Include a logging/validation step when parsing PDFs so malformed rows are flagged instead of silently assigning wrong attendance/votes.
* **Idempotency:** Scrapers must be safe to re-run without creating duplicate sessions or vote records.
* **Localization:** UI labels should support Slovak (`ZA`, `PROTI`, `ZDRŽAL SA`, `NEPRÍTOMNÝ`) while keeping database keys normalized.
* **Source Linking:** Every single vote or attendance stat displayed in the UI must include a clickable link back to the official municipal document.

---

## 6. Suggested First Prompt for Your Coding Agent
> "Read `project_spec.md`. Start by scaffolding the `/backend` folder with Python, FastAPI, SQLAlchemy models matching the PostgreSQL schema, and a skeleton `base.py` scraper interface plus `trnava.py` to fetch and inspect the HTML structure of `https://www.trnava.sk/zasadnutia/msz`."