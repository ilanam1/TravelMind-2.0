# TravelMind 2.0 — AI architecture (as of Stage 6.26)

> **Note for portfolio readers.** Internal development document kept as written. References to `STAGE_*` report files, the "owner", and `C:\TravelMindBuilds` refer to the author's original working tree; those reports are not included here (the sanitized final reports are under [reports/](reports/)).

Technical reference for the assistant, its tools, the deterministic services behind it, and what is and is not active.
Source of truth is the code; every statement below names the module that implements it. Test counts are in the Stage 6.22
final report and are not repeated here.

## 1. What is an LLM, what is deterministic

| Kind | Component | Where | Notes |
|---|---|---|---|
| **LLM agent loop** | Trip assistant (`Orchestrator`, LangGraph `model` + `tools` nodes) | `backend/agents/orchestrator.py` | The only agent loop. OpenAI Responses API over HTTPX (`provider.py`), default `gpt-5.4-mini-2026-03-17`, reasoning `low`, structured final answer, limits 5 model calls / 8 tool calls / 75 s per turn. |
| LLM call (not an agent) | Attraction Intelligence (visitor info extraction) | `backend/attraction_intelligence*.py` | Single bounded extraction call per attraction, own budget/profile (`TRAVELMIND_INTELLIGENCE_PROFILE`). Live only with `-LiveAttractions`. |
| LLM call (not an agent) | Live discovery | `backend/discovery*.py` | Bounded web-grounded POI discovery. Live only with `-LiveAttractions`. |
| Deterministic service | Planner: Greedy + OR-Tools CP-SAT hybrid, independent validator, proposals | `backend/planning/` | The LLM never plans. Provisional planning for unknown hours, input digests, approval receipts, idempotency, immutable versions. |
| Deterministic service | Recommender, preferences, learned memory | `backend/recommendations/`, `backend/personalized_memory.py` | Precedence trip > global > learned; explicit zero ≠ unspecified. |
| Deterministic service | `*Agent` classes (`planning_agent`, `preferences_agent`, `recommendation_agent`, …) | `backend/agents/` | Despite the name these are plain services wrapped as tools, not LLM agents. |
| Deterministic helper | Indoor/outdoor classifier | `backend/attraction_setting.py`, `backend/agents/setting.py` | Stage 6.22 (C3). |
| Deterministic helper | Weather assessment (fixed thresholds) | `backend/agents/setting.py::weather_assessment` | Forecast from Open-Meteo (free, no key). |
| Deterministic helper | Itinerary overview (workload, travel, free time, density) | `backend/agents/itinerary_overview.py` | Stage 6.22 (B1). |
| Deterministic helper | Accommodation filter | `backend/accommodation.py` | Stage 6.20. SQL + Python share one rule. |
| External API | OpenAI Responses (assistant, intelligence, discovery), Open-Meteo, Wikimedia/Wikidata/Wikipedia (free GETs), local Supabase | | OpenAI is the only paid one. |
| Inactive / legacy | Wikivoyage RAG research (frozen, failed gates), Foursquare neural recommender (not a requirement), `evaluation/agent_stage67b4/*` frozen harnesses | | Do not reactivate, delete or edit evidence. |

Stage 6.23D adds an **opt-in** destination-knowledge retrieval path (archived Wikivoyage) behind `get_trip_knowledge`; it is
disabled by default (`TRAVELMIND_KNOWLEDGE_ENABLED` unset) and is integrated and mock-verified only. Its live behaviour
(reformulation quality, faithfulness, multilingual answers) is NOT validated until Stage 6.23E. With the flag off the product has
no RAG and the tool is exactly the metadata-only tool of Stage 6.17. There is no neural recommender.

## 2. Assistant graph and tools

`StateGraph(State, context_schema=Execution)` with nodes `model` and `tools`. After the model node the answer is checked
(`_checked`): language, proposal-claim honesty, unsupported factual claims; one tool-free repair pass is allowed.

`TripTools.registry` (`backend/agents/tools.py`) registers **9 tools**; **8 are model-visible** (`definitions()` hides the
internal `preview_trip_replan`):

1. `get_current_itinerary` — saved itinerary + per-day overview (B1)
2. `search_trip_pois` — catalog search near the trip destination (accommodation excluded)
3. `recommend_trip_pois` — existing recommender, with setting hints
4. `preview_trip_changes` — asks the planner for a proposal (never saves)
5. `propose_preference_changes` — preference proposal (user confirms)
6. `get_trip_weather` — forecast + deterministic assessment
7. `get_trip_knowledge` — destination knowledge with evidence basis
8. `get_attraction_details` — visitor info (registered and active; earlier docs called it deferred)
9. `preview_trip_replan` — internal planner entry (not model-visible)

The model has no write tool. A change exists only as a planner proposal that the user approves in the UI (approval receipt,
digest, idempotency, immutable version).

Supported reply languages: Hebrew, English, Russian. The server decides the reply language
(`backend/agents/language.py`); a wrong-language draft triggers the repair pass.

## 3. Usage profiles and spend limits

* Assistant live use is off unless the backend is started with `-LiveDemo` (explicit phrase + masked key prompt).
  Default allowance 7 turns per trip/process (`TRAVELMIND_AGENT_DEMO_TURNS`, ceiling 40); default spend cap USD 0.05 per
  turn allowed (`TRAVELMIND_AGENT_MAX_USD`, 0 < x ≤ 5). `LiveBudget` reserves worst-case cost before each request and
  counts every request (10 provider requests per turn including token counts).
* Attraction intelligence/discovery have independent profiles (`-LiveAttractions`, `-IntelligenceProfile Demo` ≈ 30 requests
  / USD 1.00 per UTC day). Their budgets are not changed by Stage 6.22.

## 4. Controlled retry (Stage 6.22, B3) — `backend/agents/provider.py`

Conversational providers only (`OpenAIProvider(conversational=True)`); frozen evaluation harnesses keep exact
single-attempt behaviour. At most **one** retry per provider request, and only when the failure is provably safe:

| Failure | Retried? | Reservation |
|---|---|---|
| 429, connect error, connect timeout, pool timeout (request never processed) | yes | released, then re-reserved |
| 500/502/503/504 | yes | first stays held; retry reserves its own |
| Timeout while the model generates | **no** (ambiguous: may be running and billed) | stays held |
| Timeout on the free token-count endpoint | yes | — |
| 400/401/403/404/422, malformed output | no | — |

Also no retry when: the per-turn request allowance or the USD cap cannot hold another request; `Retry-After` > 8 s; less than
10 s of the turn deadline would remain after the wait. Delay = 0.5 s + up to 0.25 s jitter, or `Retry-After` if larger. Every
failed attempt is appended to `provider.retry_log` and shows up in the trace. Only HTTP calls are retried: tools run after
the model returns, so no side effect can repeat. On final failure the user gets the localized `provider_unavailable` /
`provider_timeout` message; nothing is silently swallowed.

## 5. Tracing (Stage 6.22, B2) — `backend/agents/tracing.py`

One JSON line per assistant turn in `<TRAVELMIND_TRACE_DIR>/agent_traces.jsonl` (2 MB rotation to `.1`). Active only when
`TRAVELMIND_TRACE_DIR` is set; `scripts/start-local.ps1 -Component Backend` sets it (process-only) to `data\diagnostics`
(git-ignored). Fields: trace id (= `request_id`), trip/thread ids, pseudonymous `user_ref` (hash, not the account id), model,
reasoning, timestamps, duration, model/tool call counts, per-tool name/status/duration/failure code, provider request count,
reported input/cached/output tokens, **estimated** USD (computed from reported usage and the price table; not an invoice),
retry log, outcome/code, action state, `proposal_created`, `blocked_by_limit`.

Never stored: message or answer text, prompts, reasoning, tool payloads, tokens, keys, raw user id. Writing is best effort
and cannot fail a turn. The conversation row additionally stores compact `model_calls`, `tool_calls`, `tools`
(`name:status:ms`) through the existing server-side metadata allow-list (no migration).

Read-only diagnostic (no network):

```powershell
.\.venv\Scripts\python.exe -m backend.agents.tracing --limit 20
.\.venv\Scripts\python.exe -m backend.agents.tracing --failed
.\.venv\Scripts\python.exe -m backend.agents.tracing --trace <id-prefix>
```

LangSmith assessment (not installed): it would give hosted trace UI and evals, but it sends prompts, tool inputs and outputs
(including trip and preference data) to a third-party service by default, adds a dependency and an account, and the local
need (counts, latency, retries, cost estimate, privacy-safe) is covered by the JSONL sink. Revisit only if the owner wants
hosted evaluation and accepts redaction work; OpenTelemetry export of the same record is the lower-risk alternative.

## 6. Itinerary understanding (B1) — `itinerary_overview.py`, `itinerary_contracts.py`

`get_current_itinerary` (conversational mode) reads up to 100 saved rows (30 are returned as `items` for the UI, unchanged)
plus the approved version's `plan_snapshot` (no second planner run) and returns `days`, `summary`, `basis`,
`overview_complete`. Provenance is explicit:

* **saved facts**: dates, order, planned start/end, saved durations;
* **planner snapshot** (approved schedule): window, legs, waiting, per-visit `opening_status` (verified / source_reported /
  unknown / stale / conflicting), planner checks and warnings;
* **estimates**: travel minutes are straight-line × 1.25 detour at walking/driving speed, never live routing or traffic;
* **unknown**: null values; a day whose schedule cannot be matched to saved rows gets `planner_schedule_not_matched`.

Density rule `deterministic_rule_v1`: `load = (visit + estimated travel + waiting) / day window`; light ≤ 45 %,
balanced ≤ 70 %, busy ≤ 85 %, overloaded > 85 %, or any overlap, or more visits than the day maximum. Without a time window
only the visit count is used (`density_basis: visit_count`). Empty days are listed. If the read was truncated the overview says
so (`overview_complete: false`) and the model is told to say the overview is partial.

## 7. Indoor / outdoor classification (C3) — `attraction_setting.py`

The catalog has no OSM tags, Wikidata classes or sub-category. The classifier therefore uses only: place names (multilingual
term tables incl. Czech, German, French, Italian, Spanish, Dutch, Hebrew, Russian, Thai, Japanese; accent-folded; compound
head-noun rule so `Museumplein` is a square, not a museum) and `travel_category` (`nature` ⇒ outdoor, moderate). Output:
`setting` (indoor/outdoor/mixed/unknown), `strength` (strong/moderate/weak/none), `basis` (name/category/name+category/none),
`inferred` (always true when known), `conflict` (opposing evidence lowers strength one level). It is **never verified fact**.
No LLM, no per-record paid call, no catalog rewrite. Measured coverage and accuracy: `evaluation/stage_6_22/measure_output.txt`.

Weather-aware replanning flow (assistant instructions in `provider.py`, enforced by existing guards): read itinerary and
forecast → only visits that are **outdoor with strong/moderate strength** on an adverse day are replacement candidates;
indoor, mixed and unknown visits are kept (and reported as kept) → alternatives come from existing search/recommend tools
(indoor, accommodation excluded) → `preview_trip_changes` asks the planner for a real proposal → user approves. If the planner
produces nothing, the assistant must say no proposal exists (claim check). Weather unavailable ⇒ no change.

## 8. Accommodation filtering (Stage 6.20)

`backend/accommodation.py` is one rule used in SQL and Python: catalog queries (`pois.nearby_query`), recommendations,
planning candidates, discovery, and `itinerary.prepare_selection` (refuses `accommodation_not_selectable`).

## 8b. Destination knowledge retrieval (Stage 6.23D, opt-in) — `knowledge_rag.py`, `embedding.py`, `knowledge_evidence.py`

* **Flow** (no new agent, no new graph node): the existing model decides to call `get_trip_knowledge(topic history|other,
  query_en)` → `KnowledgeAgent` resolves the verified trip destination (the ONLY geographic scope; the model cannot pass a scope) →
  `KnowledgeRag.search` → one budget-accounted query embedding (`QueryEmbedder`, `text-embedding-3-small`, 1536 dims, **no
  retry**, one logical request per distinct query, small LRU cache) → `KnowledgeRetriever.retrieve(strategy=dense|hybrid|lexical)`
  (Stage 6.23B/C scope and eligibility rules unchanged) → bounded untrusted passages (`P`+10 hex refs) are given to the same model
  call chain; the final structured answer adds `evidence_status` (supported/partial/insufficient) and `citations`.
* **Default strategy: dense** (6.23C: English Hit@10 1.000, nDCG@10 0.726 vs hybrid 0.638). `hybrid` and `lexical` are selected
  with `TRAVELMIND_KNOWLEDGE_STRATEGY`. Dense/hybrid without a usable vector degrade to a **labelled** lexical result
  (`mode=lexical_only`, `degraded=true`, reason recorded) and are never presented as semantic.
* **Server assessment** (`knowledge_evidence.py`): citations must be refs of passages retrieved in this turn; sources (title,
  section, https Wikivoyage URL, revision, licence, attribution, snapshot flag) are resolved from those passages, never from model
  text; one bounded repair (the existing `_checked` call) for unknown/missing citations, then `unverified` status without sources.
  States: supported / partial / insufficient / unverified / scope_unresolved / unavailable. Identifier validation does not prove
  that a claim is faithful to its source.
* **Responsibility split**: RAG = destination background/history/culture/neighbourhoods; Attraction Intelligence = current
  hours/prices/accessibility/booking; Weather service = weather; recommendations = selection; planner = itineraries. Snapshot
  figures are never presented as current; retrieval is read-only and cannot trigger tools.
* **Accounting**: the embedding is a paid provider request: it reserves one slot and its worst-case cost in the request-scoped
  `LiveBudget` (and the demo aggregate), settles actual usage, keeps the reservation on uncertain outcomes, needs ≥3 free request
  slots (embedding + token count + generation) and ≥15 s of the turn deadline, and degrades to lexical otherwise. No limit was raised.
* **Persistence (Stage 6.23D-R1)**: the server-validated source list is stored with the assistant message as ONE small versioned
  object `metadata.knowledge` (`evidence_store.py`: status, mode, strategy, degraded, currency, ≤6 sources with refs, title, section,
  https Wikivoyage URL, revision, licence, attribution; never passage text, queries, reformulations or embeddings), sealed with an
  HMAC bound to (trip, thread, request) under a key derived from the server-side Supabase secret, because any authenticated caller can
  invoke the `chat_finish_turn` RPC. Reads (`ConversationStore.messages`, idempotent replay) re-verify signature, bounds and the URL
  and drop anything that fails: nothing is fabricated, legacy messages stay metadata-only, and no retrieval/embedding/LLM request
  happens on restore. No secret = nothing stored. Migration `20261221000000_travelmind_chat_evidence_metadata.sql` only extends the
  function's metadata allow-list (additive; rollback = re-create the 20261219 function body).
* **Freshness boundary (R1)**: `freshness.py` detects (en/he/ru, conservative phrase patterns) questions about current hours, prices,
  booking, accessibility or weather and computes `KnowledgeAnswer.currency` from typed tool results only: `verified_current_available`
  needs verified `get_attraction_details` facts (or a weather forecast) for EVERY requested kind, otherwise `snapshot_only`, which adds
  a localized server caveat and a UI note. The model is told to route such questions to the live tools. Historical numbers are never
  filtered. A grounding claim that cannot be validated after the bounded repair (unknown/missing citations, or "supported" with nothing
  retrieved) withdraws the whole draft and replaces it with a localized safe message (`unverified_fallback`), basis `none`, no sources.
* **Tracing**: `knowledge` block per turn (state, strategy, mode, degraded reason, embedding requests/tokens/USD/ms, scope/retrieval
  ms, passages returned, evidence status, sources count). Never queries, reformulations, passage text or identifiers.
* **Stage 6.23E-R1 hardening (after the live Batch 1, `STAGE_6_23E_BATCH1_REPORT.md`)**:
  * *Cold start*: the first retrieval of a process used to build the artifact check, scope, corpus and vector index inside the 20 s
    retrieval limit and timed out (Batch 1 Q1). `KnowledgeRag.from_env()` now runs the artifact check on a background thread at start-up,
    and every assistant turn starts a local-only, once-per-destination warm-up (`KnowledgeRag.prefetch` → `KnowledgeRetriever.warm`)
    that overlaps the model's first call. Nothing is sent to a provider; no timeout, request limit or budget was raised. A timeout of a
    still-cold destination is labelled `degraded_reason: cold_start`; the model is told to say the source was still loading.
  * *Per-turn embedding guard*: `LiveBudget.embedding_attempts` + `MAX_EMBEDDINGS_PER_TURN = 1`; a second distinct query in a turn is
    refused before anything is reserved (`turn_limit` → labelled lexical). Repeated identical queries remain free cache hits.
  * *Numbered citations*: the server replaces validated `[Pxxxxxxxxxx]` markers in the answer by `[n]` (position in the validated
    source list, `render_citations`), drops unvalidated or malformed ones, and stores the rendered text, so reload/replay show the same
    numbers. The Sources panel numbers its list identically and follows the reply language (he/en/ru).
  * *Presentation*: each passage carries a lexical `mentions_entity` flag (accent-folded, all name words must occur); a cited passage that
    does not mention the asked-about place is not displayed as support (none left → `unverified`); a `supported` claim from an answer
    the model itself marks `mixed`/`general` is shown as `partial`. These are identity checks, not entailment.

### 8c. Persistent read-only informational cards (Stage 6.23F-R1) — `evidence_store.py`, `conversations.py`

* Separate from the RAG source object. The `evidence` metadata key holds one signed envelope `{v:1, purpose:"cards", cards:[{tool,data}], sig}`:
  HMAC under its own derived key (`travelmind-cards-v1:` + server secret) over a body carrying `purpose:"cards"`, bound to (trip, thread,
  request); a card signature cannot validate as a knowledge-source signature or the reverse. Allow-list: `get_attraction_details` (status
  `ok`), `get_trip_weather` (forecast/partial), `get_current_itinerary` (`ok`, without model-only overview fields); ≤3 cards, ≤19 000 bytes,
  whole cards dropped, never truncated. Each card is validated with its Pydantic model on write and read; no signer means nothing is
  stored or restored. Search/recommendation cards (they carry actions), proposals, previews, receipts and retrieval results are never stored.
* The database function `chat_finish_turn` (migration `20261222000000`, local only) accepts `evidence` only as a v1 object ≤24 000 characters;
  everything else about it (SECURITY DEFINER, pinned search_path, `auth.uid()` checks, idempotency, grants) is unchanged.
* Restore: history API (`metadata.evidence`) and idempotent replay (`AgentResponse.evidence`) return verified cards only; no provider,
  retrieval, attraction or tool request. The UI renders them read-only as a labelled "saved copy" with the original retrieval time and a
  localized expired marker from the additive `AttractionFact.valid_until`; a restored fact is never shown as newly verified. Older messages
  stay without cards. Rollback needs both the database function revert and an application revert (see `STAGE_6_23F_R1_FINAL_REPORT.md` section 3).

## 8d. Final action state, proposal tracing and the downgrade guard (Stage 6.24)

Status: engineering complete, verified offline; live confirmation deferred (see `STAGE_6_24_MANUAL_ACCEPTANCE.md`).

* The outcome of a turn is its FINAL state (`conversational_outcome`): a valid, unexpired proposal wins over earlier recoverable
  failures; with no proposal the planner's last real result decides (clarification / unsupported / failed). A `preview_ready`
  result without a preview, or past its approval expiry, is a failure. `reconcile_evidence` always shows the valid proposal and
  drops planner failure cards that it superseded; every attempt stays in the trace.
* Trace: each proposal tool entry carries an enum-only `result` (`status` or `status/reason`); `proposal` summarises
  `attempted / failed / created / returned / approval ("pending"|"none") / applied (always false: only the user's explicit approval
  applies a plan)`; `proposal_created` is true only for a valid proposal. No message text, ids or prompts.
* Downgrade guard (`dialogue.request_kinds` / `downgraded`): after the first rejected planner attempt of a turn, a later call that drops
  a kind of change (a replacement retried as an addition only) is not sent to the planner; it returns
  `invalid_change/request_downgraded` and the answer explains. Corrected retries of the same request still run (one retry rule).
* Replay returns the stored `action_state`; presentation: `presentation.py` rewrites exact internal identifiers (never when
  diagnostics are requested) and the UI shows failed planner cards as plain sentences.

## 8e. Local full-application DEMO and budgets (Stage 6.25) — `demo_mode.py`, `runtime.LiveDemo.full`, `local_runtime.create_demo_app`

* `LiveDemo.trip_id=None` means "any trip the AUTHENTICATED caller owns": the router still performs `session.trip(trip_id)` (ownership/RLS) before availability or claim. The historical single-trip mode is unchanged. `availability` also reports an exhausted money budget (the USD limit binds before the turn allowance, default 60).
* Two independently bounded budgets, never shared and never double counted: (1) assistant generations + RAG query embeddings in one `LiveBudget` (aggregate of the per-turn budgets), mirrored after every turn into a counters-only local ledger so a restart on the same UTC day does not reset it (unreadable ledger = fail closed); (2) attraction discovery and visitor intelligence through the persistent atomic reservation ledger of the discovery overlay (`usage_ledger`, daily and monthly USD), configured by `TRAVELMIND_INTELLIGENCE_*`. Demo startup is refused if paid attraction features are on without explicit USD caps or with a policy larger than the demo caps.
* `TRAVELMIND_DEMO_MANUAL_REFRESH=1` (set by `create_demo_app`) makes `AttractionDetails.auto_refresh` and `DiscoveryStatus.auto_refresh` false; the frontend then never POSTs a paid refresh on page open.
* No migration, no new agent/tool, no change to the planner, RAG or provider retry.

## 8f. Stage 6.26 assistant corrections (offline-verified; live acceptance pending)

Root causes found in the owner's QA conversation (local DB, read-only) and in the traces, and what changed:

* **Named place resolution** — `entity_resolution.Place.key` ranked "is in the itinerary" ABOVE how well the name matched, so with *Le Carrousel
  du Louvre* in the trip even "Musée du Louvre" resolved to the shopping centre. The order is now: name tier, then "visitable attraction"
  category, then itinerary context (tie-break only). One resolver serves attraction details, knowledge and replan lookups. The prompt also
  says to pass the place the user NAMED and that a later correction replaces an earlier choice.
* **Category replacements** — `replace_poi` with `replacement_kind: "category"` used to be refused (`name_replacement`). Now
  `replan_categories.py` (generic en/he/ru category vocabulary: museum, shopping, park, food — no place names) lets the server choose ONE
  optional saved visit of the outgoing category (`ReplanEntities.existing_by_category`, mandatory visits are skipped and, if they are the
  only match, refused with `mandatory_poi`) and the best-ranked place of the incoming category that is not already planned
  (`RecommendationAgent.suggest_names`, same ranking as recommendations). The result is still an ordinary replace edit: the planner
  validates it, mandatory protection and the Stage 6.24 downgrade guard apply, nothing is saved before approval. New nullable slot
  `visit_date` (ChangePOI/ReplacePOI) says WHICH saved visit is meant; a date that is not a saved day is `day_unavailable`, never guessed.
  Literal names are resolved first, so a place whose own name is a category word keeps working.
* **Weather questions** — the weather tool now accepts several selectors only when they name the same day (competing selectors stay
  `invalid_weather_day`); the prompt defines trip-wide questions (all saved dates, never ask for one date, advice does not call
  `preview_trip_changes`, outside-horizon dates get conditional advice). `weather_advice.py` composes the same advice deterministically
  from server data (adverse days by `assessment`, confident non-mandatory outdoor visits, mandatory/unknown kept, horizon, inference
  footer) and is the verified fallback.
* **Fallback on `invalid_model_output`** — the turns that returned a long itinerary list were provider output failures after a
  successful read. The fallback no longer dumps the itinerary: weather advice for weather questions, a short honest "nothing was changed"
  text for change requests, tool text otherwise. Traces now record the enumerated `failure_stage` (e.g. `decision_schema`) so the next live
  run shows the exact cause; this stage could not reproduce it offline (no paid call).
* Recommendation ranking (not the assistant) gained catalog-evidence prominence (`recommendations/ranking.py`); `get_attraction_details`
  results are unchanged, the REST attraction-details response gained `listed_website` (catalog pointer, never verified information).

## 8g. Session persistence (Stage 6.27, frontend only)

Not an AI component. The React `Session` service keeps the access token in memory only; since Stage 6.27 it also stores the refresh token in
`sessionStorage` so a refresh of the same tab restores the session via `/auth/refresh` and `/auth/me` (no assistant, RAG, embedding, discovery or
visitor-information request is involved). Sign-out clears it first. Backend JWT validation, ownership checks and RLS are unchanged.

## 9. Known limitations

* Stage 6.23D retrieval: live Batch 1 (6 turns) gave a PARTIAL PASS (safety held; cold-start timeout and raw citation markers fixed
  offline in 6.23E-R1). Live multilingual quality, faithfulness and citation support are not validated; Stage 6.23F is prepared, not run. Hebrew/Russian retrieval depends on the model's English `query_en`; Hebrew hybrid Hit@10 was 0.658 in 6.23C.
* Stage 6.23D-R1 enforces only what is deterministic: citation identity/scope, URL safety, freshness routing by phrase patterns and
  typed evidence. It cannot prove that a claim is faithful to its passage or that a paraphrased price/hour is not "current"; a
  detector miss or a model that states a snapshot figure as fact is handled by instructions and the UI notice only (Stage 6.23E).
  Without the server secret (`TRAVELMIND_SUPABASE_SECRET_KEY`) sources are not stored. Wikivoyage attribution/licence for public
  deployment needs a legal review.

* Indoor/outdoor is a name/category inference. On an 80-place hand-labelled sample 69 % are classified and 87 % of those are
  correct (no indoor↔outdoor swap); the rest are left `unknown` on purpose. Landmarks with opaque names (Pantheon, Anne Frank
  House, Begijnhof) stay unknown, and many places are only `mixed`/moderate.
* Opening hours are mostly unknown/unverified; plans are provisional where hours are unknown.
* Travel time is an estimate; no live routing or traffic.
* One bounded live session was run for Stage 6.22 (6 turns, estimated USD 0.057; see `STAGE_6_22_FINAL_REPORT.md` §5b). The
  Stage 6.19 live evaluation was not executed; the Russian weather-replan flow was not exercised live.
* Visits the user selected are mandatory in the planner, so "replace outdoor with museums" is refused for them (Stage 6.24: the
  refusal names the protected visits and says nothing changed; the overview now carries a per-visit `mandatory` flag). Results can
  differ between languages for the same request: the server side is language independent, the choice of edits is model behaviour
  (Stage 6.24 added an equivalence glossary and a downgrade guard, but a real-model check is still pending, see
  `STAGE_6_24_MANUAL_ACCEPTANCE.md`).
* Hebrew address, plain-language wording and the equivalence glossary are prompt instructions; only the sanitizer (exact internal
  identifiers) and the server-written texts are deterministic guarantees.
* Stage 6.26: category replacements pick the first optional visit in itinerary order when several match and no date was given; the
  preview shows exactly what was removed and added. The model still decides the intent (offline tests use scripted models).
* Seven historical tests fail for pre-existing reasons (see the final report).
