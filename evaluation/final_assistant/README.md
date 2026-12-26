# Final assistant evaluation (frozen protocol and sanitized reports)

Included: the frozen dataset (v2, plus the superseded v1), the freeze manifest, the plan, scorers, analysis code, the sanitized report, the metrics JSON, the presentation summary and chart data.

**Not included:** raw per-scenario assistant messages (`FINAL_ASSISTANT_EVALUATION_RESULTS.jsonl`), raw transcripts and traces (`runs/`), preflight output, and the evaluation-account credentials file (never stored in the repository).

Notes:

* Judging is AI-assisted, not independent human review.
* `scoring.pre_d4_fix.py` is the scorer before the single disclosed post-run fix to rule D4; see the report for the sensitivity analysis (48/60 without the fix, 50/60 with it).
* `run.py` calls the paid OpenAI API and expects local Supabase, local data and RAG artifacts. Do not run it without your own key and budget approval. The synthetic account e-mails in `fixtures.py` and `judgements.py` use the reserved `.test` domain.
* Some report paths (`runs/...`, `FINAL_ASSISTANT_EVALUATION_RESULTS.jsonl`) point to the excluded files.
