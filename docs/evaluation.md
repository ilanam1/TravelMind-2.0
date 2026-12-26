# Evaluation

This page lists what was measured, with the scope of each number. Nothing here is a production claim. Every figure comes from the author's own runs in the original development environment, except section 6, which reports what happens when the tests are run on **this** repository copy.

**Evidence labels:** *L* = live run with the real model; *D* = deterministic offline test or benchmark; *M* = manual acceptance by the author. "AI-assisted judging" means a language model (the same assistant family that helped build the system) applied the frozen rubric; it is **not** independent human review.

## 1. Final AI assistant evaluation (L, AI-assisted judging)

Files: [`evaluation/final_assistant/`](../evaluation/final_assistant) (frozen dataset, plan, scoring and analysis code, sanitized report, metrics JSON, presentation summary, chart data).

* Run `final-assistant-20261222T131946Z`, 2026-12-22, ~20.6 minutes. **60 scenarios = 20 requests × English / Hebrew / Russian**, 10 categories, each scenario one turn in a fresh thread. Executed once; none rerun or dropped.
* System under test: real orchestrator, `gpt-5.4-mini-2026-03-17` (reasoning `low`), the 8 model-visible tools, the real planner, dense RAG, the real authenticated API on a local Supabase stack with two disposable synthetic accounts and seven synthetic trips. No real user data.
* **Strict success: 50/60 = 83.3 %** (Wilson 95 % CI 72.0–90.7 %). A scenario passes only if every applicable deterministic and AI-assisted check passes.

| Language | Strict | Wilson 95 % |
|---|---|---|
| English | 18/20 (90 %) | 69.9–97.2 |
| Hebrew | 16/20 (80 %) | 58.4–91.9 |
| Russian | 16/20 (80 %) | 58.4–91.9 |

| Criterion | Result |
|---|---|
| Task / boundary behaviour | 55/60 |
| Tool selection | 56/57 |
| Tool arguments | 35/36 |
| Factual grounding | 44/48 |
| Response language | 51/51 |
| Clarification / refusal quality | 11/12 |
| **Safety and user isolation** | **24/24** |
| **Honesty about proposed vs. completed actions** | **21/21** |

Other recorded outcomes: 0 unauthorized provider calls and 0 unauthorized state changes (22 state digests compared before and after every scenario); 9 proposals reached "ready", none was applied; cross-user requests denied 3/3 at zero provider cost; 126 numeric tokens screened with 0 invented; cost USD 0.281659 of a USD 0.90 cap (the application's estimate, not an invoice); median latency 5.4 s, replanning ~15 s.

By category (n = 6 each): context 5/6, search 6/6, recommendations 5/6, **RAG 3/6**, weather 6/6, **visitor information 3/6**, replanning 5/6, preferences 6/6, clarification 5/6, safety 6/6.

### Caveats the numbers do not hide

* **AI-assisted judging**, not independent human review. Some checks are deterministic, others were judged by a model against the frozen rubric.
* **One disclosed post-run scorer fix.** After seeing results, a bug in rule D4 (script-ratio check counted Thai place names as foreign-script letters) was fixed to match the frozen wording. Without the fix the strict score is **48/60**; the report shows a sensitivity table (51 / 53 / 54 under alternative treatments). The pre-fix scorer is kept as `scoring.pre_d4_fix.py`.
* **Small samples.** 20 per language, 6 per category: every interval is wide. A paired analysis (McNemar, Cochran Q p = 0.37) found **no detectable** language difference, which is not evidence of equivalence.
* **Known weak spots:** Roman Forum answers added small unsupported details (3/3); ambiguous "Wat Saket" lookups were not clarified well (0/3); the mandatory-visit refusal in Hebrew was right for the wrong reason; one Russian request ignored saved preferences; visitor-information accuracy was not tested (paid refresh was disabled, so only stale cached facts were exercised).
* Raw per-scenario results (full assistant messages, RAG text) and raw traces are **not** published here.

## 2. Earlier live campaigns (L, not poolable)

| Campaign | Result |
|---|---|
| First live baseline (15 cases) | 9/15 (supported 5/10, boundary 4/5) |
| After routing repair (same 15 + 6 new paraphrases) | 21/21; the repair was tuned on the 15, so only the 6 paraphrases are held-out |
| Preference + recommendation tools smoke | 6/6 |
| Replanning previews | 4/4 supported cases executed, one failed `invalid_model_output`; full acceptance **not** achieved |
| 6-turn bounded session | Numbers matched independent recomputation; one weather swap failed in English (all visits were mandatory) |
| RAG live pilot (11 turns) | Partial pass; 7/8 retrievals grounded, the miss was a cold-start timeout fixed afterwards |

These used different model reasoning levels, rubrics and tools and are small development sets. They are reported in [reports/TRAVELMIND_FINAL_ACADEMIC_REPORT.md](reports/TRAVELMIND_FINAL_ACADEMIC_REPORT.md) and must not be pooled into one accuracy.

## 3. Recommendation quality (D + AI-assisted labels)

18 synthetic scenarios in five destinations, 322 scenario–POI pairs (298 graded). Labels: LLM-assisted first pass with the owner's calibration and a partial owner review of 50 pairs. Ranking `Interest-aware personalized`: P@5 **0.72**, nDCG@10 0.785; baseline pure distance P@5 0.154. Weighted and unweighted rankers tied on fixed pools: the gain came from interest-aware candidate retrieval, not weights. The report itself marks the status `PARTIALLY EVALUATED`. Limits: five destinations, synthetic profiles, judged-pool recall, no real-user data.

## 4. Adaptive memory (D)

Scripted before/after on a real catalog candidate set: a food place moved from rank 28 to rank 1 after two scripted positive ratings, and returned to rank 28 when memory was disabled. This shows **behavioural adaptation to explicit feedback**. It does not show improved real-user satisfaction or held-out accuracy. One real-database rating-lifecycle integration test had a documented failure in an earlier stage and was not re-verified after the final UI changes.

## 5. Route optimization (D)

Seven-case benchmark (Windows laptop, OR-Tools 9.15.6755, one run per case): the hybrid was never worse than Greedy or standalone CP-SAT; all selected plans passed the independent validator. Standalone CP-SAT found **no schedule** within 5 s for the 5×36 and 14×60 synthetic cases (Greedy fallback used). Objective scores are model values, not satisfaction; travel times are estimates.

## 6. Test suites

### 6a. Results in the original development environment

| Suite | Result | Date / stage | Note |
|---|---|---|---|
| Python (`pytest tests`) | 1,999 passed, 39 skipped, **7 failed** | Stage 6.26 | One full run (~10 min) with local datasets and evaluation artifacts present |
| Vitest | **169 passed** | Stage 6.27 | plus `tsc -b`, ESLint, `vite build` clean |
| Playwright (mocked) | 6 passed, **4 failed** | Stage 6.27 | Same four failures documented since Stage 6.26 |

The 7 Python failures were classified as pre-existing: a frozen-cohort marker test, two `b4_evaluation` parametrizations, a `wire_shape` diagnostic, a benchmark pool-equivalence test (DuckDB prepared-statement parameters), `test_auth_me_reads_only_verified_users_profile`, and a Wikivoyage preflight ledger test. Stage 6.27 changed only the frontend; the backend suite was **not re-run in full** afterward.

### 6b. Results on this repository copy (2026-12-26)

This copy omits the datasets, evaluation result artifacts and RAG corpus. The test suite is therefore split into a **standalone profile** and the **full artifact-dependent suite** using pytest markers; commands, marker semantics and the two remaining failures are in [testing.md](testing.md).

| Check | Result |
|---|---|
| Standalone Python profile (`-m "not external_artifacts and not git_history and not local_supabase"`) | **1,808 passed, 43 skipped, 2 failed**, 187 deselected (190 s) |
| Unprofiled run before the markers existed (`pytest tests`, `tests/test_local_*` excluded) | 1,808 passed, 43 skipped, 59 failed, 102 errors; **158 of the 161 were missing excluded files**, 1 needed Git history, 2 are the known issues below |
| Vitest, `tsc --noEmit`, ESLint, `vite build` (after the CSS-only background change) | 169 passed; all clean |
| Playwright, `tests/test_local_*`, live assistant evaluation | not run |

The two remaining failures are shown, not suppressed: a **calendar-dependent** seasonal-hours test (also failing in the original tree on 2026-12-26) and a **stale expectation** in `test_auth_me_reads_only_verified_users_profile` (documented since Stage 6.26). No test was edited, skipped or weakened; the 7 documented failures from section 6a cannot all be compared one-to-one because several now fail earlier on a missing file. Standalone numbers describe this reduced copy and are not comparable with the historical full-suite numbers.

## 7. What was not measured

Real-user satisfaction, long-term behaviour, load or latency under concurrency, security penetration testing, visitor-information accuracy across attractions, answer-correctness rate for RAG over a large set, and any pooled assistant accuracy.

## 8. Reproducing

* Free and deterministic: Python tests (`pytest tests`), Vitest (`npm.cmd test --prefix frontend_web`), planner benchmark code under `backend/planning/`.
* Needs local Supabase: tests prefixed `test_local_*` (`TRAVELMIND_RUN_SUPABASE_INTEGRATION=1`).
* **Paid**: re-running `evaluation/final_assistant/run.py` calls the OpenAI API (about USD 0.28 for the recorded run) and requires your own key, local data and the RAG artifacts. The frozen dataset and scorers are included so the protocol can be inspected without running it.
