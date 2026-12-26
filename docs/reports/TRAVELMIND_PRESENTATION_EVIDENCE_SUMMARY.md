# TravelMind 2.0 — Presentation evidence summary

> **Note for portfolio readers.** Internal report written for the course lecturers, kept as written. "Owner" means the project author (Ilan Amuev). File names such as `STAGE_*.md`, `evaluation/**` result artifacts, `data/**` and `EDA_OpenStreetMap (1).ipynb` refer to the author's original working tree; most of those files are **not** included in this repository (sanitized notebooks are in `notebooks/`, the final assistant evaluation in `evaluation/final_assistant/`). Statements about test counts describe the original environment. Text on the "related work" section is unverified.

Extract of `TRAVELMIND_FINAL_ACADEMIC_REPORT.md` (same commit, HEAD `18ddf47`, no code changed, no paid call). Every value below is traced to a file in the full report; section numbers (§) refer to that report. Labels: VERIFIED · PARTIALLY VERIFIED · HISTORICAL RESULT · MANUAL ACCEPTANCE · NOT EVALUATED. Evidence types: S scripted · D deterministic · L live LLM · A AI-assisted review · H human · M manual owner.

## 1. Time plan (12 minutes, no source code on slides)

| Part | Minutes |
|---|---:|
| Existing slides 1–6 (title … architecture) | 4:30 (tighten to ≈45 s each) |
| Slide 7 Methodology and AI orchestration | 1:00 |
| Slide 8 Recommendation and adaptive memory | 1:15 |
| Slide 9 Route optimization experiments | 1:15 |
| Slide 10 RAG methodology and results | 1:15 |
| Slide 11 Live data, assistant and engineering results | 1:00 |
| Slide 12 Lessons, limitations, future work | 0:45 |
| Live demo (inside slide 12 or as slide 13) | 1:00 |
| **Total** | **12:00** |

## 2. The ten strongest verified numbers

| # | Metric | Value | Scope | Source (file → location) | Status |
|---|---|---|---|---|---|
| 1 | Catalog records, distinct ids | **1,320,273** (= 874,957 OSM-only + 441,765 Wikivoyage-only + 3,551 matched) | `integrated_pois_v4.parquet` | DuckDB `count(*)`, `count(distinct poi_id)`, group by `source_type` (§4.4) | VERIFIED (records, not unique attractions) |
| 2 | Recommendation Precision@5, interest-aware vs distance | **0.720 vs 0.154** (P@10 0.631 vs 0.130; NDCG@10 0.785 vs 0.208) | 18 scenarios, 5 destinations, AI-assisted labels | `MILESTONE_6_3C_FINAL_QUALITY_REPORT.md` table; `evaluation/recommendations/results/quality.json` | PARTIALLY VERIFIED |
| 3 | Memory effect, Paris real catalog, 100 fixed candidates | Amorino rank **28 → 1**; top-10 food items **0/10 → 10/10**; learned weight 2/5, confidence 0.4737; disabling returns to rank 28 | scripted ratings | `evaluation/agent_stage68/ranking-comparison.json` (`real_catalog_sanity.states`) | VERIFIED (behaviour only) |
| 4 | Hybrid planner vs Greedy, Paris 2 days × 12 | **3,532 vs 3,492** (+40, +1.1 %), CP-SAT optimal, validator passed | one run | `evaluation/planning/results/hybrid_6_5c.json` → `cases[paris]` | VERIFIED |
| 5 | Hinted CP-SAT, 3 days × 36 | standalone **3,150** → hybrid **7,680** (= Greedy; bound 7,810) | one run | same file, `size_3x36` | VERIFIED |
| 6 | Maximum problem, 14 days × 60 | CP-SAT: no schedule in 5 s; Greedy **35,000** valid in 0.29 s; hybrid total 7.99 s | one run | same file, `size_14x60` | VERIFIED |
| 7 | RAG strategy comparison (English, 38 intents), nDCG@10 | lexical **0.463**, hybrid **0.638**, dense **0.726**; Hit@10 0.921 / 1.000 / 1.000 | 180 cases, 1,485 judged pairs, single AI reviewer | `STAGE_6_23C_FINAL_REPORT.md` §11–14 | PARTIALLY VERIFIED |
| 8 | RAG corpus | 34,821 articles → 1,106,046 occurrences → **664,983 chunks** → **661,712 unique vectors** (1,536-d) | Wikivoyage snapshot | `STAGE_6_6B_4_FULL_CHUNK_CLOSEOUT_REPORT.md`; `backend/knowledge/config.py` | VERIFIED |
| 9 | Assistant live rubric | 6.7A baseline **9/15** → after repair **21/21** (15 original + 6 fresh paraphrases); foreign-trip requests: 0 provider calls | development set, `gpt-5.4-mini`, reasoning `none` | `STAGE_6_7A_FINAL_ACCEPTANCE_REPORT.md` | PARTIALLY VERIFIED |
| 10 | Engineering regression | **1,999 passed / 39 skipped / 7 documented failures** (Python, Stage 6.26); **169** Vitest (Stage 6.27) | local Windows | `STAGE_6_26_FINAL_REPORT.md` §2, `STAGE_6_27_FINAL_REPORT.md` §5 | VERIFIED (last full Python run is 6.26) |

Honorable mentions: GeoNames 34,210 places / 244 countries (§4.2); OSM named candidates with coordinates 99.99 % after geometry resolution (Thailand, §4.1); Wikivoyage 445,316 listings parsed (§4.3); safety: 0 wrong-destination sources and 0 fabricated citations over 11 live RAG turns (small n).

## 3. The five engineering design decisions

1. **LLM around a deterministic core.** The model chooses tools and writes text; planning, ranking, validation and persistence are code. No write tool exists; every change is a proposal + user approval + immutable version.
2. **Hybrid optimization.** Greedy first (always valid), CP-SAT hinted with Greedy's solution, independent validator decides; fallback to validated Greedy.
3. **Honest data policy.** Unknown stays unknown: quote-verified visitor facts, freshness windows, "inferred" labels for indoor/outdoor, no bypass of blocked sites, accommodation never recommended.
4. **Scoped, cited RAG.** Retrieval limited to the trip destination, server-validated numbered citations, signed sources, budgeted paid calls, opt-in.
5. **Cost and safety budgets.** Per-turn limits (5 model calls, 8 tools, 75 s), one controlled retry, ledgers with daily/monthly USD caps, DEMO caps USD 0.60 assistant / 0.40 attractions per day.

## 4. The three most significant failed or insufficient approaches (and the lesson)

| Approach | Evidence | Lesson |
|---|---|---|
| **First RAG design** (blind retrieval + LLM interpretation) | Geographic mismatch **53/720 = 7.36 %** (gate ≤ 5 %; Hebrew 12.92 %); interpretation conditions fully correct 1/9, 2/9, 5/9, 6/9 vs 8/9 required → frozen (`STAGE_6_6B_2_R3_BLIND_FINAL_EVALUATION_REPORT.md`, `STAGE_6_6_FINAL_RAG_CLOSEOUT_REPORT.md`) | Geography, not similarity, is the hard part; scope by trip destination and keep the LLM out of the gate. |
| **Standalone CP-SAT at scale** | No incumbent at 5×36 and 14×60 in 5 s; at 3×36 only 3,150 vs Greedy 7,680 (`hybrid_6_5c.json`) | An exact solver needs a good starting point and a safety net. |
| **Visitor information coverage** | Opening hours verified for 1 of 6 attractions (R1), 4 of 8 (6.18); 3/8 and 2/6 blocked by operators; live discovery accepted 0 candidates in Stage 6.13 | Report "unknown" rather than guess; verified quotes cost coverage but prevent false facts. |

Secondary: hybrid retrieval did not beat dense (nDCG@10 −0.088, significant); weighted vs unweighted ranking tied in the benchmark.

## 5. Slide-by-slide proposal (slides 7–12)

### Slide 7 — Methodology and AI orchestration (1:00)
* **Main message:** a language model controls the conversation, not the decisions.
* Points: one LangGraph agent loop (model ↔ tools) with 8 read/propose tools; deterministic services for recommendation, memory, planning, validation; model `gpt-5.4-mini` (reasoning low), `text-embedding-3-small` for RAG queries only; proposals need explicit user approval; he/en/ru replies chosen by the server.
* **Diagram:** boxes: User → React → FastAPI → Assistant (LangGraph: model ⇄ tools) → [Recommender · Memory · Planner+Validator · Weather · Knowledge · Visitor-info] → Supabase (Auth/RLS) / DuckDB catalog; mark LLM-only box and "no write tool".
* **Values:** 1 LLM agent, 9 registered tools (8 visible), limits 5 model calls / 8 tool calls / 75 s.
* **Sources:** `AGENT_ARCHITECTURE.md` §1–2; `backend/agents/tools.py`; `backend/agents/provider.py:19`.
* **Hebrew notes:** "המערכת בנויה כמונוליט מודולרי. יש סוכן LLM אחד בלבד – העוזר – והוא יכול רק לקרוא מידע ולהציע שינויים. כל התכנון, הדירוג והאימות נעשים בקוד דטרמיניסטי, וכל שינוי במסלול דורש אישור מפורש של המשתמש. כך המודל לא יכול 'להמציא' מסלול או לשנות אותו בשקט."

### Slide 8 — Recommendation engine and adaptive memory (1:15)
* **Main message:** transparent scoring + a small, explainable learner that adapts to the user's ratings.
* Points: 8 interests, weights 0–5, precedence trip > global > learned; score = 100·(0.85·interest + 0.15·distance); memory = rating-shrinkage estimator (prior strength 2.0, ≥ 2 directional ratings) — not neural training; reset, disable and per-user isolation.
* **Diagram:** feedback loop (rate → store → learn → blend with explicit preferences → re-rank → rate), with toggle/reset side arrows.
* **Chart A:** grouped bars P@5 / P@10 / NDCG@10: distance 0.154/0.130/0.208; unweighted 0.500/0.423/0.540; personalized-balanced 0.500/0.423/0.540; interest-aware 0.720/0.631/0.785 (scenario counts 13–15; AI-assisted labels).
* **Chart B (example):** Amorino rank before 28 / after 1; food share in top-10 0/10 → 10/10.
* **Values caveat on slide:** "18 scenarios, synthetic profiles; behavioural adaptation, not user satisfaction".
* **Sources:** `MILESTONE_6_3C_FINAL_QUALITY_REPORT.md`, `evaluation/recommendations/results/quality.json`, `backend/recommendations/learning.py`, `evaluation/agent_stage68/ranking-comparison.json`, `STAGE_6_8_FINAL_ACCEPTANCE_REPORT.md`.
* **Hebrew notes:** "הדירוג משלב עניין של המשתמש (לפי שמונה תחומי עניין) ומרחק. כשהמשתמש מדרג מקומות, נלמד משקל לכל תחום באמצעות אומדן סטטיסטי עם התכווצות – אין כאן אימון רשת נוירונים. בדוגמה מפריז, שני דירוגים חיוביים העלו את Amorino ממקום 28 למקום 1, וכיבוי הזיכרון החזיר את הסדר המקורי. זו הוכחה להתאמה התנהגותית – לא למדידת שביעות רצון משתמשים. לגבי המחקר המקורי עם Foursquare ורשתות נוירונים: יש להציג את תוצאותיו ממקורו – הן אינן נמצאות במאגר הנוכחי."

### Slide 9 — Route optimization experiments (1:15)
* **Main message:** a hybrid Greedy → hinted CP-SAT → independent validator gives valid plans at every scale and optimal ones when small.
* Points: objective 600/visit + interest bonus − 10/travel-minute; mandatory visits, windows, breaks, opening-hours policy; Greedy 0.04–0.29 s on the synthetic size cases; CP-SAT optimal on all 3 real cities; hints rescue the mid-size case; Greedy fallback when CP-SAT finds nothing; validator rejects corrupt solutions (unit tests).
* **Chart:** grouped bars of objective per case (Greedy / CP-SAT / Hybrid), log-scale not needed if normalised: show per-case values below; mark "no schedule" for CP-SAT at 5×36 and 14×60; secondary line: hybrid total seconds.

| Case | Greedy | CP-SAT | Hybrid | Hybrid s |
|---|---:|---:|---:|---:|
| Known optimum 1×3 | 1,710 | 1,710 | 1,710 | 0.02 |
| Rome 3×12 | 1,087 | 1,087 | 1,087 | 1.33 |
| Bangkok 2×12 | 4,216 | 4,216 | 4,216 | 2.55 |
| Paris 2×12 | 3,492 | 3,532 | 3,532 | 1.20 |
| 3×36 | 7,680 | 3,150 | 7,680 | 5.30 |
| 5×36 | 12,560 | none | 12,560 | 4.73 |
| 14×60 | 35,000 | none | 35,000 | 7.99 |
* **Conditions:** one run per case, Windows i7-1260P, OR-Tools 9.15.6755, 1 worker, 5 s limit; travel times are estimates (Haversine ×1.25); "objective" is not accuracy.
* **Sources:** `evaluation/planning/results/hybrid_6_5c.json`, `MILESTONE_6_5B_ROUTE_OPTIMIZATION_REPORT.md`, `MILESTONE_6_5C_…`.
* **Hebrew notes:** "Greedy מהיר ותמיד נותן תוכנית תקפה אבל לא יודע אם היא טובה; CP-SAT מוכיח אופטימליות בבעיות קטנות – בשלוש הערים האמיתיות – אבל בבעיות גדולות לא מצא פתרון ב-5 שניות. השילוב מעביר את פתרון ה-Greedy כרמז ל-CP-SAT, ומאמת עצמאי מכריע מה נבחר. בפריז הגענו ל-3,532 מול 3,492; ב-3×36 הרמז העלה מ-3,150 ל-7,680. הציון הוא ערך פונקציית המטרה, לא אחוז דיוק, וזמני הנסיעה הם הערכה."

### Slide 10 — RAG: methodology and evaluation (1:15)
* **Main message:** retrieval over Wikivoyage works when scoped to the trip destination; dense retrieval beat lexical and hybrid; the first design failed and was redesigned.
* Points: 34,821 articles → 664,983 chunks (≤ 384 tokens) → 661,712 vectors; lexical vs dense vs hybrid (RRF); destination scope only; numbered, signed citations; pilot: 11 live turns, 0 wrong-destination sources, 0 fabricated citations; first design: geographic mismatch 7.36 % — failed.
* **Chart:** English retrieval, bars of Hit@10 / MRR@10 / nDCG@10 for lexical (0.921/0.740/0.463), hybrid (1.000/0.886/0.638), dense (1.000/0.886/0.726); second chart: Hit@10 by language (en/he/ru): lexical 0.921/0.053/0.026, dense 1.000/0.632/0.921, hybrid 1.000/0.658/0.921.
* **Caveats on slide:** "single AI reviewer, 180 cases; no real-user holdout; pilot, not a validated system".
* **Sources:** `STAGE_6_23C_FINAL_REPORT.md` §11–16; `STAGE_6_6B_2_R3_BLIND_FINAL_EVALUATION_REPORT.md`; `STAGE_6_6B_4_FULL_CHUNK_CLOSEOUT_REPORT.md`; `STAGE_6_23_RAG_CLOSEOUT_REPORT.md`.
* **Hebrew notes:** "בשלב הראשון ה-RAG נכשל בבדיקה הגיאוגרפית: 7.36% אי-התאמה מול סף של 5%, ובעברית 12.9%. הלקח: הבעיה הקשה היא גיאוגרפיה. בגרסה הסופית החיפוש מוגבל ליעד הטיול בלבד, כל תשובה מצטטת מקורות ממוספרים, והמערכת מסרבת כשאין ראיה. בהשוואת האסטרטגיות הדנסי ניצח (nDCG 0.726), הלקסיקלי היה החלש ביותר, והמשולב לא הוסיף ערך. השיפוט נעשה על ידי סוקר AI יחיד, ולכן זו תוצאה חלקית. בפיילוט חי של 11 תורות לא נמצא מקור לא נכון או ציטוט מומצא, אך המדגם קטן."

### Slide 11 — Live data, assistant and engineering results (1:00)
* **Main message:** every live component was measured; coverage is partial and failures are reported honestly.
* **Chart/table:**
  * Assistant live rubric: 9/15 → 21/21 (development set); 6.7C 6/6; 6.22 6 turns partly successful.
  * Visitor info (6 attractions, 13 paid requests, ≈ USD 0.149): hours 1/6, price 4/6, accessibility 1/6, booking 3/6; Sainte-Chapelle full set shown in the owner's acceptance.
  * Cost: ≈ USD 0.007–0.014 per assistant turn; RAG: one embedding request of 4,248 tokens cost USD 0.000085 (calculated, offline benchmark; per-question cost not separately measured).
  * Engineering: 1,999 Python passed (7 known failures), 169 Vitest, 6 + 4 documented Playwright.
* **Sources:** §7, §10, §12 of the full report.
* **Hebrew notes:** "בדקנו כל רכיב חי בנפרד: העוזר עבר 9 מתוך 15 במבחן הראשון ו-21 מתוך 21 אחרי תיקון, אך זה סט פיתוח. מידע למבקרים: שעות פתיחה אומתו רק ל-1 מתוך 6 אטרקציות בהרצה האחרונה, כי חלק מהאתרים חוסמים גישה אוטומטית – המערכת מדווחת 'לא ידוע' ולא ממציאה. בדיקות: 1,999 בדיקות Python עברו ו-7 כשלונות ידועים שתועדו."

### Slide 12 — Lessons, limitations, future work (0:45) + demo
* Lessons: move decisions out of the model; keep a validated fallback; evaluate with frozen protocols and keep failures.
* Limitations: AI-assisted evaluations, no user study; hours coverage; estimated travel; CP-SAT scale; latency (median 10 s per turn on 30 local turns); not production-deployed.
* Future work: user study with held-out ratings; real routing engine; broader data and structured sources; independent human holdout for RAG; production deployment and HttpOnly-cookie sessions.
* **Hebrew notes:** "השלמת הפיתוח אינה אומרת שהמערכת מוכנה לייצור. הגבלות עיקריות: הערכות שנעשו ברובן בסיוע AI, ללא מחקר משתמשים; כיסוי נמוך של שעות פתיחה; זמני נסיעה מוערכים; ופריסה מקומית בלבד."

### Demo (1:00, only verified flows; start `scripts\start-demo.ps1 -NoLive` for a free demo)
1. Sign in, refresh the page in a trip: stays on the same page (Stage 6.27; owner acceptance of this fix is still pending — rehearse first).
2. Manual Planning: recommended Paris attractions, rate one, show the changed ranking (free).
3. Smart Planning: generate a proposal, show timeline, mandatory "Must visit" box, approval gate (free).
4. If a paid session is authorised: assistant "what to replace if it rains" (weather advice) and "replace one shopping stop with a museum on 24.12" (proposal, nothing saved until approval) — both owner-observed in 6.26; Louvre vs Carrousel; Sainte-Chapelle visitor information.
Avoid in a live demo: first RAG question within seconds of start (cold start up to ≈ 12 s), Colosseum/Eiffel visitor refresh (operator blocks).

## 6. Chart specification (exact values)

| Chart | Type | Series / labels | Values | Units & condition |
|---|---|---|---|---|
| C1 Recommendation quality | grouped bar | Precision@5, Precision@10, NDCG@10 × {distance, unweighted, personalized-balanced, interest-aware} | P@5 .154/.500/.500/.720; P@10 .130/.423/.423/.631; NDCG@10 .208/.540/.540/.785 | mean over valid scenarios (13–15, 9 for NDCG); AI-assisted labels |
| C2 Memory before/after | slope or two bars | Amorino rank; share of food in top-10 | 28 → 1; 0 → 10 of 10 | Paris, 100 candidates, scripted ratings |
| C3 Planner objective | grouped bar | Greedy, CP-SAT, Hybrid × 7 cases | table in slide 9 | integer objective; CP-SAT "no schedule" at 5×36, 14×60 |
| C4 Planner runtime | line (log y) | hybrid total seconds | 0.02, 1.33, 2.55, 1.20, 5.30, 4.73, 7.99 | one run, 5 s solver limit |
| C5 Retrieval by strategy | grouped bar | Hit@10, MRR@10, nDCG@10 × {lexical, hybrid, dense} (English) | .921/.740/.463; 1.000/.886/.638; 1.000/.886/.726 | 38 positive intents |
| C6 Retrieval by language | grouped bar | Hit@10 × {en, he, ru} × strategy | lexical .921/.053/.026; dense 1.000/.632/.921; hybrid 1.000/.658/.921 | raw queries, 38 intents |
| C7 First RAG gate | bar + threshold | geographic mismatch en/he/ru/overall | 3.75 %, 12.92 %, 5.42 %, 7.36 % vs 5 % limit | 6.6B-R3, 720 slots |
| C8 Visitor info coverage | stacked/count | verified of 6: hours, price, accessibility, booking | 1, 4, 1, 3 | live run 20 Dec 2026 (R1) |
| C9 Data funnel | horizontal funnel | Wikivoyage: 80,838 pages → 34,821 articles → 1,106,046 occurrences → 643,672 eligible → 664,983 chunks → 661,712 vectors | as listed | different units; label each |

Recommended diagrams: (D1) architecture layers (§2.1 table), (D2) assistant graph with tool list, (D3) feedback loop, (D4) planner pipeline Greedy → hinted CP-SAT → validator → fallback, (D5) RAG pipeline (corpus → chunks → vectors/FTS → scoped retrieval → cited answer), (D6) data integration (OSM + Wikivoyage + GeoNames → 1,320,273 records).

## 7. Final data summary table (for slides 4–5 correction/reference)

| Source | Raw / candidate scale | Preserved | Notes |
|---|---|---|---|
| OpenStreetMap (IT, ES, TH) | 2,145,541 candidates; 866,627 named (40.39 %); 618,566 named with coordinates before geometry resolution | **878,508** catalog records (IT 431,419; ES 368,327; TH 78,762) | Thailand geometry resolution 99.99 % |
| GeoNames (`cities15000`) | 34,210 | **34,210**, 244 country codes | no duplicate ids; 4 destination types |
| Wikivoyage (EN dump) | 80,838 pages; 34,821 articles; 446,206 listing templates | **445,316** listings (281,302 with valid coordinates, 63.17 %); **561,866** section records | 3,103 cross-article duplicate groups noted |
| Integrated catalog V4 | — | **1,320,273** records (accommodation 166,315; support 47,661; unresolved category 40,649); **960,090** meet the name/coordinate/category eligibility rule | 3,551 cross-source matches; records ≠ unique real-world attractions |

## 8. Questions lecturers may ask — accurate answers

1. *Is this a multi-agent system?* One LLM agent loop (the assistant) with tools. Other "agents" in the code are deterministic services.
2. *Do you train a neural recommender?* No. Recommendation is a transparent cosine/distance score; memory is a closed-form shrinkage estimator. The original Foursquare/neural experiments are separate prior work (results not part of this repository).
3. *How do you know the plans are valid?* An independent validator recomputes every constraint from the pinned input; plans that fail are suppressed; unit tests inject a corrupt solver result. Validity ≠ user satisfaction.
4. *Why not CP-SAT alone?* It found no schedule at 5×36 and 14×60 in 5 s; at 3×36 it reached 3,150 vs 7,680 for Greedy.
5. *Why did RAG fail the first time?* Geographic mismatch 7.36 % > 5 % and weak Hebrew; fixed by scoping to the trip destination; the redesigned pilot is small and AI-judged.
6. *Is hybrid retrieval better?* Not in our data: dense had higher nDCG@10 (0.726 vs 0.638, paired-bootstrap significant); hybrid only helps as fallback without vectors.
7. *Accuracy of the assistant?* There is no single accuracy: 9/15 → 21/21 on a development rubric; later stages by manual acceptance. A proposed final benchmark is described in the report (§7.4).
8. *Can it hallucinate?* Safeguards: quote-verified visitor facts, server-validated citations, claim-honesty checks, no write tool; not provably zero — semantic entailment is not guaranteed.
9. *Is it production-ready?* No: local deployment, small evaluations, known failing legacy tests, session token trade-off.
10. *How many attractions?* 1,320,273 catalog records from 3 OSM countries + Wikivoyage; unique real-world attractions were not established.
11. *Cost?* ≈ USD 0.007–0.014 per assistant turn (estimates from reported tokens, not invoices), ≈ USD 0.011 per visitor-info request.
12. *How does memory differ from fine-tuning?* No model weights change; only per-user interest weights are re-estimated from ratings, can be reset, isolated per account.

## 9. Claims NOT to make
* "Production ready", "fully validated", or "accuracy X %" for the assistant, RAG or planner.
* That 1,320,273 are unique attractions, or that every attraction has verified hours/prices/accessibility.
* That personalization improves user satisfaction (only rank behaviour was shown).
* That the RAG is statistically evaluated (single AI reviewer, small live pilot) or that hybrid retrieval beat dense.
* That objective scores are percentages, or that travel times are live routing.
* That the agent is "multi-agent", or that Codex/Claude Code are part of the runtime.
* That the memory "trains a neural network".
* That the refresh-session fix (Stage 6.27) was accepted by the owner (not yet observed) or that rating lifecycle was verified against the real database after Stage 6.26.
* Anything about the Foursquare experiments without their own source.

## 10. Corrections required for the existing six slides
The six slides were not in the repository, so these are **verification items against the repository**; apply those that match what is written:
1. *Architecture slide:* use "modular monolith (React + FastAPI + Supabase + DuckDB/Parquet)"; one LLM agent loop, 9 registered tools / 8 model-visible (older material says 5, 7 or 8 tools); distinguish runtime from development tools (Codex/Claude Code are development only).
2. *Data slide:* GeoNames = 34,210 places / 244 country codes (`cities15000`); Wikivoyage = 34,821 non-redirect articles, 445,316 listings, 561,866 section records; OSM = Thailand, Italy and Spain only; catalog = 1,320,273 **records** (not "attractions"); mention 166,315 accommodation records are excluded from recommendations.
3. *Cleaning slide:* OSM: ways/relations resolved to coordinates (Thailand 99.99 %), duplicates analysed not auto-merged; Wikivoyage: 340,464 → 340,400 retained descriptions, 104,161 sections empty after normalization (content captured as listings); GeoNames: no duplicate ids.
4. *Motivation/related work:* do not cite sources I could not verify; the Foursquare work needs its own slide-level source.
5. *Solution slide:* RAG is opt-in and "pilot", memory is "rating-based statistical learning", planner is "Greedy + CP-SAT hybrid with independent validation".
6. Replace any "Opening hours checked" style claim by "unknown stays unknown" (Stage 6.26 removed the claim from the sign-in page).

## 11. Missing or insufficient evidence
* Original Foursquare/neural recommender experiments: no artifacts here.
* No final consolidated assistant benchmark for the final code; 6.24–6.27 behaviour verified by scripted tests and owner observation only.
* Recommendation and RAG labels are AI-assisted; no human holdout; no real-user data; no inter-annotator agreement for RAG; original review records for κ 0.817 not in the repo.
* Latency/cost benchmarks are incidental (30 trace turns), not controlled.
* Slides 1–6 content not available for checking; Stage 6.6D-1 human-review closeout and Stage 6.6A–C intermediate reports were not re-summarised in depth.
* The live rating lifecycle after Stage 6.26 and the 6.27 refresh fix are not accepted/verified by the owner; local integration tests were not re-run after Stage 6.25.

## 12. Recommended offline evaluations (free, read-only, no network)
1. Re-run the existing planning benchmark (`python -m backend.planning.evaluation --suite performance --output <scratch path>`; always pass `--output` so the stored artifacts in `evaluation/planning/results/` are not overwritten) to refresh runtimes on the presentation machine (deterministic, no network; the hybrid artifact comes from the Stage 6.5C script).
2. Re-run `tests/test_planning_hybrid.py`, `tests/test_stage_626.py` and the Vitest suite once on the demo machine to show current pass counts (cite as "re-run on date").
3. Recompute recommendation quality from `relevance_annotations.csv` with the existing script to confirm `quality.json`.
4. Rehearse the demo with `start-demo.ps1 -NoLive`.

## 13. Proposed paid or live evaluations (need explicit owner authorization — not executed)
1. **Final assistant benchmark** (≈ 60 prompts × he/en/ru, rubric in report §7.4): estimated ≈ USD 0.5–1.0 at observed per-turn cost; produces tool-selection accuracy, groundedness, proposal honesty, with confidence intervals.
2. **RAG human holdout:** 30–40 new questions, 2 human raters, strategy comparison dense vs hybrid; query-embedding cost negligible (the 6.23C request of 4,248 tokens cost USD 0.000085) plus generation for answer-quality scoring.
3. **Visitor-information audit:** 10–15 attractions × 4 fields against official pages, paid refresh ≈ USD 0.025 per attraction (≈ USD 0.4); report verified/unknown/incorrect.
4. **Small user study** (10–20 participants) for personalization and plan acceptance: no API cost, ethics/consent required.

## 14. Final evidence-based readiness assessment for the academic demonstration
* **Ready** to present methodology, architecture, data pipeline, recommendation and memory behaviour, route-optimization experiments (strongest, artifact-backed) and the RAG redesign story including the failed first attempt.
* **Ready with caveats** for a live demo: free flows are robust; paid assistant flows were owner-observed in Stage 6.26 but not re-run after 6.27; rehearse the refresh behaviour (6.27 acceptance pending), avoid cold-start RAG and blocked-operator refreshes.
* **Not ready to claim:** statistical accuracy of the assistant or RAG, user satisfaction, production readiness.
* **Single most valuable gap to close before presenting:** bring the original Foursquare/neural recommender results (or drop the claim), and decide whether to authorise the low-cost final assistant benchmark.
