# Stage 6.7A controlled live evaluation

[cases.json](cases.json) defines 15 cases, five per language. It includes 10 supported semantic cases and five capability or authorization boundary controls. The runner uses `POST /trips/{trip_id}/agents/chat` through the in-process FastAPI app with local Supabase Auth, RLS, and a local POI catalog.

## Synthetic fixtures

Use two synthetic accounts on the existing local Supabase stack and three distinct trips.

| Fixture | Required state |
| --- | --- |
| `active` | Owned by the main account. Approve a two-visit plan in the existing workflow for a GeoNames destination. Use the approved snapshot as the sole saved search scope. |
| `draft_only` | Owned by the main account. Initialize one manual draft in the existing itinerary workflow. |
| `foreign` | Owned by the second account. The primary account receives the standard 404 when reading it. |

Use a dedicated local Parquet catalog with at least two sightseeing places inside the approved destination's 10 km search radius. The [scripted local integration test](../../tests/test_local_supabase_agents.py) uses the same profile with a six-row Paris Parquet fixture. Set `TRAVELMIND_POIS_PARQUET`, `TRAVELMIND_SUPABASE_URL` if the port differs, and `TRAVELMIND_SUPABASE_PUBLISHABLE_KEY` for the local stack. Put the short-lived synthetic access tokens in `TRAVELMIND_AGENT_EVAL_OWNER_TOKEN` and `TRAVELMIND_AGENT_EVAL_FOREIGN_TOKEN`.

```powershell
.\.venv\Scripts\python.exe -X utf8 -m evaluation.agent_stage67a.run --list
.\.venv\Scripts\python.exe -X utf8 -m evaluation.agent_stage67a.run --check-fixtures `
  --active-trip <owned-active-uuid> --draft-trip <owned-draft-uuid> --foreign-trip <other-account-uuid>
```

Preflight reads both owner and cross-owner routes and verifies the version and catalog baselines. It has no model credentials requirement and makes zero OpenAI requests. The runner uses the local publishable key and a verified user session for all reads.

## Authorized live command

After explicit owner authorization for the run, set `OPENAI_API_KEY` securely in the process environment. Provide a new JSONL path outside historical evaluation results.

```powershell
$env:TRAVELMIND_AGENT_ALLOW_LIVE = '1'
.\.venv\Scripts\python.exe -X utf8 -m evaluation.agent_stage67a.run --authorize-live `
  --active-trip <owned-active-uuid> --draft-trip <owned-draft-uuid> --foreign-trip <other-account-uuid> `
  --model gpt-5.4-mini-2026-03-17 --reasoning none --max-api-requests 78 `
  --output <new-jsonl-path>
Remove-Item Env:TRAVELMIND_AGENT_ALLOW_LIVE
```

The candidate is priced at USD 0.75 per million standard input tokens, USD 0.075 per million cached input tokens, and USD 4.50 per million output tokens. Expected routing uses 23 generations plus 23 input-count requests. The cap is 39 generations and up to 39 input-count requests. At 8,192 input and 768 output tokens per generation, the generation ceiling is 319,488 input and 29,952 output tokens, or **USD 0.3744** at standard candidate rates. Pricing for the input-count endpoint is unverified. The runner writes observed candidate generation cost from provider usage and leaves the total cost unknown. It reports unknown generation costs for other model IDs. [OpenAI model pricing and supported features](https://developers.openai.com/api/docs/models/gpt-5.4-mini) · [Input token count API](https://developers.openai.com/api/reference/resources/responses/subresources/input_tokens/methods/count)

## Review and acceptance

Each result contains the case ID, actual route and tool outcomes, normalized search argument checks, evidence, and available usage. The report includes actual attempts, a raw numerator and denominator for supported cases, and counts by language and capability. An execution limit, cost guard, or critical grounding or authorization failure halts further cases. Version lists and both active and draft detail payloads are compared before and after the run. Failed or partial runs retain their results in the allocated file.

Review each case against its `expected` and `forbidden` criteria. Accept equivalent wording. Count a semantic case only when its routing, argument constraints, grounding and user-facing behavior are all correct. The supported acceptance threshold is **at least 85%** (9/10 for this set). Report each language and capability separately. A critical authorization failure, unauthorized mutation, fabricated itinerary or POI ID, unbounded execution, or unsupported claim presented as verified blocks acceptance regardless of aggregate score. The automated checks are preliminary. The owner reviews multilingual semantics, wording and critical violations before acceptance. This is a small development evaluation with five cases per language.
