"""Read-only interpretation replay. No transport or execution-state writers."""

from contextlib import closing
from pathlib import Path
import sqlite3

from .. import recovery, successor
from ..english_r1 import interpretation as r1
from ..english_r1.validation import __main__ as sealed
from ..english_runtime import runtime
from ..english_smoke.reporting.__main__ import load_results
from ..provider import Provider, ProviderError, check, encoded, strict_json
from ..reference_v3 import pilot
from ..robust_v4 import archive, execution, interpretation as v4
from ..robust_v4.__main__ import MANIFEST as V4_PLAN

a = sealed.a
REPO = recovery.APPROVAL.parent
R1_APPROVAL = REPO/"owner_english_r1_validation_approval.json"


def score_replay(interpret, legacy_response):
    try:
        plan = interpret()
    except ProviderError as error:
        replay = dict(outcome="rejected", predicate=str(error))
    else:
        replay = dict(outcome="bound", destination_ids=plan.query.destination_ids,
                      clarification=plan.query.clarification_reason, components=plan.components)
    return replay | dict(response_sha256=recovery.hash_text(encoded(legacy_response)))


def replay_smoke(rows, interpret):
    by_endpoint = {r["endpoint"]: r for r in rows if r["phase"]=="interpretation"}
    replayed = []

    def send(_, endpoint, payload, input_cap, output_cap=0):
        row = by_endpoint[endpoint]
        check(row["payload"]==payload and row["receipt"]["status"]=="accounted" and
              row["reserved"]["input"]==input_cap and row["reserved"]["output"]==output_cap,
              "archived_smoke_interpretation_request_changed")
        replayed.append(endpoint)
        return row["response"]

    response = by_endpoint["responses"]["response"]
    result = score_replay(lambda:interpret(Provider(send,"offline",output_limits=(900,900))),response)
    check(replayed==["responses/input_tokens","responses"],"archived_smoke_steps_changed")
    return result, strict_json(response["output"][0]["content"][0]["text"])


def r1_closeout(registry, catalog):
    manifest, _, _ = sealed.prepare_manifest()
    check(a.review.read(sealed.MANIFEST)==manifest,"r1_manifest_changed")
    names = dict(manifest=sealed.MANIFEST, approval=R1_APPROVAL,
                 journal=sealed.STATE/"smoke.sqlite", marker=sealed.STATE/"initialized.json")
    pins = {name:a.digest(path) for name,path in names.items()}
    day = a.review.read(R1_APPROVAL)["pricing_verified_on"]
    sealed.smoke.approve(R1_APPROVAL,pins["manifest"],today=day)
    binding = dict(manifest_sha256=pins["manifest"],approval_sha256=pins["approval"])
    entries = []
    with closing(sealed.journal.checked_open(sealed.STATE,binding,readonly=True)) as db:
        db.execute("begin")
        closeout = sealed.results(db,manifest)
        check(closeout["terminal_cases"]==3 and not closeout["needs_reconciliation"],"r1_closeout_not_complete")
        for case,receipt in zip(manifest["cases"],closeout["cases"],strict=True):
            question = case["question"]
            rows = [dict(phase=phase,endpoint=endpoint,payload=strict_json(payload),response=strict_json(response),
                         receipt=strict_json(raw),reserved=strict_json(caps))
                    for phase,endpoint,payload,response,raw,caps in db.execute(
                        "select phase,endpoint,payload,reply,receipt,caps from dispatches where case_id=?",
                        (case["id"],))]
            result, raw = replay_smoke(rows,lambda p:r1.understand(p,question,registry,catalog,
                required_current=tuple(case.get("required_current",()))))
            source = r1.Source(question)
            flat = r1.Flat.model_validate(raw)
            ranges = {field:[dict(first=ref.first,last=ref.last,exact=source.bind(ref).text)
                             for ref in getattr(flat,field)]
                      for field in ("places","qualifiers","entities","constraints","exclusions","neighborhoods")}
            known = runtime.Registry(registry,catalog)
            qualifier_roles = {source.bind(ref).text:r1.roles(known,source.bind(ref).text,("country","region"))
                               for ref in flat.qualifiers}
            entry = dict(case=case["id"],question=question,terminal_receipt_sha256=receipt["receipt_sha256"],
                terminal_outcome=receipt["result"]["answer"]["outcome"],
                message=receipt["result"]["answer"]["english_text"],fault_reached=receipt["result"]["trace"]["fault_injection_reached"],
                exact_ranges=ranges,raw_interpretation=raw,qualifier_roles=qualifier_roles,replay=result,
                timing=receipt["result"]["trace"]["operation_timings"],
                request_payloads_sha256=[r["receipt"]["payload_sha256"] for r in rows])
            # Diagnose a masked predicate without treating the altered diagnostic as historical output.
            if flat.scope_mode=="global" and flat.places:
                reduced = flat.model_copy(update={"qualifiers":[]})
                entry["diagnostic_without_qualifiers"] = score_replay(
                    lambda:r1.bind(reduced, source, registry, catalog), raw)["predicate"]
            entries.append(entry)
    check(pins=={name:a.digest(path) for name,path in names.items()},"r1_readonly_pins_changed")
    return dict(version="travelmind.english-r1-closeout/1",integrity=pins,interpretations=entries,
        **{k:v for k,v in closeout.items() if k!="cases"})


def prior_interpretations(registry, catalog):
    plan, _, v1 = recovery.original_inputs()
    queries, vectors = sealed.g.development_inputs()
    q = queries["D01","en"].original
    recovered, _ = recovery.make_recovery("D01/en",q,plan,v1,registry)
    v2 = pilot.predecessor(v1)  # v2 added assessment only, with v1 interpretation inherited.
    v3, history = archive.open_history(plan,v2,queries,vectors)
    rejected, keys = archive.archived_provider(v3,archive.FAILED,"interpretation")
    from .. import interpretation_v2
    case = queries[tuple(archive.FAILED.split("/"))].original
    by_key = {row["key"]:strict_json(row["result"]) for row in v3}
    v3_response = by_key[archive.STEPS[archive.FAILED,"interpretation","responses"][0]]
    v3_replay = score_replay(lambda:interpretation_v2.understand(rejected,case,registry),v3_response)
    check(len(keys)==2 and v3_replay["predicate"]=="unbound_query_interpretation_v2","v3_replay_changed")

    db_path,marker = execution.paths(successor.STATE)
    files = dict(plan=V4_PLAN,journal=db_path,marker=marker,
                 approval=REPO/"owner_runtime_ai_successor_v4_approval.json")
    pins = {name:a.digest(path) for name,path in files.items()}
    check(pins==a.review.read(recovery.ROOT/"final_closeout_v1/preservation.json")["v4"],
          "v4_final_pins_changed")
    replays = []
    with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        execution.verify(db,pins["plan"],v3,execution.archived_cases(history),execution.operations(),plan["limits"])
        for case in execution.operations():
            if case in execution.HISTORICAL:
                continue
            rows = dict(db.execute("select key,result from attempt where state='complete' and key in "
                "(select key from step where case_id=? and phase='interpretation')",(case,)))

            def send(case_id, endpoint, payload, *_):
                key = recovery.hash_text(encoded([case_id,endpoint,payload]))
                check(key in rows,"v4_archived_request_changed")
                return strict_json(rows[key])

            q = queries[tuple(case.split("/"))].original
            _, response = execution.completed(db,case,"interpretation")
            replay = score_replay(lambda:v4.understand(Provider(send,case),q,registry,
                required_current=pilot.current_topics(case.split("/")[0])),response)
            final = strict_json(db.execute("select result from cases where id=?",(case,)).fetchone()[0])
            check((replay["outcome"]=="rejected")== (final["interpretation"]=="rejected") and
                  (replay["outcome"]!="rejected" or replay["predicate"]==final["decision"]["diagnostic"]),
                  "v4_replay_differs_from_terminal_receipt")
            replays.append(dict(case=case,**replay))
    smoke = load_results(REPO/"owner_english_smoke_approval.json")
    smoke_replays = []
    for c in smoke["cases"]:
        question = c["result"]["question"]
        case = c["case_id"]
        replay, _ = replay_smoke(c["dispatches"],lambda p:runtime.understand(p,question,registry,catalog,
            required_current=("opening_hours",) if case=="C" else ()))
        smoke_replays.append(dict(case=case,**replay))
    return dict(v1=dict(case="D01/en",originally_rejected=recovered["raw_model_outcome"],
                      response_sha256=recovery.REQUESTS["responses"][1],derived_historical_recovery_verified=True),
        v2=dict(new_interpretations=0,inherited_v1_verified=True),
        v3=dict(case=archive.FAILED,**v3_replay),v4=replays,original_smoke=smoke_replays,
        final_v4_pins=pins,original_smoke_pins=smoke["integrity"])


def snapshot():
    with sealed.g.exact.Store() as reader, sealed.g.lexical.Retrieval(reader) as adapter:
        registry = v4.Registry(sealed.g.Hybrid(adapter).geography)
        catalog = sealed.Catalog()
        return dict(r1=r1_closeout(registry,catalog),prior_replays=prior_interpretations(registry,catalog),
                    provider_dispatches=0,independent_cohort_selected=False)


if __name__=="__main__":
    print(encoded(snapshot()))
