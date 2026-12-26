from hashlib import sha256
from types import SimpleNamespace

import pytest

from evaluation.chunking_pilot.core import chunk_id
from evaluation.evidence_validation import adjudication as a, routing as r, scoring


def packet_row(intent="D01", identity="evidence"):
    return dict(intent_id=intent,evidence_id=identity,query_en="question",query_he="שאלה",query_ru="вопрос",
                passage="exact",source_title="Fixture",revision="1",
                source_url="https://en.wikivoyage.org/w/index.php?oldid=1")


def test_atomic_checkpoint_and_duplicate_rejection(tmp_path,monkeypatch):
    monkeypatch.setattr(a,"OUT",tmp_path)
    (tmp_path/"batches").mkdir()
    rows = [packet_row()]
    assert a.commit(rows,1,"2|c|s|n|Synthetic partial support.")["completed"] == 1
    with pytest.raises(ValueError,match="next unfinished"):
        a.commit(rows,1,"2|c|s|n|Duplicate.")
    with pytest.raises(ValueError,match="fingerprint"):
        a.progress([rows[0] | {"passage":"edited"}])
    file = tmp_path/"batches/01.json"
    file.write_bytes(file.read_bytes()+b"\n")
    with pytest.raises(ValueError,match="checksum"):
        a.progress(rows)


def test_exact_evidence_and_independent_sample():
    rows = a.packet()
    picked = a.sample(rows)
    assert picked == a.sample(list(reversed(rows)))
    assert len({a.review.key(x) for x in picked}) == 60
    assert all(sum(x["intent_id"] == i for x in picked)==5 for i in a.review.INTENTS)
    assert all(not any(x[f] for f in a.review.BLANK) for x in picked)
    assert a.review.evidence_hash(picked[0]) != a.review.evidence_hash(picked[0] | {"revision":"changed"})
    label = a.parse_decisions("?|u|u|?|Source is insufficient to assign a grade.",[picked[0]])[0]
    assert label["relevance_grade"] is None and label["judgment_status"] == "unknown"


def test_unjudged_records_and_matched_cohort():
    hit = dict(evidence_id="second",channels=[{"geographic_evidence_type":"direct_settlement"}],
               passage_location="unresolved_passage_location")
    rows = [dict(intent=i,language="en",policy="scoped_hybrid",local_seconds=1,hits=[hit])
            for i in ("D01","D02")]
    result = scoring.adjudicated_scores(rows,{("D01","first"),("D01","second"),("D02","second")},{
        ("D01","second"):dict(judgment_status="judged",relevance_grade=3,geography="unknown",
                             freshness="snapshot_context",supports_complete_answer="yes")})
    assert result[0]["precision"] == .1 and result[0]["recall"] is None
    assert result[0]["geography_applicable"] == 0
    assert result[1]["precision"] is None
    groups = scoring.hybrid.summary(result)
    assert {row["query_count"] for row in groups if row["cohort"] == "paired_global_subset"} == {1}


def candidate(text="A documented passage.", cid="chunk", *, page="11", revision="23",
              url=None, conflict=False, catalog="wv:fixture"):
    digest = sha256(text.encode()).digest()
    url = url or f"https://en.wikivoyage.org/w/index.php?oldid={revision}"
    parent = f"parent-{cid}"
    article = dict(page_id=page,revision=revision,source_url=url,attribution="Wikivoyage contributors",site="enwikivoyage",
                   license="CC BY-SA 4.0",title="Synthetic")
    chunk = dict(parent_occurrence_id=parent,article=article,snapshot_sha256=b"s"*32,ordinal=0,
                 source_text_ref={"prepared_text_sha256":digest},
                 tokenizer={"asset_sha256":b"a"*32,"options_sha256":b"o"*32},
                 policy={"config_sha256":b"p"*32},embedding_input_sha256=digest,
                 body_start_cp=0,body_end_cp=len(text),chunk_text=text,chunk_text_sha256=digest,
                 catalog_id=catalog,freshness={"snapshot_evidence":True,"independently_verified_live":False,
                                              "source_flags":["hours_schedule"]})
    chunk["chunk_id"] = chunk_id(chunk)
    locator = {k:article[k] for k in ("page_id","revision","source_url")}
    return dict(chunk=chunk,candidates=[SimpleNamespace(chunk_id=chunk["chunk_id"],parent_id=parent,provenance_locator=locator)],
                geography={"source_page":{"country_conflict":conflict}},passage_location="unresolved_passage_location")


def collection(*rows,scope="settlement"):
    return dict(schema="travelmind.local-retrieval/1",context=SimpleNamespace(scope=scope),evidence=list(rows))


query = r.UnderstoodQuery("A specific question","en",destination_ids=(("settlement","100"),))


class FixtureAssessor:
    def __init__(self,geo="compatible",support="complete",conflicting=False,joint=False):
        self.geo,self.support,self.conflicting,self.joint = geo,support,conflicting,joint

    def assess(self,query,evidence):
        assert all(not hasattr(e,"score") and e.passage for e in evidence)
        rows = tuple(r.PassageAssessment(e.evidence_id,"relevant",self.geo,self.support,
                                          "Explicit synthetic fixture",conflicting=self.conflicting)
                     for e in evidence)
        joint = r.JointAssessment(tuple(e.evidence_id for e in evidence),("synthetic claim coverage",),
                                  (),True,"Compatible complementary fixture claims") if self.joint else None
        return r.SemanticAssessment(rows,joint)


def test_local_current_empty_and_provenance_routing():
    local = collection(candidate())
    verdict = r.assess_local(query,local,FixtureAssessor())
    assert verdict["route"] == r.LOCAL and verdict["sufficient_evidence_ids"]
    assert verdict["verdicts"][0]["provenance"]["revision"] == "23"
    with_no_model = r.assess_local(query,local)
    assert with_no_model["route"] == r.WEB and not with_no_model["semantic_assessor_injected"]
    assert r.assess_local(query,collection())["reasons"] == ["missing_or_invalid_local_evidence"]
    for topic in ("prices","opening_hours","weather","transport_conditions","legal_rules","safety"):
        current = r.replace(query,current_topics=(topic,))
        assert r.assess_local(current,local,FixtureAssessor())["route"] == r.WEB
    assert r.assess_local(query,collection(),verification_exhausted=True)["route"] == r.INSUFFICIENT
    assert r.assess_local(query,collection(scope="ambiguous"))["route"] == r.CLARIFY
    tampered = collection(candidate(url="https://en.wikivoyage.org/w/index.php?oldid=24"))
    assert r.assess_local(query,tampered,FixtureAssessor())["rejected"] == [{"reason":"invalid_pinned_citation"}]


def test_geo_facts_and_conflict_cannot_be_overridden_by_score_or_semantics():
    row = candidate()
    local = collection(row)
    key = r.project(row,query,{}).evidence_id
    wrong = r.VerifiedEntityLocation(key,"wv:fixture",("settlement","101"),"independent catalog resolver fixture")
    result = r.assess_local(query,local,FixtureAssessor(),verified_locations=(wrong,))
    assert result["route"] == r.WEB and result["verdicts"][0]["geography"] == "incompatible"
    compatible = r.replace(wrong,destination=("settlement","100"))
    assert r.assess_local(query,local,FixtureAssessor(),verified_locations=(compatible,))["route"] == r.LOCAL
    assert r.assess_local(query,local,FixtureAssessor(geo="uncertain"))["route"] == r.WEB
    conflicted = r.assess_local(query,collection(candidate(conflict=True)),FixtureAssessor())
    assert conflicted["route"] == r.WEB and "conflicting_evidence" in conflicted["reasons"]


def test_partial_items_require_explicit_joint_and_compatible_support():
    local = collection(candidate(cid="a"),candidate(cid="b"))
    assert r.assess_local(query,local,FixtureAssessor(support="partial"))["route"] == r.WEB
    joint = r.assess_local(query,local,FixtureAssessor(support="partial",joint=True))
    assert joint["route"] == r.LOCAL and len(joint["joint_evidence_ids"]) == 2
    assert r.assess_local(query,local,FixtureAssessor(support="partial",joint=True,conflicting=True))["route"] == r.WEB


def test_offline_replay_of_locked_judgment():
    new = scoring.locked(a.packet())
    row = next(x for x in a.packet() if x["intent_id"] == "D08"
               and new[a.review.key(x)]["supports_complete_answer"] == "yes")
    label = new[a.review.key(row)]
    replay = candidate(row["passage"],revision=row["revision"],url=row["source_url"])

    class HistoricalReplay:
        def assess(self,query,evidence):
            item, = evidence
            assert item.passage == row["passage"] and item.url == row["source_url"]
            return r.SemanticAssessment((r.PassageAssessment(item.evidence_id,"relevant",
                       label["geography"],"complete",label["notes"]),))

    assert r.assess_local(query,collection(replay),HistoricalReplay())["route"] == r.LOCAL


def test_human_determinate_fields_accept_empty_notes_and_preserve_evidence():
    source = packet_row()
    row = source | dict(relevance_grade="0", geography="compatible", freshness="not_applicable",
                        supports_complete_answer="no", notes="")
    assert scoring.human_row_issues(row, source) == []
    assert scoring.human_row_issues(row | {"passage": "changed"}, source) == ["immutable evidence fields differ"]


@pytest.mark.parametrize(("field", "value", "allowed"), [
    ("freshness", "unknown", True), ("geography", "ambiguous", True),
    ("geography", "unknown", True), ("supports_complete_answer", "unknown", True),
    ("relevance_grade", "", True), ("freshness", "", False), ("relevance_grade", "disputed", False),
    ("relevance_grade", "4", False),
])
def test_human_unresolved_requires_owner_note_and_invalid_labels_still_fail(field, value, allowed):
    source = packet_row()
    row = source | dict(relevance_grade="1", geography="compatible", freshness="snapshot_context",
                        supports_complete_answer="no", notes="   ")
    row[field] = value
    assert scoring.human_row_issues(row, source)
    issues = scoring.human_row_issues(row | {"notes": "Synthetic reviewer explanation."}, source)
    assert (issues == []) is allowed


def test_human_agreement_reports_matrices_and_material_disagreements():
    key = ("D01", "evidence")
    human = {key: dict(relevance_grade=0, judgment_status="judged", geography="incompatible",
                      freshness="current_verification_required", supports_complete_answer="no")}
    ai = {key: dict(relevance_grade=2, judgment_status="judged", geography="compatible",
                   freshness="snapshot_context", supports_complete_answer="yes")}
    report = scoring.human_agreement(ai, human)
    assert report["exact"] == 0 and report["paired"] == 1
    assert report["quadratic_weighted_kappa"] == 0
    assert report["dimensions"]["geography"]["confusion_human_rows_ai_columns"]["incompatible"]["compatible"] == 1
    assert len(report["significant_disagreements"][0]["reasons"]) == 4
