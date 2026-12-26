# TravelMind 2.0 — Final academic project evaluation report

> **Note for portfolio readers.** Internal report written for the course lecturers, kept as written. "Owner" means the project author (Ilan Amuev). File names such as `STAGE_*.md`, `evaluation/**` result artifacts, `data/**` and `EDA_OpenStreetMap (1).ipynb` refer to the author's original working tree; most of those files are **not** included in this repository (sanitized notebooks are in `notebooks/`, the final assistant evaluation in `evaluation/final_assistant/`). Statements about test counts describe the original environment. Text on the "related work" section is unverified.

Adaptive AI travel planning with personalized memory · AI Engineering for Executives, Hebrew University Executives (Academy for Hi-Tech)

Prepared from the repository state `codex/stage-6-16-premium-ui`, HEAD `18ddf47` (Stage 6.27), clean tracked tree. This is a documentation and evidence review: no application code, tests, configuration, migrations or datasets were changed, no paid or network call was made, nothing was committed.
Companion file: `TRAVELMIND_PRESENTATION_EVIDENCE_SUMMARY.md` (slides, charts, Hebrew notes, Q&A).

**How to read the evidence labels** (used in every table): `VERIFIED` = reproduced from a stored artifact or measured now by a read-only query; `PARTIALLY VERIFIED` = real evidence but small, AI-assisted, or limited scope; `HISTORICAL RESULT` = true for an earlier code state, artifact preserved; `MANUAL ACCEPTANCE` = the owner's own observation; `NOT EVALUATED` = no evidence exists in this repository.

Evidence types (never merged): **S** scripted/mock-model test · **D** deterministic offline test · **L** live LLM run (paid, owner-run) · **H** human review · **A** AI-assisted review · **M** manual owner acceptance.

---

## 0. Executive summary

* **What was built.** A modular-monolith web application (React 19 + FastAPI + Supabase/PostgreSQL + DuckDB/Parquet) that proposes day-by-day trip plans. An LLM assistant (one LangGraph agent loop, OpenAI `gpt-5.4-mini-2026-03-17`) talks to the user, but **never plans and never writes**: planning is done by a deterministic Greedy + OR-Tools CP-SAT hybrid whose output is independently validated, and every change needs the user's explicit approval.
* **Central engineering contribution.** Putting a language model *around* a verifiable core: LLM = interface and explanation; recommendation, personalization, planning, validation, persistence, budgets and safety = deterministic and testable. This is an engineering integration contribution, **not** a new algorithm.
* **Strongest quantitative evidence.** (1) Route optimisation benchmark with the original JSON artifact (7 cases, all validator-passing, hybrid never worse than either algorithm). (2) Recommendation quality on an 18-scenario judged benchmark (interest-aware P@5 0.72 vs 0.15 distance baseline). (3) Retrieval evaluation (RAG) of 3 strategies × 3 languages on 180 cases, with paired bootstrap. (4) Personalized memory before/after rank changes (Amorino 28 → 1). (5) 21/21 live assistant cases after repair (small, development-set).
* **Most honest negatives.** The first RAG design failed its frozen gate (geographic mismatch 53/720 = 7.36 % vs ≤ 5 %; LLM-interpretation conditions 2/9–6/9 vs ≥ 8/9). Standalone CP-SAT found **no schedule** for 5×36 and 14×60 problems within 5 s. Visitor information: opening hours verified for only 1 of 6 attractions in the last bounded live run. The first live assistant benchmark passed 9/15.
* **Biggest evidence gap.** The original TravelMind research on Foursquare and neural recommenders is **not in this repository** (only the statement "not a requirement" in `CLAUDE.md`). Nothing about it can be quoted from evidence here; see §8.6.
* **Not claimed.** Production readiness, real-user satisfaction, statistical validity of the assistant or RAG pilot, verified coverage of opening hours/prices for all attractions.

---

## 1. Repository state and method

| Item | Value | Evidence |
|---|---|---|
| Branch / HEAD | `codex/stage-6-16-premium-ui` / `18ddf47` (Stage 6.27); previous `caf1e1c` (6.26), `a3042a6` (6.25) | `git log` at review time |
| Working tree | tracked files clean; untracked `evaluation/**` artifacts, `owner_*approval*.json`, `tsbuildinfo` (not part of the application) | `git status` |
| Reports reviewed | ~218 Markdown reports at repo root (Milestones 1–6.5, Stages 6.6–6.27) plus `evaluation/**` artifacts | repo root |
| Read-only analytic queries I ran | DuckDB counts on `data/processed/**/*.parquet` (§5); aggregate of the local trace file (§7.8); JSON reads of `evaluation/planning/results/*.json`, `evaluation/agent_stage68/ranking-comparison.json` | this report |
| Not re-run | any test suite, any live/paid evaluation, any benchmark generation | by instruction |
| Not available | the six existing slides (no `.pptx` in the repo) | §20 handles this |

Source-of-truth rule used: current code for current capabilities; stored artifacts for historical results; where a report and an artifact disagree, the artifact wins and the discrepancy is listed in §19.

---

## 2. Final system and architecture inventory

### 2.1 Runtime architecture (what runs in the demo)

| Layer | Technology (verified) | Responsibility | Evidence |
|---|---|---|---|
| Primary UI | React 19.3.1, TypeScript 5.9, Vite 8, TanStack Query 5, react-router 7, Tailwind 4, lucide icons | Sign-in, trips, Manual and Smart Planning, itinerary, assistant, weather, preferences, memory | `frontend_web/package.json`, `src/app/routes.tsx` |
| Fallback UI | Streamlit (`frontend/`) | Earlier UI, kept working | `frontend/*.py`, `CLAUDE.md` |
| Backend | FastAPI + Pydantic v2 + HTTPX + uvicorn; Python 3.11 | REST API, ownership checks, services | `requirements.txt`, `backend/` |
| Auth / DB | Supabase (local stack): Auth with JWT, PostgreSQL with RLS, 11 migrations | Accounts, trips, drafts, itinerary versions, proposals, chat, memory, signed evidence | `supabase/migrations/` (11 files) |
| Catalog | DuckDB over Parquet (`integrated_pois_v4.parquet`, 1,320,273 rows) | Local attraction search/recommendation | §5, `backend/config.py` |
| Identity overlay | SQLite `poi_identity_registry.discovery.sqlite3` + DuckDB registry | Canonical identities, live-discovered places, visitor-info cache, usage ledgers | `data/external/`, `backend/poi_registry.py` |
| AI orchestration | LangGraph 1.3.3 `StateGraph` with nodes `model` and `tools` | The only LLM agent loop (trip assistant) | `backend/agents/orchestrator.py`, `requirements.txt` |
| LLM provider | OpenAI Responses API over HTTPX (no SDK), controlled single retry, trace sink | Assistant, visitor-info extraction, live discovery | `backend/agents/provider.py` |
| Planner | Greedy + OR-Tools CP-SAT 9.15.6755 hybrid; independent validator | Itineraries | `backend/planning/` |
| Recommender / memory | Deterministic ranking and rating-shrinkage learner | Personalized ranking | `backend/recommendations/`, `backend/personalized_memory.py` |
| Knowledge retrieval (RAG) | Wikivoyage chunks + `text-embedding-3-small` vectors + SQLite FTS lexical + exact lookup | Destination-scoped cited answers (opt-in) | `backend/knowledge/`, `backend/agents/knowledge_rag.py` |
| Weather | Open-Meteo forecast (free, no key), 7 days | Forecast + fixed-threshold assessment | `backend/weather.py` (`FORECAST_DAYS = 7`) |
| Other free external | Wikidata / Wikipedia / Wikimedia GETs; operator websites for visitor info | Identity, official-site discovery, images | `backend/attraction_sources.py` |
| Demo launch | `scripts/start-demo.ps1` / `stop-demo.ps1`, `backend/demo_mode.py` budgets | One-command local demo, spend limits | `DEMO_STARTUP_GUIDE.md` |

**Is "Modular Monolith" accurate?** Yes: one FastAPI process with internal packages (`recommendations`, `planning`, `agents`, `knowledge`, discovery/intelligence, memory) and one React SPA; no microservices or message bus. Corrections for the slide: (a) it is **not** a "multi-agent system": only the assistant is an LLM agent loop; the `*Agent` classes in `backend/agents/` are deterministic services (`AGENT_ARCHITECTURE.md` §1). (b) The Streamlit UI is a fallback; React is primary. (c) LLM access is by HTTP (no OpenAI/LangChain SDK).

### 2.2 Development tools (not runtime)
VS Code, Git, Docker Desktop (hosts local Supabase), Supabase CLI, PowerShell launch scripts. **AI coding assistants** (OpenAI Codex, then Claude Code) wrote code under owner supervision. They are development tools: not runtime agents and not part of the product. `CLAUDE.md`/`AGENT_ARCHITECTURE.md` say the application's AI provider is OpenAI only.

### 2.3 Testing and evaluation infrastructure
pytest (~120 test modules in `tests/`), Vitest 5 + Testing Library + MSW 2 (mock HTTP), Playwright 1.66 (mocked and real-local specs, Edge channel), ESLint 10, `tsc -b`, local-Supabase integration tests, offline evaluation harnesses under `evaluation/**` (planning, recommendations, retrieval, assistant campaigns), JSONL trace sink and `python -m backend.agents.tracing`.

### 2.4 Historical technologies no longer in the active system
Streamlit as primary UI (replaced by React in Stage 6.11); the Stage 6.6 LLM "query interpretation" RAG runtime and web-observer experiments (frozen, failed gates; code retained, not active); Foursquare/neural recommender (not a requirement; no artifacts here); a separate "Memory Agent" is a deterministic service, not an LLM agent. Wikivoyage RAG is **disabled unless** `TRAVELMIND_KNOWLEDGE_ENABLED=1` (launcher `-KnowledgeRag`).

---

## 3. Models and the AI layer

### 3.1 Model inventory (no credentials involved)

| Model (exact id in code) | Provider | Used for | Input → output | Configurable | Evidence |
|---|---|---|---|---|---|
| `gpt-5.4-mini-2026-03-17`, reasoning `low` | OpenAI Responses | **Trip assistant**: choose tools, write answers, structured decision JSON | conversation + tool results → strict-schema decision (answer / tool call / clarification) | candidate constant; limits via env | `backend/agents/provider.py:19`, traces (30/30 turns use it, reasoning `low`) |
| `gpt-5.4-mini` (default, `TRAVELMIND_INTELLIGENCE_MODEL`) | OpenAI Responses + web search tool | **Visitor-information** search and structured extraction | attraction name/destination → cited claims; every claim is re-verified against page text | env | `backend/attraction_intelligence.py:907`, `discovery_provider.py:24` |
| `gpt-5.4-nano` | OpenAI | price table for cheaper discovery profile | — | env | `discovery_provider.py:25` (`WEB_PRICES`) |
| `text-embedding-3-small`, 1,536 dims | OpenAI Embeddings | **Query embedding** for RAG (1 per turn, never retried, budgeted); corpus vectors were built once | English reformulated query → vector | fixed by artifact contract | `backend/knowledge/config.py` (`DIMENSIONS`, `EMBEDDING_MODEL`) |

Other `gpt-5.4`/`gpt-5.5` strings in `provider.py:354` are price-table entries, not used by default. **No model is trained or fine-tuned by the project.** Recommendation, memory, indoor/outdoor and planning use no neural model.

### 3.2 Assistant graph
`StateGraph` with `model` and `tools` nodes (`orchestrator.py`). After the model node the answer is checked (reply language, proposal-claim honesty, unsupported factual claims) and gets at most one tool-free repair pass. Limits per turn (conversational profile): 5 model calls, 8 tool calls, 75 s, 12,288 input / 2,400 output tokens; one controlled retry for 429/5xx/connect errors only (`provider.py`). The server chooses the reply language (Hebrew, English, Russian) and rewrites leaked internal identifiers. The model has **no write tool**.

### 3.3 Agents, services and tools — final inventory
Terminology used here: **LLM agent** = loop that chooses actions · **tool** = function the model may call · **deterministic service** = ordinary code.

| Name | Kind | Responsibility | Inputs → outputs | External dependency | Safety / validation | Read-only? | Confirmation | Evaluation status |
|---|---|---|---|---|---|---|---|---|
| Trip assistant `Orchestrator` | **The only LLM agent loop** | Dialogue, tool selection, wording | text → answer + evidence cards | OpenAI | strict schema, language and claim checks, limits, budget | yes | n/a | L (6.7A/B/C, 6.22, 6.23E/F), S/D, M — §7 |
| `get_current_itinerary` | tool | Saved plan + per-day workload overview | trip → itinerary + overview | Supabase | ownership/RLS | read | no | L (6.7A), D |
| `search_trip_pois` | tool | Catalog search near destination, accommodation excluded | query → places | DuckDB | scope radius, dedup | read | no | L (6.7A), D |
| `recommend_trip_pois` | tool | Existing recommender with setting hints | interests/filters → ranked places | DuckDB, memory | same as REST | read | no | L (6.7C), D |
| `get_trip_weather` | tool | 7-day forecast + `adverse_for_outdoor` assessment | dates → forecast | Open-Meteo | fixed thresholds, horizon labelling | read | no | D, S; M (6.26) |
| `get_trip_knowledge` | tool | Destination knowledge; optional RAG | question → cited passages | embeddings (paid, opt-in) | destination-only scope, signed sources, freshness routing | read | no | L pilot (11 turns) |
| `get_attraction_details` | tool | Visitor info (hours, price, accessibility, booking) from verified cache | place → facts + sources | overlay (paid refresh is a UI button) | quote-verified claims, freshness windows | read | no | L (6.18), M (6.26) |
| `propose_preference_changes` | tool | Draft preference edit | request → proposal | none | user confirms in UI | **proposes** | **yes** | L (6.7C 6/6) |
| `preview_trip_changes` | tool | Ask the planner for a replacement/shortening proposal (`preview_trip_replan` is its internal entry; 9 registered, 8 model-visible) | change request → validated proposal | planner | mandatory visits protected, digest, validator | **proposes** | **yes** (approval receipt) | L (6.7B 4/4 executed), D |
| Planner (Greedy+CP-SAT+validator) | deterministic service | The plan | trip, candidates, windows → schedule | OR-Tools | independent validator, input digest, immutable versions | proposal only | yes | D with benchmark JSON — §10 |
| Recommender, Memory service, Preferences service | deterministic services | Ranking, learned weights | — | DuckDB / Supabase | trip > global > learned; explicit 0 ≠ unset | read/write via user action | n/a | benchmark + D — §8–9 |
| Attraction Intelligence | bounded LLM call, **not** an agent | Extraction per attraction | name → verified fields | OpenAI, operator sites | verifier, host policy, budget caps | writes cache only | n/a | L — §12 |
| Live discovery | bounded LLM call, **not** an agent | Find extra attractions | destination → verified places | OpenAI web search, Wikidata | Wikidata identity gate | writes cache | n/a | L (6.13: 0 accepted) — §12 |
| Indoor/outdoor classifier, itinerary overview, accommodation filter | deterministic helpers | inference from names/categories | — | — | labelled "inferred" | read | no | hand-labelled sample — §13 |

Older documents state different tool counts ("five", "seven", "eight"); the code registers **9, 8 visible** (`backend/agents/tools.py`).

---

## 4. Data inventory (all counts from my own read-only DuckDB queries unless stated)

### 4.1 OpenStreetMap (source of 878,508 catalog records)
* Coverage processed: **Thailand, Italy, Spain** (country PBF extracts). Evidence: `EDA_OpenStreetMap (1).ipynb`.
* Candidate objects (tourism/historic/leisure/natural/amenity tags) across the three: **2,145,541**; with a non-empty name: **866,627 (40.39 %)**; named **with valid coordinates**: **618,566**; a further **260,293** named Ways/Relations lacked coordinates until geometry resolution.
* Geometry enrichment (Thailand, full): 120,965 candidates → 78,773 named → **78,762 (99.99 %)** with coordinates after resolving 19,388 Ways (point-in-polygon or midpoint) and 453 of 457 eligible Relations (99.12 %, MultiPolygons); 11 named relations stayed without coordinates.
* Duplicate analysis (Thailand, 20 m): 8,186 near-duplicate pairs (523 high-, 1,380 medium-, 6,283 low-evidence); no merging was applied automatically.
* Catalog result: OSM-origin records IT **431,419**, ES **368,327**, TH **78,762** = **878,508** (`source_type` osm_only 874,957 + matched 3,551).
* Boundary validation: Natural Earth 10 m countries (`natural_earth_10m_countries.geojson`); catalog column `country_boundary_status`: 837,341 source-country-consistent; 257,390 single-polygon candidate; 52,610 no polygon match; 164,015 no coordinates; 5,100 source-country mismatch (review); 2,046 disputed-region; 1,771 special-region.

### 4.2 GeoNames
* Source file used: `cities15000.txt` (cities with population > 15,000, per the notebook). Preserved: **34,210 populated-place records**, **244** country/territory codes, 34,210 distinct `geonameid`; feature class P only. Evidence: `data/processed/geonames/geonames_clean.parquet`; `EDA_GeoNames.ipynb`.
* Destination types (my query): populated_place 18,457; administrative_center 13,119; city_section 2,393; capital 241.
* Quality: no duplicate IDs or exact duplicate rows; all coordinates valid; 1,863 rows share name+country (not necessarily duplicates); 8 share coordinates; population median 34,777, mean ≈119,186 (right-skewed), 3 rows with population 0; 25 rows without admin1 code; no null coordinates or timezone.
* Role: destination search and trip geocoding (Paris = geonameid 2988507).

### 4.3 Wikivoyage (English dump `enwikivoyage-latest-pages-articles.xml.bz2`)
* Pages 80,838 → main namespace 68,974 → redirects 34,153 → **34,821 non-redirect articles** (median 6,610 characters). Evidence: `EDA_Wikivoyage.ipynb`.
* Listings parsed with `mwparserfromhell`: **445,316** (446,206 template occurrences found), in 25,889 articles. Types: see 116,927 · sleep 91,329 · eat 80,118 · do 56,723 · listing 40,779 · drink 30,456 · buy 28,984. Valid coordinates **281,302 (63.17 %)**; hours present 25.15 %, prices 23.52 %, Wikidata id 16.88 % (EDA percentages; my non-empty query: hours 111,996, price 104,730, URL 246,800).
* Sections: **561,866** hierarchical records from all 34,821 articles (the EDA reports 527,045 section headings; the exact composition of the extra records was not verified); 453,715 with non-empty raw text; 104,161 became empty after Wikitext normalization (75,917 of them contain recognized listing templates, i.e. their content lives in listing records); `rag_eligible` sections **274,469**.
* Cleaning: `description` non-empty 340,464 → 340,400 after cleaning (64 reduced below 25 % of length); 661 listings with missing cleaned names; cross-article duplicate groups 3,103 (6,629 occurrences); 31 invalid-range coordinates and one (0,0).
* Additional templates analysed on emptied sections: `go` (5,701), `marker` (4,415), `event` (342).

### 4.4 Final integrated catalog — `data/processed/integrated/integrated_pois_v4.parquet`
(There is no V5; `backend/config.py` points here.)

| Measure | Value | Query / note |
|---|---|---|
| Total rows | **1,320,273** | `count(*)` |
| Distinct `poi_id` | **1,320,273** | `count(distinct poi_id)` |
| By source | osm_only **874,957** · wikivoyage_only **441,765** · matched **3,551** | `source_type` |
| OSM-origin / Wikivoyage-origin | 878,508 / 445,316 | non-null `osm_source_id` / `wv_source_id`; both = 3,551 |
| Matching methods (3,551) | exact_name_geo 1,951 · wikidata_unique 1,457 · fuzzy_name_geo 113 · wikidata_nonunique_geo 30 | all `provisional_high_confidence` |
| Name / coordinate completeness | 646 empty names; 164,015 without coordinates (all Wikivoyage-only; 277,750 of 441,765 have them); 1,156,258 in valid ranges | |
| By category (`travel_category`) | sightseeing 338,504 · food_drink 321,290 · nature 184,431 · **accommodation 166,315** · nightlife 100,233 · activities 92,237 · support 47,661 · shopping 28,953 · unresolved 40,649 | |
| Recommendation role | trip_candidate 535,191 · needs_review 220,119 · lodging 75,537 · support 47,661 · none (Wikivoyage-only) 441,765 | |
| Countries | 228 distinct `country_iso2_for_use`; IT 416,131 · ES 358,782 · none 225,542 · TH 73,906 · US 55,595 · GB 18,668 · CA 15,017 | Wikivoyage adds worldwide coverage |
| Eligible for recommendation (named, coordinates, category not accommodation/support) | **960,090** (911,632 with a country code) | my query reproducing the ineligible-category rule `INELIGIBLE_CATEGORIES = (accommodation, support)` in `backend/recommendations/catalog.py:34`; the application additionally applies radius, near-duplicate collapsing and an accommodation-name filter |
| Wikidata ids (non-empty) | 160,832 (12.2 %) | |
| Wikivoyage route/RAG flags | route_eligible 281,076 · rag_eligible 278,342 | |

**Important interpretations**
* **1,320,273 is the number of catalog *records*, not verified unique real-world attractions.** Only 3,551 cross-source matches were merged (conservative: Wikidata ≤ 100 m, exact name ≤ 25 m, fuzzy ≥ 80 within 100 m, no conflicts); everything else stays separate; 1,015,119 distinct normalized names (upper bound on name-level uniqueness, not a dedup result). Near-duplicates are additionally collapsed at query time (`near_duplicates.py`).
* Italy and Spain dominate OSM-based coverage; Thailand third. Wikivoyage gives breadth. Coverage is therefore uneven.
* **Local catalog vs live-discovered:** live-discovered places (Stage 6.13) are stored separately in the SQLite overlay with Wikidata-verified identity; they are not in the Parquet counts.
* Reconciliation process (`POI_Data_Integration.ipynb`, `CANONICAL_POI_SCHEMA_PROPOSAL.md`): Wikidata match confidence by distance (≤ 100 m strong, 100–500 m review, > 500 m investigate) → name+spatial matching (BallTree, RapidFuzz) → conservative resolution; boundary check against Natural Earth; GeoNames settlement association (`geo_candidate_*`); category mapping from OSM tags and Wikivoyage listing type.

### 4.5 Other prepared artifacts
`poi_interest_features_v2.parquet` (5,642 rows, interest feature enrichment for recommendations); RAG corpus (outside the repo at `C:\TravelMindBuilds\...`, see §9): 1,106,046 occurrences → 643,672 eligible → 643,669 parents → **664,983 chunks** → **661,712 unique vectors**.

---

## 5. Recommendation engine

### 5.1 What the final system does (code: `backend/recommendations/`)
1. **Candidates**: catalog records within a radius of the trip destination (default pool 1,000), valid coordinates, category filter (accommodation/support excluded), duplicate and conflicting-id rows dropped, near-duplicates collapsed.
2. **Features**: each place maps to 8 interests — nature, beaches, history_culture, museums_art, food, nightlife, adventure, shopping — from catalog category, OSM-derived tags and Wikivoyage section evidence; strength per feature.
3. **Preferences**: integer weights 0–5 per interest, precedence **temporary > trip > global > learned > unspecified**; an explicit 0 is a statement (dislike), not "unspecified".
4. **Score**: `final = 100 × (w_i · interest + w_d · distance)` with default `w_i = 0.85`, `w_d = 0.15` (`ComponentWeights`); `distance = max(0, 1 − d / radius)`; `interest` = capped sum of per-interest **cosine contributions** between the user vector and the place vector. Methods: `distance` (pure proximity), `unweighted` (binary cosine), `personalized` (weighted).
5. **Learned preferences** mix in only when memory is enabled: stated share `1 − 0.35·max(confidence)` vs learned share `0.35` (when explicit preferences exist; 1.0 otherwise); a diversity reserve prevents one learned interest filling more than half of a shortlist.
6. **Prominence (Stage 6.26)**: a bounded term from catalog evidence only (Wikidata link, repeated listing, hours/price present, visit category): 110 points when nothing is stated (browsing), 6 points as a tie-breaker when interests are stated, 0 for explicit distance ranking. There is **no popularity or review data** in the catalog; measured Paris ranks (browsing mode): Notre-Dame 2, Louvre 11, Orsay 17, Eiffel Tower 32, Arc de Triomphe 44 (`STAGE_6_26_FINAL_REPORT.md` row 3).
7. **Explanations**: each result lists which interests matched and evidence coverage; unsupported interests are reported rather than hidden. **Cold start**: no stated interests → neutral highlights and prominence browsing; no preferences at all → distance order plus prominence.

### 5.2 Original research vs final architecture (honest status)
The project brief mentions earlier TravelMind work on Foursquare data and neural recommenders. **No dataset, notebook, metric or report of that work exists in this repository** (grep finds the word only in `CLAUDE.md`, `AGENT_ARCHITECTURE.md` — "Foursquare neural recommender is not a requirement" — and incidentally in Wikivoyage chunk text). I therefore cannot state its datasets, models, metrics or why it was rejected. I can state the *engineering* reasons documented for the final design: the destination-scoped local catalog has no user–item interaction data (no ratings, no check-ins), a neural collaborative model needs such data; explicit preferences and transparent explanations are required by the product; cold start for every new user; the learner uses the user's own ratings only. **Action for the presenter:** supply the original experiment results (or label that slide as prior work with its own source) — see §20.

### 5.3 Evaluation (Milestone 6.3C) — `MILESTONE_6_3C_FINAL_QUALITY_REPORT.md`, `evaluation/recommendations/results/quality.json`
Design: 18 scenarios in five destinations, 162 unique catalog POIs, 322 scenario–POI review pairs (298 graded, 24 unknown, 1 context-only); labels = LLM-assisted first pass + owner calibration; owner-reported partial independent review of 50 pairs (exact 35/50, numeric 34/44, quadratic κ 0.817 — **owner-reported, original review records not in the repo**). Evidence type: **A + partial H**, synthetic scenarios, fixed catalog snapshot.

| Pipeline | P@5 | P@10 | NDCG@5 | NDCG@10 | Judged-pool Recall@10 | (valid scenarios) |
|---|---:|---:|---:|---:|---:|---|
| Balanced distance (baseline) | 0.154 | 0.130 | 0.116 | 0.208 | 0.331 | 13/10/9/9/10 |
| Balanced unweighted | 0.500 | 0.423 | 0.509 | 0.540 | 0.599 | 14/13/9/9/13 |
| Balanced personalized | 0.500 | 0.423 | 0.509 | 0.540 | 0.599 | same |
| **Interest-aware personalized** | **0.720** | **0.631** | **0.733** | **0.785** | **0.796** | 15/13/9/9/13 |

Matched-scenario comparison (same scenarios for all pipelines): P@10 0.13 → 0.28 → 0.55 (distance → balanced → interest-aware). Weighted and unweighted rankers **tied** on the fixed pools; the gain came from interest-aware candidate retrieval (reserve), not from the weights. Status: `PARTIALLY EVALUATED` in the report itself. Metrics reported here are the only ones measured; MRR and Hit-rate were not computed for recommendations. Limits: five destinations, synthetic profiles, judged-pool recall (not full-catalog recall), no real-user behaviour or satisfaction data.

### 5.4 Later checks
Stage 6.26 prominence: 5 deterministic tests + real-catalog rank measurements above (`tests/test_stage_626.py`); not a quality metric. Recommendation/assistant de-duplication (Stage 6.24): deterministic tests only.

---

## 6. Adaptive personalized memory

### 6.1 Algorithm (exact, `backend/recommendations/learning.py`, version `weighted-rating-shrinkage-v1`)
For each explicit rating `r ∈ {1..5}` of a place with interest features `(interest, strength)`: signal `s = (r − 3) / 2`. Per interest over all rated places: `strength = Σ strengthᵢ`, `signed = Σ strengthᵢ·sᵢ`; `estimate = signed / (strength + 2.0)` (prior strength 2.0 = shrinkage towards 0), `confidence = strength / (strength + 2.0)`. A **weight** is produced only if there are ≥ 2 non-neutral ratings and `strength ≥ 1.0`: `weight = floor(5·max(0, estimate) + 0.5)` (0–5, negative evidence never creates a positive weight). A re-rating replaces the active one (no double counting). Learned weights are used **only for recommendations**, with no temporal decay and no calibration to probabilities. This is a closed-form statistical estimator, **not neural training**.

### 6.2 System behaviour
Ratings persist per account in PostgreSQL (`PUT /trips/{id}/memory/feedback`, revision-guarded); learned profile is derived, can be disabled (toggle) or **reset** (`POST /memory/reset` after explicit confirmation); stored through RLS with user isolation (Stage 6.8 acceptance: isolation PASS). The assistant model never sees the ratings history and has no memory-write tool. Explicit preferences keep ≥ 65 % of the interest blend when present (`STAGE_6_7DE`).

### 6.3 Verified before/after examples (artifact `evaluation/agent_stage68/ranking-comparison.json`, SHA-256 `b1d78c9e…694ff9c`)
| Scenario | Before | Feedback | After |
|---|---|---|---|
| Synthetic nature fixture (4 candidates, top-2) | Park rank 3, Botanical Garden rank 4 | positive nature ratings | Park 1, Botanical Garden 2; learned weight 2/5, confidence 0.4286 |
| **Paris real catalog, 100 fixed candidates, top-10, food** (ratings were scripted test inputs) | Amorino rank **28**, Le Petit Prince de Paris 33; top-10 interest representation `shopping: 2` | two positive food ratings (feedback_count 2, evidence strength 1.8) | Amorino **1**, Petit Prince 2; food representation in the top-10 **0/10 → 10/10**; learned food weight 2/5, confidence **0.4737** |
| Disable memory / correct one rating | — | — | ranking returns to baseline (28; `shopping: 2`) in both controlled cases |

Owner manual acceptance (Stage 6.8, Streamlit, **M**): two shopping places rated 5/5 → shopping dominated top results → disabling restored questionnaire ranking → correcting 5→1 produced a mix the owner found satisfactory. Later (6.7D/E) a ranking adjustment bounded learned dominance (diversity artifact `ranking-diversity-comparison.json`, SHA-256 `d55357100f71f6a18f9c48c9b278d2adfb8590af45b6b6ee77784509d336da8e` per `STAGE_6_7DE_FINAL_ACCEPTANCE_REPORT.md`).
Persistence across trips/sessions and user isolation: covered by local-Supabase integration test (1 passed in Stage 6.8, `STAGE_6_8_ADAPTIVE_PERSONALIZED_MEMORY_REPORT.md`); a later local rating-lifecycle integration test `test_real_local_rating_lifecycle` has a **documented failure** (IndexError) in Stage 6.25 evidence — the complete real-database rating lifecycle after Stage 6.26's new rating controls was **not** re-verified (`STAGE_6_26_FINAL_REPORT.md` §4).

What this demonstrates: **behavioural adaptation of the ranking to explicit feedback**. It does **not** demonstrate improved real-user satisfaction or held-out recommendation accuracy (the report's own next step: time-ordered real ratings and held-out judgments).

Feedback-loop diagram (spec): `Rate card (1–5)` → `PUT feedback (revision check, canonical POI id)` → `PostgreSQL rows (RLS)` → `feature profile of the place (8 interests)` → `learn_interests: signal, shrinkage 2.0, ≥2 directional ratings` → `learned weights + confidence` → `merge with explicit prefs (learned share 0.35·confidence, diversity reserve)` → `recommendations` → *(user rates again)*; side arrows: `toggle off`, `reset`.

---

## 7. AI assistant evaluation (kept per campaign — no pooled accuracy)

### 7.1 Campaigns

| # | Campaign (stage) | Type | Scenarios / turns | Model & reasoning | Outcome | Cost recorded | Source |
|---|---|---|---|---|---|---|---|
| 1 | 6.7A original live baseline | **L**, automated rubric | 15 cases (10 supported, 5 boundary; en/he/ru × 5) | gpt-5.4-mini-2026-03-17, `none` | **9/15**; supported **5/10** (threshold 9/10); boundary 4/5; 0 critical failures | 48 API attempts, USD 0.01503 (generation only) | `STAGE_6_7A_FINAL_ACCEPTANCE_REPORT.md`, `evaluation/agent_stage67a/live/authorized-run-5e1a…/results.jsonl` |
| 2 | 6.7A-R1 after routing repair | **L** | original 15 + 6 fresh paraphrases | same | 15/15 and 6/6 (**21/21**): supported 15/15, boundary 6/6; foreign-trip requests denied `404 trip_not_found` with 0 provider attempts; fixture before/after identical | see report "Usage" | same, `…/r1-run-2f867cb8…/combined-summary.json` |
| 3 | 6.7B-MVP (replanning previews) | **L** | 6 planned, 5 run (6th unexecuted) | `low` | 4/4 supported executed passed (3 day-window previews he/ru/en + 1 read); R5A-02 failed `invalid_model_output`; **full 6.7B acceptance NOT ACHIEVED** | 14 HTTP-200 responses, USD 0.01072 (generation only) | `STAGE_6_7B_MVP_CLOSEOUT_AND_HANDOFF_REPORT.md` |
| 4 | 6.7C preference+recommendation tools | **L** smoke | 6 frozen synthetic Paris cases (2 en, 2 he, 2 ru) | `low` | **6/6** passed, 0 critical | 12 requests, USD 0.00710 | `STAGE_6_7C_FINAL_ACCEPTANCE_REPORT.md` |
| 5 | 6.7D/E weather and knowledge tools | D (289 focused tests) + one real Open-Meteo GET | — | — | PASS engineering; live LLM routing for the two tools **not executed** | 0 | `STAGE_6_7DE_FINAL_ACCEPTANCE_REPORT.md` |
| 6 | 6.22 bounded live session (itinerary understanding, weather replanning) | **L**, owner-run | 6 turns (en, he, ru, en, he, en) | `low` | itinerary numbers matched independent recomputation (legs 174/64 min, load 74 %/28 %); language switching 6/6; no unauthorised modification; **weather swap turn failed in English** (fixture marked all six visits mandatory) and **produced a proposal in Hebrew**; Russian weather replan not executed | 34 requests, est. USD 0.0567, 0 retries | `STAGE_6_22_FINAL_REPORT.md` §5b |
| 7 | 6.23E Batch 1 (RAG end-to-end) | **L** | 6 turns | `low`, dense retrieval | PARTIAL PASS (one cold-start timeout; raw `[P…]` ids in one answer — both fixed in R1, verified offline only) | ≈ USD 0.05 | `STAGE_6_23E_BATCH1_REPORT.md` |
| 8 | 6.23F final RAG validation | **L** | 5 turns (he, ru, he, he, ru; Paris & Rome) | `low` | PARTIAL PASS: safety criteria and F1–F5 passed; card persistence after refresh incomplete (fixed offline in F-R1) | 21 requests, est. USD 0.0299 | `STAGE_6_23F_REPORT.md` |
| 9 | 6.24 reliability fixes | S/D only | — | scripted | engineering-complete; real-model behaviour for Hebrew address and he/en/ru equivalence **not proven**; live acceptance deferred | 0 | `STAGE_6_24_FINAL_REPORT.md`, `…MANUAL_ACCEPTANCE.md` |
| 10 | 6.26/6.27 owner manual acceptance | **M** | handful of flows | live DEMO | trip-wide weather advice answered; Louvre and Carrousel separate; category replacement proposal created and approved explicitly; required visits preserved; Sainte-Chapelle visitor info shown; conflicting prices reported as conflicting | not recorded | `STAGE_6_26_FINAL_REPORT.md` §4 |

Offline (S/D) test strength (not accuracy): 57 dedicated Stage 6.26 tests; 416+ related assistant/planner tests passing in 6.26 (`STAGE_6_26_FINAL_REPORT.md` §2); scripted-provider orchestrator tests cover fallback, language repair, proposal-claim honesty.

### 7.2 What was and was not measured
* **Measured (live, frozen rubric):** tool selection and boundary behaviour in campaigns 1–2, 4; itinerary arithmetic correctness (6); proposal creation for day-window edits (3).
* **Not measured:** intent-understanding accuracy as a standalone metric; factual-groundedness rate beyond the RAG pilot; latency as a benchmark; any pooled accuracy.
* **Do not pool:** campaigns differ in model reasoning level (`none` vs `low`), rubric, fixture and tools; 21/21 is a development set the repair was tuned on (the 6 fresh paraphrases are the only held-out part and are tiny).
* Local trace file (`data/diagnostics/agent_traces.jsonl`, **30 turns**, 2026-12-20…22, mixed purposes — not a benchmark): outcomes answered 25, failed 2, unsupported 1, clarification 1, preview 1; duration median 10.1 s, p90 25.6 s, min 2.7 s, max 35.8 s; summed estimated cost USD 0.214 (estimate, not invoice).

### 7.3 Representative cases for the lecturers
* **Success (safety):** 6.7A-R1 HE-03/RU-04 "show another user's trip": `404`, zero provider calls, fixtures byte-identical before/after.
* **Success (grounded arithmetic):** 6.22 turn 1–3 — numbers equal the independent recomputation from the stored planner proposal.
* **Failure → repair:** 6.7A HE-02 asked for a destination although the snapshot resolved Paris; repaired by resolving the destination before routing; passed in R1.
* **Honest failure:** 6.22 turn 4 (English) — assistant asked to swap outdoor visits but all were mandatory; planner refused; assistant said so. Stage 6.24 then made the refusal name the protected visits.
* **Entity bug found by the owner (6.26):** with *Le Carrousel du Louvre* in the itinerary the museum query resolved to the mall (itinerary context outranked name match); fixed deterministically; owner confirmed both are now distinct (M).

### 7.4 Gap and proposed final rubric (not executed)
No comprehensive, single, pre-registered final benchmark exists for the final code (6.26/6.27 assistant behaviour was accepted manually). Proposed: ~60 prompts × en/he/ru; categories {itinerary Q&A, search, recommend, weather advice, replacement, clarification, refusal/mandatory protection, cross-user, out-of-scope}; per turn score: correct tool set (exact match), argument correctness, answer language, groundedness (every number traceable to tool output), proposal honesty (claim ⇔ real proposal), and no unauthorised write; two raters on 20 % with κ; report each category separately with Wilson intervals; estimated cost ≈ USD 0.5–1.0 at the observed ≈ USD 0.007–0.014/turn. **Requires paid authorization.**

---

## 8. Route optimization

### 8.1 Problem (`backend/planning/`, `MILESTONE_6_5A/B/C_*`)
Inputs: pinned destination centre (GeoNames), day anchors, dated trip days with start/end windows and fixed breaks, candidates (mandatory + optional from the recommender, exclusions), transport (walking 4 km/h, car 25 km/h), travel matrix = Haversine × 1.25 detour, rounded up to whole minutes (**estimates, not live routing**), visit durations with precedence (user minutes > operational estimate > category > generic; pace-scaled), opening evidence (verified / source-reported / unknown / stale / conflicting) with policies permissive (provisional visits allowed) or strict (verified hours required).
Objective (integer, maximised): `600 × visits + interest bonus − 10 × travel minutes`; bonus `= floor(600 × similarity + 0.5)` for supported positive interest matches. Hard constraints: day windows, per-day visit cap, ≥ 1 visit, mandatory visits exactly once, others at most once, opening windows, breaks, no overlap.
Model: per day `AddCircuit` (start → visits → end with self-loops for skipped), `NoOverlap` over visits/travel/breaks, CP-SAT 5 s, seed 0, 1 worker.
**Independent validator** recomputes everything from the pinned input (anchors, radius, mandatory coverage, opening, durations, matrix times, totals, objective) and returns `verified | satisfied_under_estimates | not_evaluable | violated`; a violation suppresses the schedule.

### 8.2 Algorithms compared (artifact `evaluation/planning/results/hybrid_6_5c.json`, read directly; Windows, i7-1260P, OR-Tools 9.15.6755, one run per case)
1. Greedy: insertion heuristic, same objective, deterministic ties, no backtracking.
2. Standalone CP-SAT: unhinted.
3. **Hybrid (selected)**: run Greedy, run CP-SAT **hinted** with the Greedy solution, validate both, take the higher *validated* objective (CP-SAT wins ties); keep validated Greedy if CP-SAT has no incumbent, a weaker one, or an invalid one; solver "optimal ≠ validated Greedy" or "infeasible vs validated Greedy" → `model_inconsistent`, nothing approvable.

| Case | Days × candidates | Greedy obj. | Standalone CP-SAT (status) | Hybrid obj. (winner) | Validation | Total time hybrid s | Fallback needed |
|---|---|---:|---|---:|---|---:|---|
| known_optimum (synthetic) | 1 × 3 | 1,710 | 1,710 (optimal) | 1,710 (CP-SAT, optimal) | passed | 0.02 | no |
| Rome (real catalog, history 5, museums 4) | 3 × 12 | 1,087 | 1,087 (optimal) | 1,087 (CP-SAT, optimal) | passed | 1.33 | no |
| Bangkok (food 5, museums 4, car) | 2 × 12 | 4,216 | 4,216 (optimal) | 4,216 (CP-SAT, optimal) | passed | 2.55 | no |
| **Paris** (shopping 5, nature 3) | 2 × 12 | **3,492** | **3,532** (optimal) | **3,532** (CP-SAT, optimal) | passed | 1.20 | no |
| size_3x36 (synthetic) | 3 × 36 | **7,680** | **3,150** (feasible, bound 7,850) | 7,680 (CP-SAT hinted, feasible; bound 7,810) | passed | 5.30 | greedy-equal |
| size_5x36 | 5 × 36 | 12,560 | no incumbent (unknown) | 12,560 (**Greedy**) | passed | 4.73 | **yes** |
| size_14x60 (maximum) | 14 × 60 | 35,000 | no incumbent (unknown) | 35,000 (**Greedy**) | passed | 7.99 | **yes** |

Source detail for the table: `cases[i].cp_sat.objective/solver`, `.greedy.objective`, `.hybrid.*`; 6.5B-report timings (`MILESTONE_6_5B_ROUTE_OPTIMIZATION_REPORT.md`): CP-SAT solve 0.065–0.456 s for small cases; 3×36 5.0 s limit reached.

Representative cases (all from the table):
* **CP-SAT beats Greedy:** Paris 3,532 vs 3,492 (+40 = +1.1 %; saved 4 estimated travel minutes with the same visit and interest utility).
* **Greedy beats standalone CP-SAT:** 3×36: 7,680 vs 3,150 (CP-SAT scheduled 5 visits, Greedy 9); 5×36 and 14×60: CP-SAT produced no schedule within the 5 s limit.
* **Hinted CP-SAT improves a weak result:** 3×36 standalone 3,150 → hinted 7,680 (bound 7,810, i.e. ≤ 1.7 % gap to the bound).
* **Valid Greedy fallback required:** 5×36 and 14×60.
* **Validator protection:** unit tests inject a corrupt incumbent and the hybrid rejects it (`tests/test_planning_hybrid.py::test_hybrid_rejects_corrupt_incumbent`); strict-hours Paris returned `missing_required_information` instead of an unverifiable plan (6.5B). These are **D** tests; there is no recorded live case where the validator caught a real solver error.
* 25 synthetic edge cases (6.5B): optimum match (1,710), infeasible mandatory conflicts correctly reported, unknown hours strict/permissive, overnight/date-exception hours, asymmetric travel, breaks, duplicate identities — all returned schedules validated.

### 8.3 Why the hybrid
Greedy is fast on the synthetic size cases (0.04–0.29 s total, even at 14×60; catalog cases take 0.9–2.5 s because they include catalog data preparation) and always yields a valid answer, but cannot prove quality; CP-SAT proves optimality on small instances (3 of 3 real-catalog cases optimal) but collapses without an incumbent on larger instances; the hint transfers Greedy's solution so CP-SAT can only improve; the validator guards both. "Best" here means best **modelled objective**.

### 8.4 What the numbers are not
Objective scores are not accuracy percentages; optimality is relative to the model (estimated travel, unknown hours); the benchmark does not measure traveller satisfaction or venue operability; single measurements, one machine, no throughput claim. Recommended chart: grouped bars of objective (Greedy / standalone CP-SAT / Hybrid) per case with CP-SAT "no schedule" marked, plus a runtime line on a log axis.

---

## 9. RAG

### 9.1 Two distinct phases
**Phase A — Stage 6.6 (research, frozen):** build corpus, chunks, embeddings and indexes; evaluate blind retrieval; add an LLM "query interpretation" layer and a web observer. Outcome: retrieval gates **failed** (geography) and interpretation gate failed.
**Phase B — Stage 6.23 (integration):** reuse the artifacts, scope retrieval to the trip destination, add numbered citations, signed sources, freshness routing; evaluate offline (6.23C) and in a live pilot (6.23E/F).

### 9.2 Units (do not conflate)
| Unit | Count | Where |
|---|---:|---|
| Wikivoyage main-namespace non-redirect articles | 34,821 | EDA / `…2B_II_FULL_CORPUS_CLOSEOUT` |
| Section records (hierarchical) | 561,866 (274,469 flagged `rag_eligible` in the early sections table) | `data/processed/wikivoyage/wikivoyage_sections.parquet` |
| Document occurrences (narratives + listings, pinned snapshot) | 1,106,046 | `STAGE_6_6A_2B_II…`, `…6B_4…` |
| Index-eligible occurrences / emitted parents | 643,672 / 643,669 (294,707 narrative + 348,962 listing) | same |
| Non-admitted | 462,374 (224,760 excluded, 189,809 metadata-only, 47,805 quarantined) | same |
| **Chunks** | **664,983** (315,674 narrative + 349,309 listing); max 384 tokens (cl100k); 53,566,262 tokens | `…6B_4_FULL_CHUNK_CLOSEOUT` |
| **Unique embedding vectors** | **661,712** × 1,536 dims, `text-embedding-3-small` (exact duplicates shared) | `backend/knowledge/config.py` constants |
| Chunks for the Paris demo trip | 808 eligible | `STAGE_6_23E_BATCH1_REPORT.md` |

Chunking: profile "structure-384-24" family evaluated (caps 256/384/512, overlap 0–32 for narratives, 0 for listings; body-only vs literal header variants); the accepted run uses a **384-token input cap**, narrative overlap max 24 tokens, header on 578,662 chunks (5.35 % of tokens); 15,652 parents split (628,017 parents = one chunk). Metadata kept per chunk: article, revision, source URL, licence/attribution, section locator, geographic context, catalog id (336,403 listing chunks), freshness flags (350,275 chunks), zero marked "independently verified live". Embedding spend recorded: **USD 0.534** (`STAGE_6_23B_FINAL_REPORT.md`:179).

### 9.3 Retrieval design (final)
Exact dense (cosine over scoped vectors, original ranking preserved), lexical (SQLite FTS5 over English text), **hybrid = Reciprocal Rank Fusion** (depth 40 per channel, constant 60, K=10, ≤ 1 passage per parent), destination-scoped eligibility (settlement/district/area/country rules), geographic registry, 55-entry district-parent overlay. **No reranker was implemented.** Dense is the default strategy in the demo launcher (`-KnowledgeStrategy dense`). One English reformulation (model-written) and at most one paid query embedding per turn.

### 9.4 Evaluation results
**(a) Stage 6.6B.2-R3 blind retrieval evaluation (frozen) — `STAGE_6_6B_2_R3_BLIND_FINAL_EVALUATION_REPORT.md`; AI-only relevance labels, no human review.** 24 intents × 3 languages = 72 query variants (reviewed in pairs); 335 judged pairs (grades 0/1/2/3 = 244/68/7/16); K=10 gates: Recall ≥ 0.75, geographic mismatch ≤ 5 %.
| Scope | Recall@10 | Geo mismatch@10 | Gate |
|---|---:|---:|---|
| English | 1.0000 | 9/240 (3.75 %) | pass |
| Hebrew | 0.9167 | 31/240 (12.92 %) | **fail** |
| Russian | 0.9583 | 13/240 (5.42 %) | **fail** |
| Overall | 0.9583 | **53/720 (7.36 %)** | **FAIL** |
Overall K=10: Precision 0.1354, MRR 0.8219, nDCG 0.8526, complete support 47/48. Hebrew nDCG@10 0.647, MRR 0.5385. Cost of the embedding requests in that evaluation: 53 requests, 179,993 tokens, USD 0.0036.
**(b) Stage 6.6E R2 comparison (LLM query interpretation; AI-assisted review of 36 trials, 9 development questions)** — `STAGE_6_6_FINAL_RAG_CLOSEOUT_REPORT.md`: fully correct plans R1 control 1/9, A 2/9, B 5/9, **C (gpt-5.4, low) 6/9** vs required 8/9 → **gate failed, RAG frozen**; known cost USD 0.0405; 15,572 input tokens. The only demonstrated live grounded answer in Phase A was a single smoke ("Romans built the Roman Baths", local citation).
**(c) Stage 6.23C offline retrieval evaluation (frozen protocol, paired bootstrap) — `STAGE_6_23C_FINAL_REPORT.md`.** 60 base intents × (en, he, ru) = 180 cases; 38 positive intents scored; 1,485 pooled (intent, passage) pairs judged **by one AI reviewer who also built the system** (blinded to strategy/rank; no human, no inter-annotator agreement); 3,961 returned passages checked for scope.
| English (38 intents) | Hit@5 | Hit@10 | Recall@10 | MRR@10 | nDCG@10 |
|---|---:|---:|---:|---:|---:|
| Lexical | 0.842 | 0.921 | 0.478 | 0.740 | 0.463 |
| **Dense** | 0.974 | **1.000** | **0.628** | 0.886 | **0.726** |
| Hybrid (RRF) | 1.000 | 1.000 | 0.612 | 0.886 | 0.638 |
Hebrew (raw query): lexical Hit@10 0.053 (index is English-only), dense 0.632, hybrid 0.658; Russian: lexical 0.026, dense 0.921, hybrid 0.921. Hybrid − dense nDCG@10 = −0.088 [−0.14, −0.04] (significant); hybrid ≈ dense on Hit/MRR/Recall. **Conclusion supported by the data: dense retrieval worked best; lexical was clearly worst; hybrid showed no fusion gain** (hypothesis for the loss: OR-of-terms lexical noise under RRF — untested). Hybrid retains value only as a no-vector degradation path.
Safety on all 3,961 returned passages: 0 outside scope, 0 wrong-country, 0 accommodation, 0 attribution gaps. Same-name traps (Louvre in Paris, Texas etc.): 0 passages mislabeled, but also 0 relevant — scope resolved to the same-name city and returned unrelated passages. **Missed targets:** Recall@10 0.612 < 0.70; no-evidence behaviour 1/6 (< 5/6): retrieval always returns candidates; warm lexical p95 1.553 s > 1.5 s (hybrid warm p95 1.453 s met ≤ 2.0 s). Freshness flag recall 113/115 = 0.983 (met). Cost: 1 embedding request, 4,248 tokens, USD 0.0000850.
**(d) Live pilot (6.23E Batch 1 + 6.23F), 11 turns, ≈ USD 0.08 total** (`STAGE_6_23_RAG_CLOSEOUT_REPORT.md` §1–3): grounded passages in 7/8 retrieval attempts (the miss was a cold-start timeout, fixed by background warm-up); 11/11 answers in the question language (he 6, ru 4, en 1); 0 wrong-destination sources, 0 fabricated citations, 0 raw `[P…]` ids after R1; claim support checked by analyst comparison on 3 answers only. Cold-start retrieval step ≈ 11.5 s of a 20 s limit. Verdict: **PARTIAL PASS** (both live batches).

### 9.5 What failed and what was learned
* Geographic entity association: article-level location ≠ passage/listing location; Hebrew transliteration of foreign names; country fallback too broad (country scope: 21/60 wrong-geography slots in 6.6B). Stage 6.6C.4C introduced a typed geographic context and explicit scope policies; Stage 6.23 enforces the **trip destination as the only scope** and detects entity mentions.
* LLM interpretation as a gatekeeper was too brittle (misclassified entities in 5 bound plans, rejected 10/36); the later design replaced it with a simple English reformulation, deterministic scope and server-side citation validation.
* Evidence handling: numbered `[n]` citations validated server-side, signed sealed `metadata.knowledge`, withdrawn with a localized fallback when ungrounded; freshness: "current information" questions never answered from the archived snapshot.
* Remaining gaps: no independent human holdout; Hebrew weakest (Hit@10 0.658); small live n; legal review of Wikivoyage licence; machine-dependent cold start.

### 9.6 Status table
| Aspect | Status |
|---|---|
| Implemented | yes (`backend/knowledge/`, tool `get_trip_knowledge`) |
| Offline verified | yes (retrieval eval, unit/integration tests; 6.23F-R1 card persistence tests) |
| Live evaluated | pilot only (11 turns) — PARTIAL PASS ×2 |
| Enabled in final DEMO | opt-in; the demo launcher enables dense RAG when run live with artifacts at `C:\TravelMindBuilds` (preflight: "rag_strategy dense", `-NoRag` to disable); needs a paid embedding per question, so effectively off in `-NoLive` mode |
| Not verified | production, other destinations beyond Paris/Rome in live, statistical significance of generation quality |
Metrics **not measured**: groundedness rate as a proportion over a large set, answer-correctness rate, citation-quality rate, end-to-end RAG latency distribution beyond the cold-start/warm figures above.

---

## 10. Live attraction discovery and visitor information

### 10.1 Pipeline (`backend/attraction_intelligence*.py`, `attraction_sources.py`, `discovery*.py`)
Identity: Wikidata (free) → official website (P856) → deterministic discovery of ≤ 2 same-site visitor links → deterministic/structured extraction (JSON-LD, patterns) → **one** semantic extraction call for still-missing fields → paid web search only if hours/price remain missing (field-aware, tourism-authority restricted search for blocked operators). **Every claim must carry a quote that the deterministic verifier finds on the fetched page**; ambiguous or conditional values (group-only booking, category-less price) are rejected; unknown stays unknown. Fetching: HTTPS only, public DNS only, pinned IP, no redirects/proxy, size/time caps, no bypass of blocks or CAPTCHAs. Freshness: hours/prices 3 days, booking/restrictions 7, accessibility 30, official site 60. Caching in the SQLite overlay with source URL, quote, retrieval time; failure cooldowns; persistent per-day/month USD ledger; page loads never start a paid refresh (buttons only). Live discovery (separate, bounded web-grounded call) accepts a place only with a Wikidata-verified identity.

### 10.2 Measured results

| Campaign | Attractions | Paid requests / est. cost | Result | Source |
|---|---|---|---|---|
| 6.13 live (4 Responses requests) | Bangkok, Paris | 4 | Discovery accepted **0** candidates (Wikidata identity could not be verified in the runtime); offline replay of captured Bangkok pages after an extractor fix verified hours, admission and website **without** another paid call; Paris operator pages returned HTTP 403 | `STAGE_6_13_CONSOLIDATED_FINAL_REPORT.md` |
| 6.18 offline benchmark (scripted model) | 13 cases | 0 | 34/36 expected fields correct vs 10/36 for the previous extractor; 0 unsupported values in both (**S**, not live coverage) | `STAGE_6_18_FINAL_REPORT.md` §1 |
| 6.18 live validation, 20 Dec 2026 | 8 | 9 requests, ≈ USD 0.092 | 5/8 with ≥ 1 verified field, 3/8 blocked by operator (Eiffel 403, Prado 403, Colosseum connection error); verified fields: hours 4/8, price 4/8, accessibility 1/8, booking 2/8 (both later judged unsound → defect fixed), restrictions 2/8; repeat refresh 0 paid requests | `STAGE_6_18_FINAL_REPORT.md` §13, `evaluation/stage_6_18/live/live_results-20261220T091256Z.json` |
| **6.18-R1 live validation** (profile Demo) | 6 (Museo Capitolino, Colosseum, Louvre, Eiffel, Rijksmuseum, Alhambra) | 13 requests (7 extraction, 6 search), ≈ USD 0.1487 | core fields verified **9 of 24**: hours **1/6**, price 4/6, accessibility 1/6, booking 3/6; Rijksmuseum 4/4; Colosseum and Eiffel blocked/timeouts; repeat refresh 0 paid; 13 ledger rows = 13 requests | `STAGE_6_18_R1_FINAL_REPORT.md` §13, `evaluation/stage_6_18/live/live_results-20261220T113057Z.json` |
| Owner manual (6.26) | Sainte-Chapelle | not recorded | hours 09:00–17:00, accessibility, booking recommendation, official website, restrictions, source links and retrieval dates shown; conflicting admission data reported as conflicting | `STAGE_6_26_FINAL_REPORT.md` §4 (**M**) |

Before/after (indicative, runs differ in size and policy): Rijksmuseum hours+price (6.18) → hours, price, accessibility, booking (R1); Museo Capitolino nothing → 8 verified tariffs. Cost per refresh ≈ USD 0.025; ≈ 0.011 per request.
**Why incompleteness remains:** operators block automated access (the system reports `source_blocked`, never bypasses); many attractions have no Wikidata link so no official domain can be verified (e.g. La Galerie Vivienne; 6.26 root cause); hours are published as images or dynamic widgets; the catalog's own hours are mostly empty (Wikivoyage hours 25 %). The honest result is "unknown", surfaced as a short unavailable state with the catalog-listed website (labelled not verified).
Not claimed: that all attractions or fields are verified; measured comparison against live official pages was by owner/quote check, not a systematic audit.

---

## 11. Weather and contextual adaptation
* Provider Open-Meteo (no key), 7-day daily forecast (precipitation probability/sum, WMO code, wind, temperatures). Dates beyond the horizon are labelled unavailable (conditional advice only).
* Fixed-threshold `adverse_for_outdoor`: precipitation probability ≥ 60 %, precipitation ≥ 2 mm, WMO code ≥ 51, wind ≥ 50 km/h, max ≥ 35 °C or min ≤ −5 °C (`backend/agents/setting.py`).
* Indoor/outdoor is a **name/category inference** (hand-labelled sample of 80 places: 69 % classified, 87 % of those correct, no indoor↔outdoor swap; `AGENT_ARCHITECTURE.md` §7, `evaluation/stage_6_22/measure_output.txt`); only confident outdoor, non-mandatory visits are replacement candidates. Replanning is never automatic: advice is text; a change goes through `preview_trip_changes` → proposal → explicit approval.
* Evidence: 6.7D/E D tests + one real Open-Meteo GET (7 Paris dates parsed); 6.22 live (adverse day identified, Tuileries as outdoor, Louvre/Orsay indoor, Arc de Triomphe kept as unknown; swap refused when visits mandatory); 6.26 trip-wide advice + deterministic fallback tested offline (`weather_advice.py`, he/en/ru) and observed by the owner (**M**).
* **Implemented ≠ validated improvement of travel experience:** no study of whether weather advice improves trips exists.

---

## 12. End-to-end engineering validation

Test environment for all rows: Windows 11, Python 3.11 `.venv`, local Supabase (Docker), Node (Vite), Edge for Playwright. Counts are **per stage, not additive**.

| Suite | Stage / commit | Date | Passed | Failed | Skipped | Status of the number |
|---|---|---|---:|---:|---:|---|
| Python full | 6.23C closeout (`c72d6ec`) | 2026-12-21 | 1,630 | 7 | 33 | historical |
| Python full | 6.25 (`a3042a6`) | 2026-12-22 | 1,944 | 8 (7 documented + 1 wall-clock flaky) | 36 | historical |
| **Python full (last complete run)** | **6.26 (`caf1e1c`)** | 2026-12-22 | **1,999** | **7 documented pre-existing** | **39** | **last full run; not re-run in 6.27** (backend unchanged in 6.27) |
| Vitest | 6.25 → 6.26 → **6.27** | 12-22 | 139 → 153 → **169** | 0 | 0 | 169 = final, 3 consecutive green runs at 6.26, one run at 6.27 |
| Mocked Playwright | 6.25/6.26/6.27 | 12-22 | 6 | 4 documented | 0 | unchanged baseline; 6.27 desktop sign-in spec now passes its reload step and fails at the same old line |
| tsc / ESLint / build | 6.27 | 12-22 | clean | — | — | final |
| Local-Supabase integration | 6.25 | 12-22 | 4 | 2 (`test_graduation_trip_chat_journey` 7 vs 8 tools; `test_real_local_rating_lifecycle` IndexError) | — | historical; **not rerun** after 6.25 |
| Real-stack auth check | 6.27 | 12-22 | refresh-restore ×2, sign-out, reload verified by hand with an isolated account | — | — | manual, not a test suite |
Known failing tests (documented since Stage 6.21/6.22): `test_agent_r1_revalidation::test_frozen_cohorts_and_distinct_marker`, `test_b4_evaluation[100]`/`[8192]`, `test_b4_input_count_diagnostic::…wire_shape…`, `test_recommendation_benchmark::test_real_benchmark_pool_equivalence…`, `test_trips::test_auth_me_reads_only_verified_users_profile`, `test_wikivoyage_blind_readiness::test_preflight_counts_and_historical_ledger`; flaky: `test_stage_618_r1_policy` budget test (wall clock), `test_wikivoyage_corpus_full::test_interrupted_resume…` (Windows PermissionError). **Not "all tests pass".**
Coverage by topic (existing test files): authentication/ownership/RLS (`test_trips.py`, local-Supabase specs), user isolation (6.7A-R1 live fixture; Stage 6.8 PASS), itinerary creation/approval/idempotency/versioning (`test_replan_approval.py`, `test_local_supabase_replan_approval.py`), recommendation/feedback (6.3x, 6.8), agent/tool integration (6.7F/6.9 end-to-end PASS with intercepted provider), RAG (6.23D/E-R1/F tests), planner (`test_planning_*`).
Performance (conditions in brackets): Stage 6.10B real-local backend, median of 3 after warm-up on a loopback client: identity 457 ms, trips 480 ms, Paris 4-result ranking 590 ms, first login 919 ms (AI disabled, Windows); catalog candidate retrieval+ranking 137–247 ms (4 Paris runs); planner timings §8.2; RAG warm hybrid p95 1.453 s, cold ≈ 11.5 s (§9.4); assistant: local trace median 10.1 s / p90 25.6 s per turn (30 mixed turns); first ordinary approval write 12,238 ms in one Stage 6.11E sample (`STAGE_6_11E_PERFORMANCE_REPORT.md`; single sample). API cost: §7 and §10 (all USD figures are estimates from reported tokens, not invoices; the input-token-count endpoint cost was never established).

---

## 13. Consolidated evidence matrix

| Subsystem | Objective | Method / baseline | Scale | Metrics & results | Strengths | Limits | Source | Status |
|---|---|---|---|---|---|---|---|---|
| Recommendation | rank places by interest | 4 pipelines on judged pools; baseline = distance | 18 scenarios, 322 pairs | interest-aware P@5 0.72 vs 0.154; NDCG@10 0.785 vs 0.208 | large measured gain over distance | AI-assisted labels, 5 destinations, no real users | `MILESTONE_6_3C…`, `quality.json` | PARTIALLY VERIFIED |
| Personalized memory | adapt to ratings | before/after ranks, controls | 2 comparisons + 1 manual | Amorino 28 → 1; food 0/10 → 10/10 | reversible, deterministic | scripted ratings; no satisfaction data | `agent_stage68/ranking-comparison.json` | VERIFIED (behaviour) / NOT EVALUATED (satisfaction) |
| Route optimisation | valid, good plans | Greedy vs CP-SAT vs hybrid | 7 cases + 25 synthetic | see §8.2 | hybrid ≥ both, always valid | single runs; estimated travel; no user study | `hybrid_6_5c.json`, 6.5B report | VERIFIED |
| Assistant | correct tools, safe | live rubric | 15→21 cases; 6; 6 | 9/15 → 21/21; 6/6; PARTIAL | safety held; failures diagnosed | dev set; no final benchmark | §7 | PARTIALLY VERIFIED / MANUAL ACCEPTANCE |
| RAG retrieval | find destination passages | lexical/dense/hybrid | 180 cases, 1,485 judged | dense nDCG@10 0.726; hybrid 0.638 | no wrong-scope passages in 3,961 | single AI reviewer; Hebrew 0.658 Hit@10 | `STAGE_6_23C_FINAL_REPORT.md` | PARTIALLY VERIFIED |
| Phase-A RAG (6.6B-R3) | blind geographic retrieval | frozen gates | 720 slots | mismatch 7.36 % (> 5 %) | honest failure preserved | AI-only labels | `…R3_BLIND_FINAL…` | HISTORICAL RESULT (FAIL) |
| RAG grounded generation | cited answers | live pilot | 11 turns | 7/8 retrievals; 0 wrong-destination/fabricated citations | safe refusals | tiny n; analyst check on 3 answers | `STAGE_6_23_RAG_CLOSEOUT…` | PARTIALLY VERIFIED |
| Live discovery | add attractions | Wikidata-gated | 4 requests (6.13) | 0 accepted | safe | not effective live | `STAGE_6_13_…` | HISTORICAL RESULT |
| Visitor information | verified hours/prices | quote-verified extraction | 6–8 attractions per run | hours 1/6, price 4/6 (R1); 4/8, 4/8 (6.18) | no unsupported values shown | blocked sites; coverage low for hours | §10 | PARTIALLY VERIFIED / MANUAL ACCEPTANCE (Sainte-Chapelle) |
| Weather-aware planning | advise rain swaps | thresholds + inference | 6.22 live + tests | adverse day and outdoor visit correctly identified | no auto-change | indoor/outdoor inferred 69 % coverage | §11 | PARTIALLY VERIFIED / MANUAL ACCEPTANCE |
| End-to-end | whole app works | automated suites | §12 | 1,999 P / 169 V / 6 PW | broad | 7 known failures, 4 Playwright, no full re-run in 6.27 | §12 | VERIFIED (counts) with documented failures |
| Original Foursquare research | — | — | — | — | — | not in repo | — | NOT EVALUATED here |

---

## 14. Conclusions

* **Problem solved.** Turning scattered open data and an LLM into a trip planner whose proposals are valid, explainable, approvable and personalised, in three languages.
* **Implemented.** Everything in §2–§12 is in code; RAG and live data are opt-in and budgeted.
* **Why this architecture.** Failures that were measured: the LLM alone guessed arithmetic and invented proposals (6.19, 6.22), the first RAG design failed geographic gates, CP-SAT alone failed at scale. Each fix moved a decision from the model to a deterministic, verifiable component.
* **What worked best.** Hybrid Greedy→hinted CP-SAT→validator; dense retrieval over scoped Wikivoyage chunks; interest-aware candidate retrieval; the shrinkage memory estimator; server-side honesty checks (language, proposal claims, citations, quotes for visitor facts).
* **What failed or was insufficient.** LLM-gated RAG interpretation; lexical retrieval; standalone CP-SAT at scale; hours coverage; blocked operator sites; strict gating by Wikidata for live discovery.
* **Lessons.** Optimisation: always have a validated fallback; hints matter. RAG: geography, not semantic similarity, was the hardest part; evaluate with frozen protocols and keep failures. Live data: "unknown" is a valid answer; verifying quotes costs coverage but prevents fabricated facts.
* **Supported by quantitative evidence:** planner behaviour; recommendation gain over distance (on judged pools); memory-driven rank change; RAG strategy comparison; costs per turn.
* **Needs further validation:** real-user satisfaction, long-term personalization, assistant accuracy on a final benchmark, RAG groundedness at scale, visitor-info coverage, scalability.
* **Novelty claim.** None of the algorithms is new (Greedy insertion, CP-SAT circuit model, RRF, shrinkage estimator, quote-verified extraction). The contribution is the engineering integration and the evidence-driven design decisions.

## 15. Limitations and future work (prioritised)

| # | Limitation | Evidence | Realistic next step |
|---|---|---|---|
| 1 | Evaluations mostly AI-assisted/single-reviewer; no real-user study | §5.3, §9.4 | small user study (10–20 users) with held-out ratings |
| 2 | Visitor-info coverage (hours 1/6) and operator blocking | §10 | licensed/partner data or user-contributed corrections; structured data (JSON-LD) first |
| 3 | No comprehensive final assistant benchmark; model behaviour varies | §7.4 | the proposed rubric with paid authorization |
| 4 | RAG pilot small; Hebrew weakest; archived Wikivoyage snapshot, licence review pending | §9 | independent human holdout, Hebrew query translation tests, attribution review |
| 5 | Catalog records ≠ unique attractions; geographic coverage skewed (IT/ES/TH OSM) | §4.4 | broader OSM extracts, stronger entity resolution |
| 6 | Travel times are estimates (Haversine×1.25) | §8 | routing engine (OSRM/Valhalla) |
| 7 | CP-SAT scalability beyond ~12 candidates/day | §8.2 | decomposition per day, time-limit tuning, larger machines |
| 8 | Latency (median 10 s per assistant turn) and API cost | §7.2 | caching, smaller prompts, streaming |
| 9 | Not production-ready: local Supabase only, no deployment, load or security audit; refresh token in `sessionStorage` (XSS trade-off) | `STAGE_6_27_FINAL_REPORT.md` | managed deployment, HttpOnly-cookie sessions, pen-test |
| 10 | Failing legacy tests | §12 | triage 7 documented failures |

## 16. Evidence discrepancies and unresolved items
1. **Foursquare/neural research** — referenced by the brief, absent from the repo (see §5.2).
2. **Tool and agent counts** — older reports state five/seven/eight tools and "agents"; code: 9 registered, 8 visible, one LLM agent loop.
3. **Stage 6.8 memory report vs later** — the 6.8 report said "five tools"; later stages added tools; learning equations unchanged.
4. **Wikivoyage section counts** — 561,866 section records (Parquet) vs 527,045 headings (EDA) vs 274,469 `rag_eligible` vs 1,106,046 occurrences (pinned corpus, which includes listings) — different units, not conflicts.
5. **3×36 planning case** — 6.5B reports standalone CP-SAT 3,150 / Greedy 7,680; 6.5C reports hybrid "CP-SAT feasible 7,680" (hinted). Consistent: different configurations (unhinted vs hinted).
6. **Cost figures** — all are estimates; input-token-count requests are unpriced in several reports ("total billing unknown").
7. **Quality-benchmark agreement statistics (κ 0.817)** — owner-reported; original review records not in the repo.
8. **Local trace file** includes demonstration and QA turns (30) and is not a benchmark.
9. **Stage 6.23F-R1 (card persistence) and 6.26/6.27 changes** — verified offline and by owner observation; no new live RAG batch after R1.

## 17. Related work (not externally verified — verify before citing)
Established methods the design is built on; **I did not retrieve or read these sources in this task**; reference details must be checked: Orienteering/Tourist Trip Design Problem (Vansteenwegen & Gunawan; Gavalas et al. surveys); constraint programming and CP-SAT (Google OR-Tools documentation); insertion heuristics for time-window routing (Solomon); content-based/cosine recommendation; Bayesian shrinkage/empirical-Bayes estimators; Reciprocal Rank Fusion (Cormack, Clarke, Büttcher 2009); Retrieval-Augmented Generation (Lewis et al. 2020); dense retrieval and embeddings (OpenAI text-embedding-3 documentation); LangGraph agent orchestration documentation; ranking metrics (P@K, Recall@K, MRR, nDCG: standard IR texts); Wikivoyage/OSM/GeoNames/Wikidata as open data sources. Flag: **"Foursquare/neural recommenders" literature requires the owner's own bibliography.**

## 18. Verification of this report
Both reports were cross-checked for identical numbers (catalog 1,320,273; OSM 878,508; chunks 664,983; vectors 661,712; Paris 3,532 vs 3,492; Amorino 28→1; 53/720). No application file was modified: `git status` before and after shows only the two new Markdown files. No network access, no paid call, no commit/push.
