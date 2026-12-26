# TravelMind 2.0 — Adaptive AI Travel Planning System with Personalized Memory

A full-stack travel-planning application built as the capstone of an AI Engineering programme. A language-model assistant talks to the traveller, but it **never plans and never writes data on its own**: recommendations, personalization, route planning, validation and persistence are deterministic and testable, and every itinerary change needs the user's explicit approval.

> **Status:** completed graduation project, evaluated offline and in bounded live runs on a local stack. **Not production-ready.** Author: **Ilan Amuev**.
>
> **AI-assisted development:** much of the code was written with AI coding assistants (**OpenAI Codex** and **Claude Code**) under the author's direction. The author designed the product and architecture, set the constraints, reviewed and tested the work, ran the evaluations and accepted or rejected results. Part of the evaluation judging was also AI-assisted (see [Evaluation](#evaluation-results)).
>
> **Copyright and licence:** see [Copyright](#copyright-and-licence). No open-source licence is granted.

## Overview

TravelMind lets a signed-in user create a trip, get ranked attraction recommendations, build a day-by-day itinerary, and refine it with a chat assistant in Hebrew, English or Russian. It is a **modular monolith**: one FastAPI backend, a React single-page app (plus a Streamlit fallback), a local Supabase stack for authentication and storage, and DuckDB over Parquet for a ~1.32 M-record attraction catalog.

* **LLM = interface and explanation.** It picks among 8 read/propose tools and writes the reply.
* **Deterministic code = decisions.** Ranking, memory, scheduling (Greedy + OR-Tools CP-SAT), independent validation, persistence, budgets, safety checks.
* **Human approval = the only write path.** The assistant can only *propose*; approved itinerary versions are immutable.

This is an engineering-integration project: no new algorithm, and no model is trained or fine-tuned.

## Main features

* Destination search (GeoNames), trips with dates, pace and transport.
* Interest-based recommendations with explanations; accommodation is never recommended.
* **Adaptive personalized memory** from 1–5 star ratings (can be disabled or reset).
* **Smart Planning**: mandatory/optional visits, opening-hours evidence, provisional plans when hours are unknown.
* **Assistant** (he/en/ru): itinerary Q&A, search, recommendations, weather advice, replacement and preference proposals, visitor information.
* **Destination knowledge (RAG, opt-in)** with numbered, server-validated citations.
* 7-day weather (Open-Meteo), row-level security, owner isolation, spend budgets, traces without message text.

## Technology stack

| Layer | Technology |
|---|---|
| Frontend | React 19, TypeScript, Vite, TanStack Query, React Router, Tailwind CSS; Vitest, MSW, Playwright |
| Fallback UI | Streamlit |
| Backend | Python 3.11, FastAPI, Pydantic v2, HTTPX, uvicorn |
| Auth and storage | Supabase (local): Auth/JWT, PostgreSQL with RLS, SQL migrations |
| Catalog | DuckDB over Parquet; SQLite overlay for live-discovered places and caches |
| AI orchestration | LangGraph (`model`/`tools` graph), OpenAI Responses API over HTTPX |
| Planning | Greedy heuristic + OR-Tools CP-SAT with an independent validator |
| Retrieval | `text-embedding-3-small` vectors, exact dense search, SQLite FTS, Reciprocal Rank Fusion |

## System architecture

```mermaid
flowchart LR
    U[User] --> FE[React + TypeScript + Vite SPA]
    U -.fallback.-> ST[Streamlit UI]
    FE -->|REST /api| BE[FastAPI backend]
    ST --> BE
    BE --> AUTH[Supabase Auth JWT]
    BE --> PG[(Supabase PostgreSQL + RLS)]
    BE --> DUCK[(DuckDB over Parquet catalog)]
    BE --> SQL[(SQLite overlay and registry)]
    BE --> REC[Recommendation and personalized memory]
    BE --> PLAN[Planner: Greedy + OR-Tools CP-SAT + validator]
    BE --> ORCH[LangGraph Orchestrator]
    ORCH -->|Responses API| OAI[OpenAI]
    ORCH --> TOOLS[8 model-visible tools]
    TOOLS --> REC
    TOOLS --> PLAN
    TOOLS --> WX[Open-Meteo weather]
    TOOLS --> RAG[Knowledge retrieval: Wikivoyage chunks + embeddings]
    RAG --> OAI
    REC --> PG
```

Details: [docs/architecture.md](docs/architecture.md).

## Data engineering and EDA

The catalog merges OpenStreetMap (Italy, Spain, Thailand), Wikivoyage listings and GeoNames cities into one Parquet file of **1,320,273 records** (874,957 OSM-only, 441,765 Wikivoyage-only, 3,551 matched), validated against Natural Earth boundaries. Merging is deliberately conservative: the count is records, not verified unique attractions. Sanitized notebooks (aggregate outputs and plots only) are in [`notebooks/`](notebooks/): GeoNames, OpenStreetMap and Wikivoyage EDA plus the integration notebook. The catalog builder exists **only** as these notebooks; no script regenerates the Parquet files. See [docs/data.md](docs/data.md).

## AI agents and RAG

* The only LLM agent loop is the assistant `Orchestrator` (LangGraph). Each turn is bounded by model-call, tool-call, time and token limits; one controlled retry for safe provider failures; replies are checked for language, proposal honesty and unsupported claims.
* The model has **no write tool**; `preview_trip_changes` and `propose_preference_changes` only create proposals the user must approve. `*Agent` classes in `backend/agents/` are deterministic services; visitor-information extraction and live discovery are bounded LLM calls, not agents. See [docs/agent_architecture.md](docs/agent_architecture.md).
* **RAG (opt-in, `TRAVELMIND_KNOWLEDGE_ENABLED=1`)**: Wikivoyage chunks (≤ 384 tokens) embedded once with `text-embedding-3-small`; at query time the trip destination is the only scope, with one English reformulation and at most one paid query embedding per turn, numbered `[n]` citations validated server-side, and ungrounded answers withdrawn. The corpus and vectors are **not** in this repository. An earlier research phase failed its frozen gates; this is reported in [docs/evaluation.md](docs/evaluation.md).

## Recommendation and personalized memory

Preferences are 0–5 weights over eight interests; precedence is temporary > trip > global > learned > unspecified, and an explicit 0 means "dislike", not "unspecified". Ratings feed a closed-form shrinkage estimator (`weighted-rating-shrinkage-v1`) whose learned weights blend in with at most a 35 % share scaled by confidence when explicit preferences exist. It is a transparent estimator, not neural training, and it was not validated against real-user satisfaction.

## Route optimization

A Greedy insertion heuristic runs first; CP-SAT is then warm-started with that solution; both results are validated independently and the better validated plan wins. Travel times are Haversine × 1.25 estimates, not live routing. On the recorded 7-case benchmark every selected plan passed validation and the hybrid was never worse than either algorithm; standalone CP-SAT found no schedule for two large synthetic cases within 5 s, which is why the Greedy fallback exists.

## Evaluation results

**Historical results** (author's runs in the original environment with all data present; scope and caveats in [docs/evaluation.md](docs/evaluation.md)):

| Evaluation | Result | Scope |
|---|---|---|
| Final assistant evaluation, 60 scenarios (20 requests × EN/HE/RU) | **50/60 strict (83.3 %)**; English 18/20 (90 %), Hebrew 16/20 (80 %), Russian 16/20 (80 %); safety/isolation 24/24 | One run, synthetic accounts, real tools and model. **AI-assisted judging, not independent human review.** One scorer fix after the run is disclosed (48/60 without it). Cost USD 0.28. |
| Python tests (Stage 6.26) | 1,999 passed, 39 skipped, 7 failed (documented) | Full run with all data and artifacts; not re-run for the final stage |
| Frontend tests (Stage 6.27) | 169 Vitest passed; mocked Playwright 6 passed / 4 failed (documented) | Original environment |
| Recommendation quality | interest-aware P@5 0.72 vs 0.15 for a distance baseline | 18 synthetic scenarios, LLM-assisted labels, partial owner review |
| Route optimization | 7 cases, all validator-passing | One run per case, one machine |
| RAG retrieval (offline, 180 cases) | dense best (English nDCG@10 0.726); hybrid showed no gain | One AI reviewer; an earlier blind evaluation **failed** its geography gate |

**Latest standalone portfolio results** (2026-12-26, this repository copy without datasets, see [docs/testing.md](docs/testing.md)):

| Check | Result |
|---|---|
| Standalone Python profile | **1,808 passed, 43 skipped, 2 failed** (187 tests deselected because they need excluded artifacts, Git history or local Supabase) |
| The 2 failures | one calendar-dependent test and one stale expectation, both also failing in the original tree and shown, not hidden |
| Vitest / `tsc` / ESLint / build | 169 passed / all clean |

The historical and standalone numbers measure different things and must not be added or compared directly.

## Installation

Prerequisites: Python 3.11, Node ≥ 24, Docker (local Supabase), Windows PowerShell for the provided start scripts.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
npm.cmd ci
npm.cmd ci --prefix frontend_web
```

No credentials are included; `.env.example` lists variable names only. Paid features (assistant, embeddings, live attraction lookup) need **your own** OpenAI API key, entered at a masked prompt by `scripts/start-demo.ps1` and never stored. Full guide: [docs/setup.md](docs/setup.md).

## Standalone tests

```powershell
# Python: no data, Docker, key or network needed
.\.venv\Scripts\python.exe -m pytest -m "not external_artifacts and not git_history and not local_supabase"

# Frontend
cd frontend_web; npm.cmd test; npm.cmd run typecheck; npm.cmd run lint; npm.cmd run build
```

The full suite (`pytest` without `-m`) needs the original datasets and evaluation artifacts. Details and the two known failures: [docs/testing.md](docs/testing.md).

## External dataset requirements

The application cannot be started from this repository alone. It needs `integrated_pois_v4.parquet` (~1.32 M rows), `geonames_clean.parquet` and `poi_interest_features_v2.parquet` under `data/processed/`, and, for RAG, the Wikivoyage chunk/vector/FTS artifacts (set `TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT`). They are not distributed because of size and licence terms (OSM ODbL, Wikivoyage CC BY-SA). Expected layout, schema and which features need paid APIs: [docs/data.md](docs/data.md). **Full reproducibility is not claimed**: the catalog builder exists only as notebooks, and embeddings came from a paid OpenAI Batch job that was not repeated.

## Known limitations

* Not production-ready; local single-user demo; no load, security-audit or real-user study.
* Uneven coverage (Italy, Spain, Thailand dominate); opening hours and prices are often unknown; indoor/outdoor is an inference.
* Evaluation is small-sample, partly AI-assisted; Hebrew and Russian scored below English (without a detectable difference at n = 20).
* Start scripts are Windows PowerShell only; Python dependencies have no lock file.

More: [docs/limitations.md](docs/limitations.md).

## Demo video

Not published yet. A link to the author's graduation demonstration video will be added here.

## Screenshots

Not added yet. Screenshots of the final UI will be added here.

## Copyright and licence

Copyright © 2026 Ilan Amuev. All rights reserved.

This repository is published for portfolio, educational review and professional demonstration purposes. No general license is granted to use, modify or redistribute the author's original source code.

Third-party components and external materials remain subject to their respective licenses and terms. The author does not own the datasets, libraries or external content referenced here. Attribution and licence notices are in [NOTICE.md](NOTICE.md) and [docs/dependency-licenses.md](docs/dependency-licenses.md).

**Data attribution:** © OpenStreetMap contributors (ODbL 1.0) · Wikivoyage contributors (CC BY-SA 4.0) · [GeoNames](https://www.geonames.org/) (CC BY 4.0) · Wikidata (CC0) · Natural Earth (public domain) · weather data by [Open-Meteo.com](https://open-meteo.com/) (CC BY 4.0, free API for non-commercial use) · Wikimedia Commons thumbnails fetched at runtime carry their own per-file licences. None of these datasets is included in the repository.

## Repository structure

```text
backend/       FastAPI app: recommendations, planning, agents (LangGraph), knowledge (RAG), discovery
frontend_web/  React + TypeScript + Vite app (primary UI) with Vitest and Playwright tests
frontend/      Streamlit fallback UI
supabase/      Local Supabase config and SQL migrations
scripts/       PowerShell start/stop scripts (Windows)
tests/         Python test suite (profiles: docs/testing.md)
evaluation/    Evaluation and data-preparation code; evaluation/final_assistant = frozen 60-scenario protocol
notebooks/     Sanitized EDA and integration notebooks
docs/          Architecture, data, evaluation, testing, setup, demo, limitations, dependency licences
NOTICE.md      Third-party data, software and asset attributions
```
