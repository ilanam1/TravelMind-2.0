"""Read-only geographic coverage report for Stage 6.23B (before = overlay off, after = overlay on).

Usage: python -m evaluation.stage_6_23.coverage_report <artifact_root> [output.json]
Uses only the accepted artifacts, no network and no embeddings.
"""

import dataclasses
import json
import sys
from pathlib import Path

from backend.knowledge.config import KnowledgeSettings
from backend.knowledge.contracts import DestinationIdentity
from backend.knowledge.retrieval import KnowledgeRetriever

DESTINATIONS = [("Paris (France)", "2988507", "FR"), ("Prague", "3067696", "CZ"), ("Rome", "3169070", "IT"),
                ("Bangkok", "1609350", "TH"), ("London", "2643743", "GB"), ("Amsterdam", "2759794", "NL"),
                ("Tel Aviv", "293397", "IL"), ("Berlin", "2950159", "DE"), ("Barcelona", "3128760", "ES"),
                ("Paris (Texas)", "4717560", "US"),
                ("Tokyo", "1850147", "JP"), ("Mexico City", "3530597", "MX"), ("Kuala Lumpur", "1735161", "MY")]


def measure(root: Path, overlay: bool):
    retriever = KnowledgeRetriever(dataclasses.replace(KnowledgeSettings(), enabled=True, artifact_root=root,
                                                       district_overlay=overlay))
    rows = {}
    for name, gid, country in DESTINATIONS:
        resolution = retriever.resolver.resolve(DestinationIdentity(geonames_id=gid, country_code=country))
        if not resolution.ok:
            rows[name] = dict(geonames_id=gid, status=resolution.status, detail=resolution.detail)
            continue
        corpus, _ = retriever._corpus(resolution)
        reasons = {}
        for page in resolution.pages:
            reasons[page.reason] = reasons.get(page.reason, 0) + 1
        rows[name] = dict(geonames_id=gid, status="ok", country=resolution.country_code, pages=reasons,
                          indexed_chunks=corpus.total, eligible_chunks=len(corpus.chunks),
                          excluded=dict(corpus.excluded), unique_inputs=len(corpus.by_input))
    return rows


def main(argv):
    root = Path(argv[1])
    before, after = measure(root, False), measure(root, True)
    report = dict(schema="travelmind.stage-6-23.coverage/1", before_overlay=before, after_overlay=after)
    out = Path(argv[2]) if len(argv) > 2 else Path(__file__).with_name("coverage_report.json")
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    for name, _, _ in DESTINATIONS:
        b, a = before[name], after[name]
        print(f"{name:15} {b.get('status')}: eligible {b.get('eligible_chunks')} -> {a.get('eligible_chunks')}; "
              f"pages {b.get('pages')} -> {a.get('pages')}")


if __name__ == "__main__":
    main(sys.argv)
