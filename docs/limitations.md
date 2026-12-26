# Known limitations

Written to be read next to [evaluation.md](evaluation.md). None of these are hidden in the code; each is either documented in the author's reports or observed while preparing this repository.

## Product and scope

* **Graduation project, not a production system.** Single-user local demo environment; no deployment, load test, penetration test or real-user study.
* **Uneven coverage.** The OSM-based catalog covers Italy, Spain and Thailand; Wikivoyage adds worldwide breadth with less detail (164,015 Wikivoyage-only rows have no coordinates).
* **The 1.32 M catalog count is records, not verified unique attractions.** Only 3,551 cross-source matches were merged.
* **Opening hours and prices are often unknown.** Unknown hours produce provisional plans; visitor information was verified for only 1 of 6 attractions in the last bounded live run.
* **Indoor/outdoor is an inference** from names and categories, never verified.
* **Travel times are estimates** (Haversine × 1.25), not live routing.
* **Accommodation is deliberately excluded** from recommendations and selection.

## AI behaviour

* The assistant evaluation is **small (60 scenarios), single-run and AI-assisted**, with one disclosed post-run scorer fix (50/60 with it, 48/60 without). It is not a statistical proof of accuracy or of language equivalence; Hebrew and Russian scored lower than English (16/20 vs 18/20) without a detectable difference.
* Weak areas in that run: RAG answers adding small unsupported details (3/6 supported), ambiguous-name clarification, a mandatory-visit refusal in Hebrew that was right for the wrong reason.
* **RAG** is opt-in, validated only in a small live pilot (11 turns) plus an offline retrieval evaluation judged by one AI reviewer. An earlier blind retrieval evaluation and an LLM-interpretation layer **failed** their frozen gates and were frozen. Hebrew retrieval is weakest. "Current information" questions are never answered from the archived snapshot.
* **Adaptive memory** is a closed-form shrinkage estimator evaluated by scripted before/after rankings, not by real-user satisfaction or held-out accuracy.
* Real-model behaviour of the Stage 6.24–6.26 assistant changes (Hebrew address, plain wording, language equivalence) is documented as **not proven offline**.
* Standalone CP-SAT produced no schedule within 5 s on the 5×36 and 14×60 synthetic cases; the hybrid relies on the Greedy fallback there.

## Engineering

* **Tests.** 7 pre-existing Python failures and 4 mocked Playwright failures are documented; the backend suite was not re-run in full after the final frontend stage. The portfolio copy omits datasets and artifacts, so some tests cannot pass here (see the preparation report).
* **Reproducibility.** The catalog builder exists only as notebooks; embeddings came from a paid OpenAI Batch job and were not regenerated; there is no lock file for Python dependencies; some imports (`numpy`, `langsmith`) are not declared directly.
* **Windows-only scripts.** Start/stop scripts are PowerShell; Linux/macOS were not tested.
* **Session storage.** The React app keeps only a rotating refresh token in `sessionStorage` (documented trade-off versus an HttpOnly cookie, which would need a server change).
* **Hard-coded default path** `C:\TravelMindBuilds` for the RAG artifact root in a script, some evaluation code and tests (overridable).
* **Local database only.** Migrations were applied to a local Supabase stack; hosted Supabase was never used.

## Legal and attribution

* Third-party data keeps its own licences (see [../NOTICE.md](../NOTICE.md)). Snapshot dates for the OSM, GeoNames, Wikivoyage and Natural Earth files were not recorded. Wikivoyage-derived material is share-alike; the Open-Meteo free API is non-commercial only.
* The author's code is published all-rights-reserved for portfolio review; no open-source licence is granted. Third-party data keeps its own licences.
* The sign-in/dashboard background photograph was removed because its provenance is undocumented; both screens use a CSS-only background instead.
* The author used AI coding assistants; the code was not written entirely by hand.
