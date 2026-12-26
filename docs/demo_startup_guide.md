# TravelMind 2.0 — Local DEMO Startup Guide (Stage 6.25)

One command starts the whole application locally. Run every command from the repository root in PowerShell.

> **Note for portfolio readers.** This is the author's operations guide for the local demo, kept as written ("owner" means the author). It needs the catalog Parquet files, RAG artifacts and local Supabase stack, none of which are included in this repository; see [data.md](data.md) and [setup.md](setup.md). Start scripts are Windows PowerShell only.

## 0. Before the first start (once per session)

1. Start **Docker Desktop** and wait until it is running.
2. Close older TravelMind servers you started by hand. Port **8000** must be free (an older backend on 8000 makes the launcher stop with a clear message; it never kills it for you). A Vite server already running on **5173** for this project is reused automatically.

## 1. Free check (no key, nothing started, nothing paid)

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start-demo.ps1 -Preflight
```

Checks Docker, local Supabase, the database migration head, Python and frontend dependencies, local data files, the Wikivoyage RAG artifacts in `C:\TravelMindBuilds`, spending limits, ports. It prints `Preflight passed` or the list of problems.

## 2. Start the demo

Paid session (assistant, RAG, attraction information):

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start-demo.ps1
```

Free session (every page works, all paid AI features off, **no key is requested**):

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start-demo.ps1 -NoLive
```

What happens: checks → configuration and limits summary → you type the confirmation phrase → **one masked key prompt** → backend → health wait → frontend → browser opens.

* **Confirmation phrase (exact):** `ENABLE TRAVELMIND DEMO SESSION`
* **API key:** typed once at the masked prompt (nothing is shown while typing). It goes only into the backend process of this session. It is never written to a file, profile, registry, `.env`, log, command line or the frontend, and is gone when the backend stops. Enter it again next session.
* **Browser URL:** http://127.0.0.1:5173/ (API: http://127.0.0.1:8000).
* Logs (never contain the key): `data\diagnostics\demo-backend.log`, `demo-frontend.log`. The session record (process ids only): `data\diagnostics\demo-session.json`.

## 3. Stop the demo

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\stop-demo.ps1
```

Stops only the backend (and frontend, if the launcher started it) recorded in the session file, after checking that the process id still belongs to them. A Vite server you started yourself, Docker and Supabase keep running; **all data is kept** (trips, conversations, itineraries, preferences, caches, usage ledgers). Add `-StopSupabase` only if you want the local stack stopped and the launcher started it. Afterwards it prints the estimated usage.

## 4. Spending limits (local application limits, not your OpenAI balance)

Defaults for one session; **nothing is queried from OpenAI billing**.

| Component | Default | Parameter |
|---|---|---|
| Assistant: chat answers + RAG query embeddings | USD 0.60 per UTC day/session | `-AssistantUsd` |
| Assistant total across all demo days | USD 1.20 | `-CampaignUsd` |
| Attraction discovery + visitor intelligence | USD 0.40 per UTC day, USD 0.80 per month | `-AttractionDailyUsd`, `-AttractionMonthlyUsd` |
| Assistant turns | 60 (money binds first) | `-Turns` |
| **Combined session ceiling** | **USD 1.00** | |

Example with different limits: `...start-demo.ps1 -AssistantUsd 0.40 -AttractionDailyUsd 0.20 -AttractionMonthlyUsd 0.40`.
Switches: `-NoRag` (no retrieval), `-NoAttractions` (assistant only), `-NoBrowser`, `-KnowledgeArtifactRoot <dir>`.

**How the limits behave**

* Every paid request reserves its worst-case cost first and is refused if it cannot fit; the reservation is replaced by the reported usage afterwards (no double counting). RAG query embeddings are inside the assistant budget.
* Discovery and visitor intelligence share **one persistent ledger** (SQLite). It survives restarts; the day is a **UTC day** (starts 02:00 Israel winter time / 03:00 summer time) and the month is a UTC month. Spending already recorded this month counts against the monthly cap.
* The assistant budget is process memory plus a small local ledger (`data\diagnostics\demo_ledger.json`, counters only). A **backend restart on the same UTC day keeps** the spend and turns already used. A new UTC day starts a new USD 0.60 session allowance, still limited by the USD 1.20 campaign total. If a crash happens in the middle of a turn, at most that single turn's reservation can be missing from the ledger. Deleting the ledger file is the deliberate way to reset: only do it after you reconciled real spending in the OpenAI dashboard.
* Switching trips or refreshing the page never resets any counter.
* Estimates are conservative local accounting, not an invoice: check the OpenAI dashboard after each session.

**Inspect usage** (read-only, any time):

```powershell
.\.venv\Scripts\python.exe -m backend.demo_preflight --usage
```

The assistant page also shows the assistant estimate and, separately, today's attraction-information estimate.

**When a budget is used up:** the assistant shows "provider unavailable"/"no demo turns remain" and attraction refresh buttons report the limit; everything else (trips, itineraries, recommendations, planning, weather, saved conversations, saved sources and cards) keeps working. To continue: wait for the next UTC day, or restart with higher limits after reconciling the real balance.

## 5. What is enabled

* **Free (always):** registration/login, trips, destination search, preferences, manual and recommendation-based itineraries, route optimization, recommendations and feedback, weather forecasts, saved attraction information, conversation history, restoring saved RAG sources and read-only cards.
* **Paid (only with a live session, inside the limits):** the AI assistant (weather-aware proposals, explicit approval still required), Wikivoyage RAG (dense retrieval; local search, one paid query embedding per question), attraction discovery and visitor information (opening hours, price, accessibility).
* Opening a page or restoring a conversation **never** starts a paid request. Attraction discovery and visitor information refresh only when you press the button ("Refresh sourced attractions", "Check visitor information").
* The assistant works in **any trip you own** (you may create several); other users' trips remain invisible (normal authentication and database row-level security).

## 6. Historical and new trips

Sign in with your existing local account to see earlier trips. Create new trips in the UI as usual. RAG answers use only the trip's own destination and only for destinations covered by the Wikivoyage artifacts.

## 6b. Signing in and page refresh (Stage 6.27)
* Sign in once per browser tab. Pressing F5 / Ctrl+R keeps you signed in on the same page (a short "Loading TravelMind" screen shows while the session is restored; the sign-in page does not flash). Closing the tab, or **Sign out**, ends it: the next visit asks for the password again.
* Restoring a session only talks to the sign-in service and never starts an assistant, RAG, discovery or visitor-information request.
* If the server was restarted, the saved session is rejected or expired, or you signed in from another tab and rotated the session, you are sent to the sign-in page and returned to the same route after signing in.

## 7. If something fails

| Symptom | Action |
|---|---|
| `Docker Desktop is not available` | Start Docker Desktop, run again |
| `Port 8000 is already used by ...` | Stop that program yourself (or `stop-demo.ps1` if it is an earlier demo) and run again |
| `database migration head ... differs` | Nothing was changed. Do not apply migrations on your own; report it |
| Backend not healthy | Read `data\diagnostics\demo-backend.log`; the launcher already stopped it |
| Frontend does not start: "another Vite dev server" | Vite allows one server per project: use the running one on 5173 or stop it |
| Assistant says unavailable right after start | Wrong key, no network, or the budget/ledger is used up: run `--usage`, then restart and re-enter the key |
| Backend crashed | Run `stop-demo.ps1`, then `start-demo.ps1`; usage ledgers are kept |

## 8. Known limitations

* The launcher is proven offline and the owner confirmed a successful free-mode startup. The paid session (key, assistant, RAG, attraction intelligence) has not been run yet; the first live session is its real acceptance. This is a local demo, not a production deployment.
* Assistant spending is advisory local accounting; attraction spending is persistent and atomic.
* Costs are estimates from reported token usage and conservative reservations; the provider's own invoice is the final authority.
* Mandatory visits cannot be changed from the assistant (explained in the answer).
* RAG covers only destinations present in the Wikivoyage artifacts; first RAG answer in a new trip destination can be slower (warm-up).
