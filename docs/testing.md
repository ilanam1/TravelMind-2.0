# Testing

The repository contains the author's complete, unmodified test suite. Many historical tests read large local datasets or evaluation result files that are **not** distributed here, so the suite is split into two profiles with pytest markers. The tests themselves are not edited: `conftest.py` (repository root) only attaches markers listed in [`tests/artifact_dependencies.json`](../tests/artifact_dependencies.json), and `pytest.ini` declares them.

| Marker | Meaning | Tests |
|---|---|---|
| `external_artifacts` | Needs files that were intentionally excluded (catalog Parquet, evaluation `artifacts_v1`/`results`, RAG corpus, frozen JSON) | 157 (+1 module that cannot even be imported without a file, see below) |
| `git_history` | Calls `git show HEAD:...` and needs the original repository history | 1 |
| `local_supabase` | `tests/test_local_*`: needs Docker and the local Supabase stack (`TRAVELMIND_RUN_SUPABASE_INTEGRATION=1`) | 29 |
| `known_issue` | Documented failure **not** caused by missing artifacts (see below) | 2 |

The marker list was produced from a full run of this copy on 2026-12-26 (every failing test had a missing-file error except the three explained below). It is a label, not a skip: running the full suite with the artifacts present executes every test.

## Commands

All commands from the repository root, Windows PowerShell, after `pip install -r requirements-dev.txt` (see [setup.md](setup.md)).

**Standalone portfolio profile** (no datasets, no Docker, no API key, no network):

```powershell
.\.venv\Scripts\python.exe -m pytest -m "not external_artifacts and not git_history and not local_supabase"
```

Same, without the two known issues (green run):

```powershell
.\.venv\Scripts\python.exe -m pytest -m "not external_artifacts and not git_history and not local_supabase and not known_issue"
```

**Full artifact-dependent suite** (needs the author's original `data/` tree, the evaluation artifacts and, for the `test_local_*` files, local Supabase):

```powershell
$env:TRAVELMIND_RUN_SUPABASE_INTEGRATION = "1"   # only if Docker + local Supabase are running
.\.venv\Scripts\python.exe -m pytest
```

Run only the labelled groups, e.g. `-m external_artifacts`, to see what a missing artifact breaks. The header printed by pytest lists the label counts and any module that was not collected.

**Frontend** (no backend needed; MSW mocks the API):

```powershell
cd frontend_web
npm.cmd ci
npm.cmd run typecheck
npm.cmd run lint
npm.cmd test
npm.cmd run build
```

Playwright specs (`npm.cmd run test:e2e`) need browsers and, for the `*.local.spec.ts` files, the full local stack; they were not run for the portfolio.

## Latest standalone results (2026-12-26, this repository copy)

| Check | Result |
|---|---|
| Standalone Python profile | **1,808 passed, 43 skipped, 2 failed**, 187 deselected, 190 s |
| Vitest | **169 passed** (14 files) |
| `tsc --noEmit`, ESLint, `vite build` | exit 0 each |

The 187 deselected tests are the 157 + 1 + 29 above (the unimportable module is not collected at all). The 43 skips come from the tests' own skip conditions (e.g. "accepted Wikivoyage artifacts are not configured", "integrated catalog not available", "local Supabase opt-in", missing local-only snapshots) and are not caused by this profile.

### The two remaining failures (kept visible, not suppressed)

1. `tests/test_stage_618_reliability.py::test_assistant_summarises_seasonal_hours_and_marks_semantic_facts`: **calendar-dependent.** The test's fixture has dated exceptions around 25–26 Dec 2026 and the summary renders them relative to today, so since 26 Dec 2026 the string `25 Dec-26 Dec closed` is no longer produced (today's output starts at `26 Dec closed`). It also fails in the author's original working tree on the same day; it was not among the seven failures documented in Stage 6.26.
2. `tests/test_trips.py::test_auth_me_reads_only_verified_users_profile`: **stale expectation.** `/auth/me` now also returns `first_name` and `last_name` (added in a later stage) while the test compares against the older exact dictionary. It is one of the seven failures documented in Stage 6.26 and fails in the original tree too.

### Other documented items

* `tests/test_stage_623_evaluation_prep.py` reads `evaluation/stage_6_23/cohort_design.json` at import time. When that file is absent the root `conftest.py` does not collect the module and says so in the pytest header; with the file present it is collected normally.
* `test_stage_618_reliability.py::test_evaluation_improves_coverage_without_unsupported_values` is labelled `git_history` because it runs `git show HEAD:backend/attraction_sources.py`; this copy has no `.git`.

## Historical results

The figures 1,999 passed / 39 skipped / 7 failed (Python, Stage 6.26) and 169 Vitest + 6 passed / 4 failed mocked Playwright (Stage 6.27) are from the author's original environment with all data present. They were not re-run for the full suite and must not be read as results for this copy; see [evaluation.md](evaluation.md).
