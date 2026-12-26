# Setup

> Honest scope: this repository contains the source code, tests, migrations and scripts. It does **not** contain the catalog datasets, the RAG artifacts or any credentials, so the full application cannot be started from a fresh clone alone. This page separates what you can run with only the repository from what needs additional artifacts. Setup commands were exercised on Windows 11; Linux and macOS were not tried, and the start scripts are PowerShell only.

## 1. Prerequisites

| Tool | Version | Needed for |
|---|---|---|
| Python | 3.11 | Backend, tests |
| Node.js / npm | Node ≥ 24, npm ≥ 11 | Frontend, local Supabase CLI |
| Docker Desktop | current | Local Supabase stack |
| Supabase CLI | installed through root `package.json` (`npm ci`) | Local Auth/Postgres |
| Windows PowerShell | 5.1+ | `scripts/*.ps1` |

Python dependencies are declared in `requirements.txt` (runtime), `requirements-dev.txt` (adds pytest and evaluation-pipeline libraries) and `requirements-frontend.txt` (Streamlit). Notes from the portfolio preparation:

* `requirements.txt` has no lock file; versions are ranges apart from `langgraph==1.3.3` and `ortools==9.15.6755`.
* `numpy` is imported by some modules and `langsmith` by a LangGraph dependency path but neither is pinned directly; they normally arrive as transitive dependencies. If an import fails, install them explicitly.

## 2. Install

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-frontend.txt   # only for the Streamlit UI
npm.cmd ci                       # Supabase CLI
npm.cmd ci --prefix frontend_web # React app
```

## 3. Run the free checks (no data, no key, no Docker)

```powershell
# Python: standalone profile (see testing.md for what is excluded and why)
.\.venv\Scripts\python.exe -m pytest -m "not external_artifacts and not git_history and not local_supabase"

# Frontend
npm.cmd run typecheck --prefix frontend_web
npm.cmd run lint --prefix frontend_web
npm.cmd test --prefix frontend_web
npm.cmd run build --prefix frontend_web
```

Expected: 2 known failures in the Python profile (documented in [testing.md](testing.md)). The unfiltered `pytest` needs the original datasets and evaluation artifacts; do not edit tests to hide missing files.

## 4. Configuration

* `.env.example` lists variable **names** only. Copy it to `.env` if you want a local file; `.env` is git-ignored. The start scripts normally read the local Supabase URL and keys from the installed Supabase CLI instead.
* `supabase/config.toml` reads `OPENAI_API_KEY` from the environment (`env(OPENAI_API_KEY)`), used only by Supabase Studio's optional assistant. Leave it unset.
* The application's AI provider key is **not** read from a file. In a live demo session `scripts/start-demo.ps1` asks for it once at a masked prompt and passes it only to the backend child process. Never commit a key.
* Spending limits (USD per session, per day, per month) are enforced locally; see [demo_startup_guide.md](demo_startup_guide.md).

## 5. Run the full local application (requires data)

You need, in addition: the catalog Parquet files and GeoNames file ([data.md](data.md) lists names and schema) and, optionally, the RAG artifacts.

```powershell
# 1. Start Docker Desktop, then local Supabase (applies supabase/migrations on first start)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start-local.ps1 -Component Supabase

# 2. Free demo: whole app, every paid feature OFF, no key prompt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start-demo.ps1 -NoLive
```

`start-demo.ps1 -Preflight` runs a free dry run that checks Docker, Supabase, migrations, dependencies and data files without starting anything. The UI is then at http://127.0.0.1:5173 and the API at http://127.0.0.1:8000. Stop with `scripts\stop-demo.ps1`.

A paid session (assistant, RAG, visitor information) is started by omitting `-NoLive`. It prompts for **your own** OpenAI API key and applies the default caps (assistant USD 0.60 per session; attractions USD 0.40/day and 0.80/month). Read [demo_startup_guide.md](demo_startup_guide.md) first.

## 6. Local-Supabase integration tests

```powershell
$env:TRAVELMIND_RUN_SUPABASE_INTEGRATION = "1"
.\.venv\Scripts\python.exe -m pytest -m local_supabase -q
```

These need the Docker stack and the catalog files, and some create disposable test accounts in the **local** database. Do not point them at a hosted Supabase project.

## 7. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Backend cannot find `integrated_pois_v4.parquet` | Catalog files not present; see [data.md](data.md) |
| `database migration head ... differs` | Local Supabase not on the repository's migrations; do not apply migrations to a project you care about |
| Assistant "provider unavailable" | No key entered, spending cap reached, or no network |
| `tests/test_stage_623_evaluation_prep.py` not collected | It reads `evaluation/stage_6_23/cohort_design.json` at import; skipped with a notice when absent |
| Tests referencing `C:\TravelMindBuilds` | Default RAG artifact root; override with `TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT` |
