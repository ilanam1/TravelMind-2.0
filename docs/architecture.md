# Architecture

TravelMind 2.0 is a **modular monolith**: one FastAPI process with internal packages, one React single-page app, a Streamlit fallback UI, and a local Supabase stack. There are no microservices or message buses. This page describes what the code in this repository does; where a statement comes from a report rather than the code, it says so.

## 1. Components

```mermaid
flowchart TB
    subgraph Client
        FE[React 19 + TypeScript + Vite<br/>TanStack Query, Tailwind]
        ST[Streamlit fallback UI]
    end

    subgraph Backend[FastAPI backend - Python 3.11]
        API[REST API, ownership checks]
        REC[recommendations/<br/>ranking, preferences, learning]
        MEM[personalized_memory.py]
        PLAN[planning/<br/>Greedy + OR-Tools CP-SAT + validator]
        ORCH[agents/orchestrator.py<br/>LangGraph model/tools graph]
        TOOLS[agents/tools.py<br/>9 registered, 8 model-visible]
        KNOW[knowledge/ + agents/knowledge_rag.py<br/>destination-scoped RAG, opt-in]
        DISC[attraction_intelligence*, discovery*<br/>bounded LLM calls]
    end

    subgraph Data
        PG[(Supabase PostgreSQL<br/>RLS, 11 migrations)]
        AUTH[Supabase Auth - JWT]
        PQ[(DuckDB over Parquet<br/>integrated POI catalog)]
        SQ[(SQLite overlay + identity registry)]
        IDX[(RAG artifacts: chunks, vectors, FTS<br/>external, not in repo)]
    end

    OAI[OpenAI Responses API + Embeddings]
    WX[Open-Meteo]
    WD[Wikidata / Wikipedia / Wikimedia Commons]

    FE --> API
    ST --> API
    API --> AUTH
    API --> PG
    API --> REC --> PQ
    REC --> MEM --> PG
    API --> PLAN
    API --> ORCH --> TOOLS
    ORCH --> OAI
    TOOLS --> REC
    TOOLS --> PLAN
    TOOLS --> KNOW --> IDX
    KNOW --> OAI
    TOOLS --> WX
    TOOLS --> SQ
    DISC --> OAI
    DISC --> WD
    DISC --> SQ
```

| Layer | Responsibility |
|---|---|
| `frontend_web/` | Primary UI: sign-in, trips, Manual and Smart Planning, itinerary, assistant, weather, preferences. Talks only to the backend REST API (no `supabase-js` in the browser). Only a refresh token is kept in `sessionStorage`; the identity is always re-derived from the server. |
| `frontend/` | Streamlit fallback UI. |
| `backend/` | REST API, services, assistant orchestration, planner, recommender. |
| `supabase/` | Local Supabase configuration and 11 SQL migrations (trips, drafts, itinerary versions, proposals, chat, personalized memory, signed evidence), with row-level security. |
| DuckDB + Parquet | Read-only attraction catalog and destination (GeoNames) table. Not distributed in this repository. |
| SQLite overlay | Canonical identity registry, live-discovered places, visitor-information cache and usage ledgers; created at runtime. |

## 2. Request paths

1. **Manual / Smart planning (no LLM).** The UI calls the REST API; the recommender reads the catalog, the planner builds a schedule, the validator re-checks it, and the user approves it. The result is stored as an immutable version.
2. **Assistant turn.** The user message enters the LangGraph `Orchestrator`. The `model` node asks the model for a strict-schema decision (answer, tool call, or clarification). The `tools` node runs the chosen tool. Read tools return data; `preview_trip_changes` and `propose_preference_changes` only create *proposals*. A final check validates reply language, proposal-claim honesty and unsupported factual claims, with at most one tool-free repair pass.
3. **Approval.** Only the UI can approve a proposal; approval carries a receipt, an input digest and an idempotency key.

## 3. Assistant tools

Registered in `backend/agents/tools.py` (9 registered, 8 visible to the model; `preview_trip_replan` is internal): `get_current_itinerary`, `search_trip_pois`, `recommend_trip_pois`, `get_trip_weather`, `get_trip_knowledge`, `get_attraction_details`, `propose_preference_changes`, `preview_trip_changes`. See [agent_architecture.md](agent_architecture.md) for the full inventory, limits, retry and tracing rules.

## 4. Design invariants

* The LLM never replaces the mathematical planner and has no write tool.
* Preference precedence is temporary > trip > global > learned > unspecified; explicit zero is not "unspecified".
* An approved itinerary is never silently changed; versions are immutable.
* Unknown or conflicting facts stay unknown; freshness policies are enforced.
* Indoor/outdoor is an inference from names and categories, never a verified fact.
* Accommodation is never selectable or recommended.
* Provider retry is controlled (one retry, safe failures only, budget-accounted). Traces contain no message text, prompts, keys or raw user ids.
* Paid capabilities are off unless the operator starts a live session with their own key and explicit spend caps.

## 5. External services

| Service | Use | Cost |
|---|---|---|
| OpenAI Responses API | Assistant, visitor-information extraction, live discovery | Paid, budgeted |
| OpenAI Embeddings (`text-embedding-3-small`) | One query embedding per RAG turn | Paid, budgeted, never retried |
| Open-Meteo | 7-day forecast | Free, no key |
| Wikidata / Wikipedia / Wikimedia Commons | Identity checks, official-site discovery, thumbnails (fetched at runtime, not stored) | Free |

## 6. Where to read the code

| Topic | Path |
|---|---|
| Assistant graph | `backend/agents/orchestrator.py`, `provider.py`, `tools.py` |
| Ranking and learning | `backend/recommendations/` (`learning.py`, ranking modules), `backend/personalized_memory.py` |
| Planner and validator | `backend/planning/` |
| RAG | `backend/knowledge/`, `backend/agents/knowledge_rag.py`, `embedding.py`, `knowledge_evidence.py` |
| Demo mode and budgets | `backend/demo_mode.py`, `backend/demo_preflight.py`, `scripts/start-demo.ps1` |
| Migrations | `supabase/migrations/` |
