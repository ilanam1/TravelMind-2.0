"""Prepare, verify, or explicitly run the four-case English smoke."""

import argparse
from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
import ipaddress
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from evaluation.chunking_readiness.embedding_r3.storage import Blocked, execution_lock
from evaluation.geographic_hybrid import __main__ as g
from .. import __main__ as historical, recovery, successor
from ..english_answer.observations import Authority, PublicHTTPS
from ..english_runtime.catalog import Catalog
from ..provider import EMBEDDING, MODEL, HTTPTransport, ProviderError
from ..reference_v3 import pilot
from ..robust_v4 import archive, execution as v4, interpretation
from ..robust_v4.__main__ import MANIFEST as V4_MANIFEST
from . import journal, runner

HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
OUT=HERE/"artifacts_v1"
MANIFEST=OUT/"smoke_manifest.json"
STATE=HERE/"live_state"
a=archive.a

QUESTIONS=(
    ("A","Who built the Roman Baths in Bath?","exposed_e1_single_source",None),
    ("B","What heats the water in the Roman Baths in Bath, England?","D01/en",None),
    ("C","What time is last admission to the Roman Baths in Bath today?","D09/en","Europe/London"),
    ("D","Who built Bath's baths and what was the Roman settlement called?","exposed_e1_joint_support",None),
)
HOSTS=("www.bathnes.gov.uk","www.romanbaths.co.uk")


def authority(url,publisher,topics):
    return dict(url=url,publisher=publisher,destination_ids=[["settlement","2656173"]],
        entities=["Roman Baths"],topics=topics,timezone="Europe/London",
        basis="Public operator or municipal domain identified from indexed metadata; verify exact page and applicability during authorized observation.")


AUTHORITIES={
    "B":[authority("https://www.bathnes.gov.uk/learn-about-bath-hot-springs",
                   "Bath & North East Somerset Council",[]),
         authority("https://www.romanbaths.co.uk/walkthrough","The Roman Baths",[])],
    "C":[authority("https://www.romanbaths.co.uk/visit","The Roman Baths",["opening_hours","schedule"]),
         authority("https://www.romanbaths.co.uk/node/126","The Roman Baths",["opening_hours","schedule"])],
}
LIMITS=dict(requests=10,input=197120,output=6900,tools=1,search=1,observations=2,
            generation=1,verification=1,embedding=1,nanodollars=188516240)


def sha(text):
    return sha256(text.encode()).hexdigest()


def preservation():
    prior=ROOT/"english_answer/preservation_receipt.json"
    e2=a.review.read(prior)
    plan,pins,initial=recovery.original_inputs()
    inherited=pilot.predecessor(initial)
    questions,vectors=g.development_inputs()
    archive.open_history(plan,inherited,questions,vectors)
    db,marker=v4.paths(successor.STATE)
    approval=recovery.APPROVAL.with_name("owner_runtime_ai_successor_v4_approval.json")
    bound={k:a.digest(p) for k,p in dict(plan=V4_MANIFEST,journal=db,marker=marker,approval=approval).items()}
    journal.check(e2["v1"]==pins and e2["v2"]==pilot.PREVIOUS and e2["v3"]==archive.PINS and e2["v4"]==bound,
                  "smoke_predecessor_fingerprint_changed")
    journal.check(historical.preservation()==e2["accepted_evaluation"] and
        {p.name:h for p,h in g.preflight().items()}==e2["catalog_pins"] and
        all(a.digest(ROOT/"final_closeout_v1"/n)==h for n,h in e2["closeout_files"].items()) and
        all(a.digest(ROOT/"artifacts_v1"/n)==h for n,h in e2["oracle_artifacts"].items()) and
        a.digest(a.INPUTS/"fresh_holdout_protocol.json")==e2["multilingual_protocol_sha256"],
        "smoke_preservation_binding_changed")
    receipt={k:e2[k] for k in ("v1","v2","v3","v4","accepted_evaluation","catalog_pins","closeout_files",
                               "oracle_artifacts","multilingual_protocol_sha256")}
    return receipt | dict(e2_receipt_sha256=a.digest(prior),preparation_provider_calls=0,
                          preparation_source_observations=0,holdout_selected=False),questions,vectors


def build_manifest(receipt,questions,vectors):
    repo=ROOT.parent.parent
    pins={}
    for path in (HERE,ROOT,ROOT/"english_answer",ROOT/"english_runtime",ROOT/"robust_v4",ROOT/"reference_v3",
                 ROOT.parent/"geographic_hybrid",ROOT.parent/"exact_retrieval",ROOT.parent/"lexical_index",
                 ROOT.parent/"evidence_validation"):
        pins.update({p.relative_to(repo).as_posix():a.digest(p) for p in sorted(path.glob("*.py"))})
    cases=[]
    for key,question,origin,zone in QUESTIONS:
        item=dict(id=key,question=question,question_sha256=sha(question),origin=origin)
        if "/" in origin:
            pair=tuple(origin.split("/"))
            journal.check(questions[pair].original==question,"smoke_cached_question_text_changed")
            item["cache"]=dict(intent=pair[0],language=pair[1],key=questions[pair].vector_key,
                               vector_sha256=sha256(vectors[pair].tobytes()).hexdigest())
        if zone:
            item.update(timezone=zone,required_current=["opening_hours"])
        if key=="D":
            item["fault_phase"]="generation"
        cases.append(item)
    return dict(version="travelmind.english-live-smoke/1",strict_scope="four_exposed_english_only",
        cases=cases,authorities=AUTHORITIES,approved_hostnames=list(HOSTS),observations=dict(max_bytes=262144,
        source_limit_per_case=2,excerpts_per_document=8,max_excerpt_characters=400,redirects=0,
        network="one owner-approved global unicast IPv4 pin per exact hostname; HTTPS TLS hostname verification"),
        provider=dict(model=MODEL,embedding_model=EMBEDDING,dimensions=1536,automatic_retries=0,
        endpoints=["responses/input_tokens","responses","embeddings"],search_tool="web_search",
        search_max_tool_calls=1,search_external_web_access=True,search_context_size="low",
        rates_nanodollars=dict(text_input=750,text_output=4500,embedding=20,tool=10000000)),
        limits_case=LIMITS,limits_total={k:v*4 for k,v in LIMITS.items()},
        readiness_e2_sha256=a.digest(ROOT/"english_answer/execution_readiness.json"),
        answer_contract_sha256=a.digest(ROOT/"english_runtime/answer_stage_contract.json"),
        exposed_fixture_sha256=a.digest(ROOT/"english_runtime/exposed_fixture_manifest.json"),
        artifact_pins=receipt,implementation_sha256=pins,
        rules=dict(approval="separate explicit approval tied to manifest, public IPv4 pins and same Jerusalem date",
        current_window="local date in Europe/London at case start; applicability independently checked",
        journal="reserve then dispatch once; incomplete case blocks resume; completed case never replayed",
        semantics="manual review pending for every terminal case; D generation unavailability is fault injection"))


def template(pin):
    return dict(owner_approved=False,manifest_sha256=pin,pricing_verified_on=None,
                account_and_request_contract_confirmed=False,public_authorities_reviewed=False,
                public_addresses={host:None for host in HOSTS})


def approve(path,pin,*,today=None):
    journal.check(path and path.is_file(),"explicit_smoke_owner_approval_required")
    data=a.review.read(path)
    today=today or datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    expected=template(pin) | dict(owner_approved=True,pricing_verified_on=today,
                                 account_and_request_contract_confirmed=True,public_authorities_reviewed=True,
                                 public_addresses=data.get("public_addresses"))
    # Equality also closes the approval schema. Require actual JSON booleans rather than integer truthiness.
    journal.check(data==expected and all(data[k] is True for k in
        ("owner_approved","account_and_request_contract_confirmed","public_authorities_reviewed")),
        "explicit_same_day_smoke_approval_required")
    raw=data["public_addresses"]
    journal.check(isinstance(raw,dict) and raw.keys()==set(HOSTS),"smoke_public_host_pins_required")
    for address in raw.values():
        try:
            ip=ipaddress.IPv4Address(address) if isinstance(address,str) else None
        except ValueError:
            ip=None
        journal.check(ip is not None and ip.is_global and not (ip.is_multicast or ip.is_reserved),
                      "smoke_public_ipv4_pin_invalid")
    return data


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","verify","approval-check","initialize","run","results"))
    parser.add_argument("--approval",type=Path)
    args=parser.parse_args()
    receipt,questions,vectors=preservation()
    manifest=build_manifest(receipt,questions,vectors)
    if args.command=="prepare":
        OUT.mkdir(exist_ok=True)
        a.freeze(MANIFEST,manifest)
        a.freeze(OUT/"approval_template.json",template(a.digest(MANIFEST)))
        a.freeze(OUT/"preservation.json",receipt)
    journal.check(MANIFEST.is_file() and a.review.read(MANIFEST)==manifest,"sealed_smoke_manifest_differs")
    journal.check(a.review.read(OUT/"preservation.json")==receipt,"smoke_preservation_receipt_differs")
    pin=a.digest(MANIFEST)
    if args.command in ("prepare","verify"):
        print(f"Offline smoke bindings verified. Manifest SHA-256 {pin}.")
        return
    historical_date=None
    if args.command=="results":
        journal.check(args.approval and args.approval.is_file(),"original_smoke_owner_approval_required")
        try:
            historical_date=date.fromisoformat(a.review.read(args.approval)["pricing_verified_on"]).isoformat()
        except (KeyError,ValueError,TypeError):
            raise ProviderError("invalid_smoke_approval_date") from None
    owner=approve(args.approval,pin,today=historical_date)
    approval_sha=a.digest(args.approval)
    binding=dict(manifest_sha256=pin,approval_sha256=approval_sha)
    if args.command=="approval-check":
        print("Smoke approval and supplied public IPv4 pins passed structural checks.")
        return
    if args.command=="results":
        with closing(journal.checked_open(STATE,binding,readonly=True)) as db:
            completed=journal.validate(db,manifest,review=True)
            print(encoded(dict(terminal_cases=len(completed),reserved=dict(journal.totals(db)),
                usage=runner.accounting(db.execute("""select phase,endpoint,reply from dispatches
                    where case_id in (select id from cases where result is not null)""").fetchall()),
                needs_reconciliation=bool(db.execute("select 1 from cases where result is null").fetchone()))))
            for (result,) in db.execute("select result from cases where result is not null order by rowid"):
                print(result)
        return

    def gate():
        journal.check(a.digest(args.approval)==approval_sha and approve(args.approval,pin)==owner,
                      "smoke_approval_changed_during_run")

    with execution_lock(HERE/"live_execution.lock.sqlite"):
        if args.command=="initialize":
            journal.initialize(STATE,binding)
            print("Approved smoke journal initialized. Zero requests dispatched.")
            return
        with closing(journal.checked_open(STATE,binding)) as db:
            journal.validate(db,manifest)
            # Credentials are touched only here after explicit live authorization and journal verification.
            journal.check(bool(os.environ.get("OPENAI_API_KEY")),"smoke_process_api_key_missing")
            provider=HTTPTransport()
            fetch=PublicHTTPS(owner["public_addresses"])
            with g.exact.Store() as reader,g.lexical.Retrieval(reader) as adapter:
                engine=g.Hybrid(adapter)
                registry=interpretation.Registry(engine.geography)
                catalog=Catalog()

                def run(item,budget):
                    sources=[Authority(**(r | {"destination_ids":tuple(map(tuple,r["destination_ids"])),
                        "entities":tuple(r["entities"]),"topics":frozenset(r["topics"])}))
                        for r in AUTHORITIES.get(item["id"],())]
                    cached=None
                    if item.get("cache"):
                        pair=(item["cache"]["intent"],item["cache"]["language"])

                        def cached(text):
                            journal.check(text==questions[pair].original,"smoke_cache_input_changed")
                            return questions[pair].vector_key,vectors[pair]
                    return runner.run_question(item,budget,engine=engine,registry=registry,catalog=catalog,
                        authorities=sources,transport=provider,fetch=fetch,cached=cached,gate=gate)

                journal.run_cases(db,manifest,run,gate=gate)
            print("Smoke terminal receipts are available using the results command. Semantic review is pending.")


if __name__=="__main__":
    try:
        main()
    except Blocked:
        raise SystemExit("Smoke execution lock is held.") from None
    except sqlite3.Error:
        raise SystemExit("Smoke journal unreadable or corrupt. Stop for reconciliation.") from None
    except ProviderError as error:
        raise SystemExit(str(error)) from None
