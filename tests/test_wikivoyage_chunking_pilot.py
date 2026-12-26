from hashlib import sha256
import json

import pyarrow.parquet as pq
import pytest

from evaluation.chunking_pilot import core, run, sample


class Count:
    identity=dict(identifier="test",version="1",asset_sha256=b"a"*32,options_sha256=b"b"*32)

    def count(self,text,*,special=True):
        return len(text.split())+2*special


def seed():
    raw="A café."
    d=dict(id="wv1",family="listing",site="enwikivoyage",language="en",snapshot=sample.SNAPSHOT,page_id="10",
           revision="99",title="Rome",section_path="Eat",section=0,occurrence=0,
           source_url="https://en.wikivoyage.org/w/index.php?oldid=99",timestamp="2025-01-01T00:00:00Z",
           attribution="Wikivoyage contributors",license="CC BY-SA 4.0",raw_sha256="00"*32,
           catalog_id=None,listing_id=None,exact_group=core.hash_text(raw).hex(),near_group=None,text=raw,
           listing_name="Café",category=None,geonameid=None,geo_disposition="ambiguous",scope="settlement",
           status="ready",reason="prepared",freshness=[],freshness_fields=None)
    v={k:d[k] for k in ("id","family","site","language","snapshot","page_id","revision","title","section_path",
              "section","occurrence","source_url","timestamp","attribution","license","raw_sha256",
              "catalog_id","listing_id","exact_group","near_group")}
    v.update(eligibility="index_eligible",preparation_status="ready",preparation_reason="prepared",
             geography=dict(scope="settlement",direct_geonameid=None,direct_disposition="ambiguous",
              district_parent_settlement=None,country_context_code=None,country_context_disposition="point_only",
              point_country_codes=["IT"],country_conflict=False),
             freshness=dict(source_flags=[],source_fields=None,possible_dated_numerical_claim=False,
              content_class="no_signal_detected",snapshot_evidence=True,
              current_claim_policy="independent_current_evidence_required",independently_verified_live=False))
    return d,v


def decision(v,scalar="index_eligible"):
    return dict(id=v["id"],eligibility=scalar,decision_json=json.dumps(v))


def item():
    return dict(part=10,split="development",strata=[])


def cfg(**changes):
    return dict(id="trial",variant="body_only",input_cap=8,narrative_overlap_max=0)|changes


@pytest.mark.parametrize("case",["snapshot","revision","duplicate","missing","eligibility","readiness","digest"])
def test_admission_fails_closed(case):
    d,v=seed()
    docs=[d]
    decisions=[decision(v)]
    if case=="snapshot":
        d["snapshot"]=v["snapshot"]="11"*32
        decisions=[decision(v)]
    if case=="revision":
        d["revision"]=v["revision"]="100"
        decisions=[decision(v)]
    if case=="duplicate":
        docs.append(d)
    if case=="missing":
        decisions=[]
    if case=="eligibility":
        decisions=[decision(v,"excluded")]
    if case=="readiness":
        d["status"]=v["preparation_status"]="quarantine"
        decisions=[decision(v)]
    if case=="digest":
        d["text"]="Changed text"
    with pytest.raises(ValueError):
        sample.admit(docs,decisions,[dict(page_id="10",revision="99")],sample.SNAPSHOT)


def test_short_exact_limit_provenance_and_null_distinctions():
    d,v=seed()
    result=sample.admit([d],[decision(v)],[dict(page_id="10",revision="99")],sample.SNAPSHOT)
    assert list(result)==["wv1"]
    chunks,o=run.emit(item(),d,v,Count(),cfg(input_cap=4),"01"*32,"02"*32)
    c,=chunks
    assert (c["body_start_cp"],c["body_end_cp"],c["input_token_count"])==(0,7,4)
    assert c["article"]["revision"]=="99" and c["geography"]["direct_disposition"]=="ambiguous"
    assert c["freshness"]["source_flags"]==[] and c["freshness"]["source_fields"] is None
    assert c["freshness"]["current_claim_policy"]=="independent_current_evidence_required"
    assert c["catalog_id"] is None and o["status"]=="emitted"
    assert run.emit(item(),d,v,Count(),cfg(input_cap=4),"01"*32,"02"*32)[0]==chunks
    later=run.emit(item(),d|{"id":"wv2","page_id":"11"},v,Count(),cfg(input_cap=4),"01"*32,"02"*32)[0][0]
    assert later["chunk_id"]!=c["chunk_id"] and later["embedding_input_sha256"]==c["embedding_input_sha256"]


def test_noneligible_and_one_character_outcomes():
    d,v=seed()
    for state in ("metadata_only","quarantine","excluded"):
        rows,o=run.emit(item(),d,v|{"eligibility":state,"reason":state},Count(),cfg(),"01"*32,"02"*32)
        assert not rows and o["status"]=="not_admitted"
    assert run.emit(item(),d|{"family":"narrative","text":"界"},v,Count(),cfg(),"01"*32,"02"*32)[1]["status"]=="review_required"


def test_structure_overlap_and_grapheme_coverage():
    text="a b c d\n\nx y\n\nz w q j"
    spans=core.split(text,Count(),8,2)
    assert len(spans)==2 and text[spans[1].start:spans[1].core_start]=="x y\n\n"
    assert spans[0].end==spans[1].core_start and spans[1].end==len(text)
    structure="Intro:\n\n* First item\n  continuation\n* Second item\n\nDr. Smith walked 3.5 km. 次です。続く。"
    start,end=next(core.intervals(structure,0,len(structure),0))
    assert structure[start:end].endswith("* Second item\n\n")
    first=next(core.intervals(structure,0,end,1))
    assert "  continuation" in structure[first[0]:first[1]]
    s="Dr. Lee has 3.5 km. 次です。続く。"
    assert [s[a:b] for a,b in core.intervals(s,0,len(s),2)]==["Dr. Lee has 3.5 km. ","次です。","続く。"]
    class Characters(Count):
        def count(self,text,*,special=True):
            return len(text)+special
    s="e\u0301👩\u200d🚒e\u0301"
    spans=core.split(s,Characters(),4)
    assert [s[v.start:v.end] for v in spans]==["e\u0301","👩\u200d🚒","e\u0301"]
    with pytest.raises(core.BudgetError):
        core.split(s,Characters(),3)


def test_prefix_counts_actual_nonadditive_input():
    class Nonadditive(Count):
        def count(self,text,*,special=True):
            return super().count(text,special=special)+(1 if "\n\n" in text.strip() else 0)
    d,_=seed()
    body="one two three four five six seven eight"
    prefix,model,_,count,omissions=core.render(body,d|{"listing_name":None},"literal_header",Nonadditive(),11)
    assert prefix is None and model==body and count==10 and omissions==["input_cap"]


def test_long_listing_has_no_overlap_and_repeats_identity():
    d,v=seed()
    d["text"]="Café\n\n"+"word "*83+"end."
    chunks,o=run.emit(item(),d,v,Count(),cfg(narrative_overlap_max=4),"01"*32,"02"*32)
    assert len(chunks)>1 and "".join(c["chunk_text"] for c in chunks)==d["text"]
    assert all(c["listing_name"]=="Café" for c in chunks)
    assert all(c["repeated_chars"]==0 for c in o["chunks"])


def test_atomic_resume_corruption_and_deterministic_partition(tmp_path):
    d,v=seed()
    chunks,o=run.emit(item(),d,v,Count(),cfg(),"01"*32,"02"*32)
    folder=tmp_path/"one"
    def interrupted():
        yield chunks,o
        raise RuntimeError("interrupt")
    with pytest.raises(RuntimeError):
        run.publish(folder,"pin",interrupted)
    assert not folder.exists()
    assert run.publish(folder,"pin",lambda:iter([(chunks,o)]))
    assert not run.publish(folder,"pin",interrupted)
    assert run.publish(tmp_path/"two","pin",lambda:iter([(chunks,o)]))
    assert (folder/"chunks.parquet").read_bytes()==(tmp_path/"two/chunks.parquet").read_bytes()
    assert pq.read_table(folder/"chunks.parquet").to_pylist()==chunks
    assert run.metrics([o])["eligible_parents"]==run.metrics([o])["emitted_parents"]==1
    with pytest.raises(ValueError,match="fingerprint"):
        run.publish(folder,"other",interrupted)
    (folder/"chunks.parquet").write_bytes(b"corrupt")
    with pytest.raises(ValueError,match="Invalid checkpoint artifact"):
        run.publish(folder,"pin",interrupted)


def test_provisional_local_asset_has_explicit_specials():
    if not run.ASSET.is_file():
        pytest.skip("Optional local provisional tokenizer asset unavailable")
    tokenizer=core.TokenCounter(run.ASSET)
    assert tokenizer.count("A café.") == tokenizer.count("A café.",special=False)+2
    assert tokenizer.identity["asset_sha256"]==sha256(run.ASSET.read_bytes()).digest()
    assert tokenizer.identity["version"].endswith("travelmind-adapter.1")

