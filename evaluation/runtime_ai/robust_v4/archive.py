"""Read-only replay of the accepted live-pilot history."""

from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import sqlite3

from evaluation.evidence_validation import adjudication as a, routing as route
from .. import __main__ as v1, interpretation_v2 as old, recovery, successor
from ..provider import Provider, ProviderError, check, encoded, strict_json
from ..reference_v3 import assessment, execution as v3, pilot
from ..service import response
from . import interpretation

FAILED = "D02/he"
PINS = {
    "plan":"cc6c473f793cf9ec2f918993bed692099d3aba8bf8312a84416422deecc3e303",
    "approval":"612b33e58508c5bbd8b758863afd0c2a8343ef68f0688bc7916828a2c1f6d578",
    "ledger":"7ae139fcb436e1641e1389d8eba500d85b5972a5f226a03cc88a3dedc0b856ac",
    "marker":"136dea244d53a58f99813eb61a1d0a0b3fb238000038afb9c963056fc71d4fbe",
}
STEPS = {
    (recovery.CASE,"assessment","responses/input_tokens"):(
        "7fd6ea6fae91afb877f7ac8229360a804cb35cfc5a816df2c570bb4c9d64491e",
        "061eea9872c31f6d5b87fa88c71e0da89129aa246cc8ab544e85e5a3d2d495e2"),
    (recovery.CASE,"assessment","responses"):(
        "5dce9940a65e76f59cc3abb708ff4ba89d2f0209545714bc9d43307dcfe3674f",
        "b8611c4c7a789293e5390fca31d4347dc9f3233a726355aa6d1e1c96d4e386ca"),
    (FAILED,"interpretation","responses/input_tokens"):(
        "d88effc44226b6ebbbcfc86e036586debf18e2914d03e2bd885fae1903443343",
        "f5cd2c5282a59ebf1b93883d81c4fa4d287d1d673cbb8147912b148aa92fea26"),
    (FAILED,"interpretation","responses"):(
        "5457ee69cb18ee2b00bb0aa11df45fe13cb0b616f7028ab9948894a0ca1ebd96",
        "b2435d3870a79a91751777a3a8a6d7fd8a409a426dad2448361186ba8809026d"),
}
D01_CASE_PIN = "4365774b41cc62aa5ea9fb4ceb79ecb12de36cc8904b9441c14e4d0c5ca49407"


def open_history(original, inherited, queries, vectors):
    ledger,marker = v3.paths(successor.STATE)
    paths = dict(plan=pilot.MANIFEST,ledger=ledger,marker=marker,
                 approval=recovery.APPROVAL.with_name("owner_runtime_ai_successor_v3_approval.json"))
    check({k:a.digest(p) for k,p in paths.items()}==PINS,"archived_v3_binding_changed")
    plan = a.review.read(pilot.MANIFEST)
    check(plan["version"]==pilot.VERSION and plan["limits"]==original["limits"] and
          plan["operations"]==successor.operations(original) and
          plan["approved_public_inputs"]==original["approved_public_inputs"] and
          a.review.read(marker)==v3.lineage(PINS["plan"]) and
          {p.name:a.digest(p) for p in sorted(pilot.HERE.glob("*.py"))}==plan["implementation"] and
          {name:a.digest(pilot.OUT/name) for name in pilot.FILE_NAMES}==plan["files"],
          "archived_v3_artifact_changed")
    bindings = {"/".join(p):dict(key=queries[p].vector_key,sha256=sha256(vectors[p].tobytes()).hexdigest())
                for p in v1.SAMPLE}
    check(bindings==plan["query_vectors"] and all(
          recovery.hash_text(queries[p["intent"],p["language"]].original)==p["query_sha256"]
          for p in plan["approved_public_inputs"]),"archived_v3_input_changed")
    with closing(sqlite3.connect(ledger.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        v3.verify_journal(db,PINS["plan"],inherited,plan["operations"],plan["limits"])
        steps = db.execute("select case_id,phase,endpoint,key from step").fetchall()
        complete = dict(db.execute("select id,result from cases"))
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("select * from attempt order by rowid")]
    check(len(rows)==8 and rows[:4]==inherited and len(steps)==len(STEPS) and all(
          (case,phase,endpoint) in STEPS and key==STEPS[case,phase,endpoint][0]
          for case,phase,endpoint,key in steps),"archived_v3_attempt_set_changed")
    index = {r["key"]:r for r in rows[4:]}
    check(all(key in index and index[key]["state"]=="complete" and recovery.hash_text(index[key]["result"])==digest
              for key,digest in STEPS.values()) and set(complete)=={recovery.CASE}
          and recovery.hash_text(complete[recovery.CASE])==D01_CASE_PIN,"archived_v3_response_changed")
    return rows,complete


def archived_provider(rows, case, phase):
    stored = {row["key"]:row for row in rows}
    keys = []

    def replay(actual_case,endpoint,payload,cap,out=0):
        key = recovery.hash_text(encoded([actual_case,endpoint,payload]))
        check(actual_case==case and (case,phase,endpoint) in STEPS and
              key==STEPS[case,phase,endpoint][0],"archived_payload_mismatch")
        row = stored[key]
        check((row["endpoint"],row["input"],row["output"])==(endpoint,cap,out),
              "archived_reservation_mismatch")
        keys.append(key)
        return strict_json(row["result"])

    return Provider(replay,case),keys


def failed_interpretation(rows, query, registry):
    provider,keys = archived_provider(rows,FAILED,"interpretation")
    try:
        old.understand(provider,query.original,registry)
    except ProviderError as error:
        check(str(error)=="unbound_query_interpretation_v2" and len(keys)==2,
              "archived_interpretation_rejection_changed")
    else:
        raise ProviderError("archived_interpretation_incorrectly_accepted")
    parsed = response(provider,old.InterpretationV2,old.PROMPT,{"original":query.original})
    source = query.original
    issues = []
    for field in ("constraints","exclusions","neighborhoods"):
        for value in getattr(parsed,field):
            admitted = value in source if field!="neighborhoods" else bool(old.spans(source,value))
            if not admitted:
                issues.append(dict(field=field,value=value,expected="bound original-language span"))
    for mention in parsed.mentions:
        if not old.spans(mention.span,mention.lookup_span):
            issues.append(dict(field="lookup_span",value=mention.lookup_span,
                expected="standalone lookup inside mention",reason="attached Hebrew prefix"))
        if mention.country_name_span and not old.spans(mention.span,mention.country_name_span):
            issues.append(dict(field="country_name_span",value=mention.country_name_span,
                expected="standalone country qualifier inside mention",reason="attached Hebrew prefixes"))
        if mention.country_name_span and not registry.resolve(mention.country_name_span,"country").targets:
            issues.append(dict(field="country_name_span",value=mention.country_name_span,
                expected="an accepted country name",reason="Granada names the city in the original context"))
    if parsed.destination_independent and parsed.mentions:
        issues.append(dict(field="destination_independent",value=True,expected=False,
                           reason="explicit location and neighborhood constraints"))
    check(len(issues)==7,"archived_interpretation_diagnosis_changed")
    # Probe role and attached-prefix handling as a diagnostic. This produces no recovered plan.
    original_units = interpretation.Source(source)
    registry_probes = []
    for alias,scope in (("T003","district"),("T004","settlement"),("T004","country")):
        bound = original_units.bind(interpretation.Ref(first=alias,last=alias))
        lookup,resolution = interpretation.resolve(registry,bound,scope)
        registry_probes.append(dict(scope=scope,source=asdict(bound),lookup=lookup,
                                    resolution=asdict(resolution)))
    key,digest = STEPS[FAILED,"interpretation","responses"]
    return dict(case=FAILED,phase="interpretation",question=source,response=parsed.model_dump(),violations=issues,
        count_request_key=keys[0], generation_request_key=key, response_sha256=digest,registry_probes=registry_probes,
        validator_error="unbound_query_interpretation_v2",decision="retain_rejection_no_dispatch")


def audit_d01(rows, raw, engine, query, vector, recovered):
    # Assessment-only fixture replay for audit. Does not run or update a live case.
    provider,keys = archived_provider(rows,recovery.CASE,"assessment")
    local = pilot.retrieval(engine,recovered,query,vector)
    admitted = pilot.evidence(local,recovered.query)
    assessor = assessment.Assessor(provider,recovered)
    decision = route.assess_local(recovered.query,local,assessor)
    archived = strict_json(raw)
    check(len(keys)==2 and encoded(decision)==encoded(archived["decision"])
          and encoded(assessor.details)==encoded(archived["claim_assessment"]),
          "archived_d01_assessment_receipt_differs")
    response_key,_ = STEPS[recovery.CASE,"assessment","responses"]
    envelope = strict_json(next(r["result"] for r in rows if r["key"]==response_key))
    selected = strict_json(envelope["output"][0]["content"][0]["text"])
    return dict(case=recovery.CASE,question=query.original,case_sha256=D01_CASE_PIN,receipt=archived["assessment_receipt"],
                components=assessment.components(recovered),route=decision["route"],reasons=decision["reasons"],
                evidence=[dict(evidence_id=e.evidence_id,chunk_id=e.chunk_id,title=e.title,revision=e.revision,
                               url=e.url,passage=e.passage) for e in admitted],
                model_selected_references=selected,verdicts=decision["verdicts"],assessment=assessor.details)
