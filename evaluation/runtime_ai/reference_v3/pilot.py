"""Read-only predecessor replay, immutable bindings and cumulative planning."""

from contextlib import closing
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import sqlite3

from evaluation.chunking_readiness.compatibility import HERE as TOKENIZER_DIR
from evaluation.chunking_readiness.embedding_r3.adapters import HostedCounter
from evaluation.evidence_validation import adjudication as a, routing as route
from evaluation.geographic_hybrid import __main__ as g
from .. import __main__ as v1, interpretation_v2, recovery, successor as v2
from ..provider import Provider, ProviderError, RATES, check, encoded, strict_json
from ..service import retrieve
from . import assessment

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts_v1"
VERSION = "travelmind.runtime-ai-pilot/3"
MANIFEST = OUT / "pilot_manifest_v3.json"
PREVIOUS = dict(plan="688f49b14bd2f85618b5047cd3c8351aab8e7ac63578426fb095639090b428df",
                approval="b1c35ba0b065d0bfe904856caac9536373c283f2ca3f9deec7b7fc21e08f404d",
                ledger="461aa4c94862d2800fb450ea148432f76ce80d34f50c2437b49eeb47a25fa618")
REJECTED = {
    "responses/input_tokens": ("ed869647c5a7c101679c96eb6aabc3c794394b257abd7eb91bac5463d9a01f2c",
                               "6f8d2541c622379f873343dd1a41d096b198c615edbf970ed8c7413342c7f6be"),
    "responses": ("cf3d0d669c25e4b36418c83450584678525a3391c2fb43d70358e22e17e4f8d3",
                  "25286c37097e4cf051fc04d5b29129bde5a04ad13a93fd107a8124f90c86dded")}
FILE_NAMES = ("preservation.json", "budget.json", "payload_preflight.json")


def predecessor(original_rows):
    approval = recovery.APPROVAL.with_name("owner_runtime_ai_successor_v2_approval.json")
    paths = dict(plan=v2.OUT / "pilot_manifest_v2.json", approval=approval,
                 ledger=v2.state_paths(v2.STATE)[0])
    check({key: a.digest(path) for key,path in paths.items()} == PREVIOUS, "v2_execution_fingerprint_changed")
    marker = v2.state_paths(v2.STATE)[1]
    check(a.review.read(marker)==dict(successor_sha256=PREVIOUS["plan"],source_ledger_sha256=recovery.LEDGER_PIN),
          "v2_initialization_marker_differs")
    with closing(sqlite3.connect(paths["ledger"].resolve().as_uri()+"?mode=ro",uri=True)) as db:
        check(db.execute("select pin from run").fetchall()==[(PREVIOUS["plan"],)]
              and db.execute("select plan,ledger from origin").fetchall()==[(recovery.PLAN_PIN,recovery.LEDGER_PIN)]
              and not db.execute("select id from cases").fetchall(), "v2_journal_state_changed")
        steps = db.execute("select case_id,phase,endpoint,key from step order by endpoint").fetchall()
        check(steps==[(recovery.CASE,"assessment",endpoint,key) for endpoint,(key,_) in sorted(REJECTED.items())],
              "v2_rejected_step_binding_changed")
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("select * from attempt order by rowid")]
    check(len(rows)==4 and rows[:2]==original_rows, "v2_inherited_attempts_changed")
    for row in rows[2:]:
        check(REJECTED.get(row["endpoint"])==(row["key"],recovery.hash_text(row["result"]))
              and row["n"]==1 and row["state"]=="complete", "v2_rejected_receipt_changed")
    return rows


def attempt_cap(case):
    return 1 if case==recovery.CASE else 2


def budget(plan, rows):
    limits, existing = plan["limits"], v2.reserved(rows)
    stages = v2.operations(plan)
    requests = sum(2*attempt_cap(case)*len(steps) for case,steps in stages.items())
    output = sum(attempt_cap(case)*(900 if phase=="interpretation" else 3000)
                 for case,steps in stages.items() for phase in steps)
    projected = dict(requests=requests,input_tokens=8192*requests,output_tokens=output,
        nanodollars=8192*requests*RATES["responses"][0]+output*RATES["responses"][1],embedding_requests=0)
    remaining = {key:limits[key]-existing[key] for key in v2.COLUMNS}
    spare = {key:remaining[key]-projected[key] for key in v2.COLUMNS}
    return dict(existing=existing, headroom=remaining, maximum_remaining_work=projected,
                spare_after_worst_case=spare,cumulative_limits=limits,fits=min(spare.values())>=0)


def current_topics(intent):
    return {"D09":("opening_hours",), "D10":("transport_conditions","weather")}.get(intent, ())


def retrieval(engine, plan, query, vector):
    if plan.query.clarification_reason or plan.query.temporal_intent=="uncertain":
        return dict(schema="travelmind.local-retrieval/1",context=plan.context,evidence=[])
    engine.scope(plan.context)

    def cached(text):
        check(text==query.original,"cached_query_scope_differs")
        return query.vector_key,vector

    return retrieve(engine,plan,cached)


def evidence(local, query):
    admitted = [route.project(row,query,{}) for row in local["evidence"]]
    check(len({item.evidence_id for item in admitted})==len(admitted),"duplicate_evidence_identity")
    return tuple(item for item in admitted if item.deterministic_geography!="incompatible")


def capture(plan, local):
    """Capture both exact request bodies without transport or usage reservations."""
    payloads = {}

    def offline(case, endpoint, payload, cap, out=0):
        payloads[endpoint] = payload
        if endpoint=="responses/input_tokens":
            return {"input_tokens":1}
        raise ProviderError("offline_capture_complete")

    try:
        route.assess_local(plan.query,local,assessment.Assessor(Provider(offline,recovery.CASE),plan))
    except ProviderError as error:
        if str(error)!="offline_capture_complete":
            raise
    check(len(payloads)==2, "offline_payload_capture_incomplete")
    return payloads


def replay_rejected(engine, registry, query, vector, restored, rows):
    historical = {r["key"]:r for r in rows[2:]}
    used = []

    def offline(case, endpoint, payload, cap, out=0):
        key = recovery.hash_text(encoded([case,endpoint,payload]))
        row = historical.get(key)
        check(row and (row["endpoint"],row["input"],row["output"])==(endpoint,cap,out),
              "rejected_payload_does_not_match_receipt")
        used.append(key)
        return strict_json(row["result"])

    try:
        v2.run_case(engine,registry,None,Provider(offline,recovery.CASE),query,vector,(),restored)
    except ProviderError as error:
        check(str(error)=="unsupported_assessment_citation" and len(used)==2,
              "historical_assessment_rejection_changed")
    else:
        raise ProviderError("historical_rejected_assessment_now_accepted")
    return used


@lru_cache(maxsize=1)
def proxy_counter():
    return HostedCounter(TOKENIZER_DIR/"cl100k_base.tiktoken")


def payload_profile(payload):
    content = encoded(payload)
    proxy = proxy_counter().count(content)
    return dict(bytes=len(content.encode()), cl100k_proxy_tokens=proxy,
                payload_sha256=recovery.hash_text(content))


def verify_local_payload(payload):
    measured = payload_profile(payload)
    # The API count is authoritative and the existing Provider enforces <=8128 before generation.
    check(measured["cl100k_proxy_tokens"]<=7400, "local_reference_payload_exceeds_preflight_cap")
    return measured


def oracle_profiles(engine, queries, vectors):
    profiles = {}
    for pair in v1.SAMPLE[1:]:
        intent,language = pair
        q = queries[pair]
        english = queries[intent,"en"].original
        context = g.oracle(engine,intent,english)
        topics = current_topics(intent)
        query = route.UnderstoodQuery(q.original,language,canonical_english=english,
            transformation_origin="oracle_paired_english",current_topics=topics,
            temporal_intent="current" if topics else "durable",
            destination_ids=tuple((t.scope,t.identifier) for t in context.targets))
        plan = interpretation_v2.RuntimePlan(query,context,(english,))
        local = retrieval(engine,plan,q,vectors[pair])
        profiles["/".join(pair)] = {ep:verify_local_payload(p) for ep,p in capture(plan,local).items()}
    return profiles


def usage(rows):
    generations = [strict_json(row["result"])["usage"] for row in rows if row["endpoint"]=="responses"]
    counts = [strict_json(row["result"])["input_tokens"] for row in rows if row["endpoint"]=="responses/input_tokens"]
    actual_in, actual_out = (sum(r[metric] for r in generations) for metric in ("input_tokens","output_tokens"))
    return dict(completed_requests=len(rows),completed_cases=0,failed=0,ambiguous=0,outstanding=0,
        generation_input=actual_in,generation_output=actual_out,summed_count_observations=sum(counts),
        known_generation_nanodollars=actual_in*RATES["responses"][0]+actual_out*RATES["responses"][1])


def assemble(plan, pins, rows, engine, registry, restored, queries, vectors):
    pair = tuple(recovery.CASE.split("/"))
    original = replay_rejected(engine,registry,queries[pair],vectors[pair],restored,rows)
    local = retrieval(engine,restored,queries[pair],vectors[pair])
    d01 = {endpoint: verify_local_payload(payload) for endpoint,payload in capture(restored,local).items()}
    preserving = dict(v1=pins,v2=PREVIOUS,v2_assessment_outcome="unsupported_assessment_citation",
        rejected_request_keys=original, copied_attempts=[
            {k:v for k,v in row.items() if k!="result"} | {"result_sha256":recovery.hash_text(row["result"])}
            for row in rows], actual_usage=usage(rows), historical_artifacts=plan["pins"],
        added_dispatches=0, added_reservations=0)
    accounting = budget(plan,rows)
    check(accounting["fits"], "v3_outstanding_work_exceeds_cumulative_limits")
    preflight = dict(d01_exact=d01, d01_spans=sum(len(assessment.partition(e)) for e in evidence(local,restored.query)),
        oracle_probe_samples=oracle_profiles(engine,queries,vectors),
        cl100k_proxy_limit=7400, provider_count_limit=8128, per_attempt_reservation=8192,
        measurements="Exact D01 serialized requests. Seven public development scope and paired-English "
                     "oracle probes use one component each. Actual live plans may differ; each "
                     "must pass the local proxy and provider count.",
        tokenizer_sha256=a.digest(TOKENIZER_DIR/"cl100k_base.tiktoken"))
    binding = dict(version=VERSION, v1=pins,v2=PREVIOUS,model=plan["model"],
        embedding_model_fingerprint=plan["embedding_model_fingerprint"],
        prices_nanodollars_per_token=plan["prices_nanodollars_per_token"],limits=plan["limits"],
        approved_public_inputs=plan["approved_public_inputs"],operations=v2.operations(plan),
        attempts_per_operation={case:attempt_cap(case) for case in v2.operations(plan)},
        policy=dict(assessment=assessment.VERSION, prompt=assessment.PROMPT_VERSION, spans=assessment.SPAN_POLICY,
            interpretation=interpretation_v2.VERSION,interpretation_prompt=interpretation_v2.PROMPT_VERSION,
            recovered_interpretation=a.digest(v2.OUT/"recovered_d01_en.json"),freshness="travelmind.claim-freshness/1"),
        query_vectors={"/".join(p):dict(key=queries[p].vector_key, sha256=sha256(vectors[p].tobytes()).hexdigest())
                       for p in v1.SAMPLE},
        implementation={p.name:a.digest(p) for p in sorted(HERE.glob("*.py"))})
    return binding,dict(zip(FILE_NAMES,(preserving,accounting,preflight)))


def bind(binding, files, prepare=False):
    if prepare and not MANIFEST.exists():
        OUT.mkdir(exist_ok=True)
        for name,value in files.items():
            a.freeze(OUT/name,value)
        a.freeze(MANIFEST,binding | {"files":{name:a.digest(OUT/name) for name in FILE_NAMES}})
        a.freeze(OUT/"approval_template_v3.json",dict(owner_approved=False,plan_sha256=a.digest(MANIFEST),
                 verified_standard_terms=False,price_verified_on=None))
    check(MANIFEST.is_file() and all((OUT/n).is_file() and a.review.read(OUT/n)==v for n,v in files.items()),
          "v3_readiness_artifacts_missing_or_changed")
    check(a.review.read(MANIFEST)==binding | {"files":{name:a.digest(OUT/name) for name in FILE_NAMES}},
          "v3_manifest_binding_changed")
