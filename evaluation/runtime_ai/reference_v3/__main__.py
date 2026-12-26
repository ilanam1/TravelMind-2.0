"""Offline readiness and explicitly approved v3 public development pilot."""

import argparse
from pathlib import Path

from evaluation.geographic_hybrid import __main__ as g
from .. import __main__ as v1, interpretation_v2, recovery, successor as v2
from ..provider import ProviderError, check
from . import execution, pilot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","verify","approval-check","initialize","resume"))
    parser.add_argument("--approval",type=Path)
    args = parser.parse_args()
    plan,pins,original_rows = recovery.original_inputs()
    rows = pilot.predecessor(original_rows)
    check(v1.preservation()==plan["pins"],"immutable_evaluation_or_source_evidence_changed")
    g.preflight()
    queries,vectors = g.development_inputs()
    check([(q["intent"],q["language"]) for q in plan["approved_public_inputs"]]==list(v1.SAMPLE) and
          all(recovery.hash_text(queries[q["intent"],q["language"]].original)==q["query_sha256"]
              for q in plan["approved_public_inputs"]),"approved_benchmark_query_changed")
    with g.exact.Store() as reader,g.lexical.Retrieval(reader) as adapter:
        engine = g.Hybrid(adapter)
        registry = interpretation_v2.RegistryBindings(engine.geography)
        _,restored = v2.admitted(plan,pins,original_rows,queries["D01","en"],registry)
        binding,files = pilot.assemble(plan,pins,rows,engine,registry,restored,queries,vectors)
        pilot.bind(binding,files,prepare=args.command=="prepare")
        if args.command in ("approval-check","initialize","resume"):
            check(args.approval is not None,"explicit_v3_owner_approval_required")
            v1.approval(pilot.MANIFEST,args.approval)
        if args.command in ("initialize","resume"):
            execution.authorized(args.command,args.approval,pilot.MANIFEST,rows,engine,registry,
                                 restored,queries,vectors,files["payload_preflight.json"]["d01_exact"])
    print("V3 bindings verified. Historical assessment replay remained rejected.")


if __name__=="__main__":
    try:
        main()
    except ProviderError as error:
        raise SystemExit(str(error)) from None
