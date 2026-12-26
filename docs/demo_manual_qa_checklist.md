# TravelMind 2.0 — Manual QA Checklist (full product, for UX notes and screenshots)

> **Note for portfolio readers.** Internal development document kept as written. References to `STAGE_*` report files, the "owner", and `C:\TravelMindBuilds` refer to the author's original working tree; those reports are not included here (the sanitized final reports are under [reports/](reports/)).

Start with `DEMO_STARTUP_GUIDE.md`. Tick, write a one-line note, attach a screenshot name. No design decisions are implied by this list.
Legend: **F** = free, **$** = uses the paid budget (only in a live session; press paid buttons deliberately). Check `--usage` after the paid parts.

| # | Area | Check | F/$ | Result / note / screenshot |
|---|---|---|---|---|
| 1 | Account | Register (confirmation state), sign in, sign out, wrong password message | F | |
| 2 | Trips | Create a trip, list, open, edit dates, delete a test trip; create a second and a third trip | F | |
| 3 | Destination | Search several cities (Paris, Rome, Bangkok, a non-ASCII name), choose one, change it | F | |
| 4 | Preferences | Set trip and global preferences; explicit zero vs unset; refresh keeps them | F | |
| 5 | Recommendations | Open recommendations, filters, feedback (like/dislike), no duplicate places | F | |
| 6 | Manual itinerary | Add/remove places, order, save a version, view versions | F | |
| 7 | Generated itinerary | Generate from recommendations, review warnings/assumptions, approve, check immutable version | F | |
| 8 | Route optimization | Compare the plan before/after, travel times, daily windows | F | |
| 9 | Weather | Forecast page for trip dates, dates outside the forecast | F | |
| 10 | Attraction details | Open details: nothing paid starts by itself; press **Check visitor information** once; refresh the page and confirm no second paid request; opening hours / price / accessibility display | $ | |
| 11 | Sourced discovery | Press **Refresh sourced attractions** once; limit message when the cap is reached | $ | |
| 12 | Assistant — basics | Ask in English, Hebrew, Russian: itinerary, weather, a recommendation; language follows the message; natural Hebrew without feminine singular forms | $ | |
| 13 | Assistant — plain wording | No internal terms (`best_day_to_add`, `mandatory_poi`, enum words) in answers or in failed-change cards | $ | |
| 14 | Weather-aware proposal | "It will rain tomorrow, replace outdoor attractions with museums" in each language: one proposal card, replace not add-only, text matches the card | $ | |
| 15 | Mandatory visit | Ask to replace a mandatory visit: no proposal, the visit is named, "nothing changed" | $ | |
| 16 | Approval | Proposal preview does not change the itinerary; approve once → new version; approve again → no second version; reject/expire | F after 14 | |
| 17 | RAG | Ask a destination-knowledge question (e.g. Louvre history): numbered [n] citations, Sources panel, only the trip destination, an out-of-destination question is refused | $ | |
| 18 | **Pending 6.23:** Sources panel after refresh | Reload the page on the RAG answer: Sources panel and citations still there, no paid request | F | |
| 19 | **Pending 6.23F-R1:** informational card persistence | Create a new visitor-information / weather / itinerary card via the assistant, reload: it returns as a read-only "saved copy"; proposal/search/recommendation cards do NOT return (by design) | F after 12 | |
| 20 | **Pending 6.24:** live language checks | Hebrew address, he/en/ru equivalence, optional-attraction replacement by the real model | $ | |
| 21 | Conversations | Several threads, switch trips, restore old threads (no paid requests), counters do not reset | F | |
| 22 | Budget exhaustion | With low limits (`-AssistantUsd 0.05`) use the assistant until it says unavailable; confirm trips, itineraries, recommendations, weather and saved conversations still work | $ then F | |
| 23 | Trip switching | Use the assistant in trip A and trip B in one session; spend counter continues | $ | |
| 24 | Ownership | Second account cannot see the first account's trips or threads | F | |
| 25 | Streamlit fallback (if wanted) | `start-local.ps1 -Component Frontend` still opens | F | |
| 26 | UX comments | Unnecessary text, unclear labels, layout issues, mobile width (375 px) and tablet (768 px) | F | |
| 28 | **Pending 6.27:** refresh keeps the session | Sign in, open a trip, go to Manual, Smart, Itinerary, Assistant, Weather, Preferences: on each press F5 and Ctrl+Shift+R. You stay on the same page and trip, a short "Loading TravelMind" appears, no sign-in page flash, no assistant/RAG/paid request | F | |
| 29 | **Pending 6.27:** sign-out is final | Sign out, press F5 / Back: sign-in page, no private data; sign in again; close the tab, open a new tab: sign-in required | F | |
| 27 | Stop | Run `stop-demo.ps1`; start again; data and conversations are still there | F | |

After the paid parts record: `.\.venv\Scripts\python.exe -m backend.demo_preflight --usage` and compare with the OpenAI dashboard.
