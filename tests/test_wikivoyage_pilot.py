import bz2
import json
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest

from evaluation.corpus_pilot import build
from evaluation.corpus_pilot.geography import geography, names_index
from evaluation.corpus_pilot.prepare import disposition, fingerprints, freshness, identifier, parse
from evaluation.corpus_pilot.source import extract
from evaluation.wikivoyage_audit.source_audit import sections


@pytest.fixture
def page(tmp_path):
    body = "Saints in [[Tokyo|東京]].\n\n==See==\n{{see|name=Café|content=Open daily}}\n===Museums===\nA\n===Museums===\nB"
    xml = f"""<mediawiki xmlns="urn:fixture" xml:lang="en"><siteinfo><dbname>enwikivoyage</dbname></siteinfo>
    <page><id>7</id><ns>0</ns><title>Paris</title><revision><id>71</id><timestamp>2020-01-01T00:00:00Z</timestamp>
    <sha1>fixture</sha1><text>{body}</text></revision></page></mediawiki>"""
    dump = tmp_path/"input.bz2"
    dump.write_bytes(bz2.compress(xml.encode()))
    record, = extract(dump,{"7":"fixture"},"fixture-hash")
    return record


def test_source_and_section_identity(page):
    assert (page["site"],page["language"],page["revision"],page["timestamp"]) == (
        "enwikivoyage","en","71","2020-01-01T00:00:00Z")
    assert page["url"].endswith("oldid=71")
    assert [s[2] for s in sections(page["body"])] == ["Introduction","See","See > Museums","See > Museums"]
    assert identifier(page,2)!=identifier(page,3)
    assert identifier(page,1,0)!=identifier(page|{"revision":"72"},1,0)


def test_text_and_list_structure():
    text,_,issues,_ = parse("Saints &amp; fossils.\n\n* [[Tokyo|東京]]\n* [[File:X.jpg|thumb|right|Café]]")
    assert text=="Saints & fossils.\n\n* 東京\n* Café" and not issues


@pytest.mark.parametrize(("raw","expected"),[
    ("",("excluded","empty_source")), ("{{geo|1|2}}",("excluded","boilerplate")),
    ("* {{see|name=Musée|content=Saints}}",("excluded","listings_extracted")),
    ("{{unhandled|important}}",("quarantine","unsupported_template")),
    ("{{see|name=x",("quarantine","markup_or_unicode_residue")),
])
def test_loss_accounting(raw,expected):
    text,events,issues,items=parse(raw)
    assert disposition(raw,text,events,issues,items)==expected
    if items:
        assert items[0][2:4]==("Musée","Saints")


def test_parse_failure():
    with patch("evaluation.corpus_pilot.prepare.mw.parse",side_effect=ValueError):
        assert parse("recoverable raw")[2]==["parser_failure:ValueError"]


def test_geographic_abstention(page):
    places=names_index([("1","Paris","","Paris","FR","11",48.85,2.35),
                        ("2","Paris","","Paris","US","TX",33.6,-95.5)])
    def match(body):
        return geography(page|{"body":body},places)
    assert match("{{usablecity}}")["disposition"]=="ambiguous"
    assert match("{{usablecity}}\n{{geo|48.85|2.35}}")["geonameid"]=="1"
    assert match("{{usabledistrict}}\n{{geo|48.85|2.35}}")["geonameid"] is None


def test_distinct_occurrences_and_freshness(page):
    assert fingerprints("Saints")==fingerprints("Saints")
    assert identifier(page,2,0)!=identifier(page,2,1)
    assert set(freshness("Visa required. Emergency police.",{"price":"€5","hours":"8–4"})) >= {
        "entry_rules","safety_health","price_fare","hours_schedule"}


def test_repeatable_build_and_schema(page,tmp_path,monkeypatch):
    folder=tmp_path/"inputs"
    folder.mkdir()
    sample=folder/"sample.json"
    sample.write_text("{}")
    for key in ("CAT","GEO","LIST","SECTIONS"):
        monkeypatch.setattr(build,key,sample)
    monkeypatch.setattr(build,"OUT",folder)
    monkeypatch.setattr(build,"cached_source",lambda:([page],{"holdout":["7"]}))
    old={"7":[(path,raw,"legacy") for _,_,path,raw in sections(page["body"])]}
    sig=("7","see","Café","Open daily","","","")
    monkeypatch.setattr(build,"sources",lambda db,ids:(old,{sig:[("wv_1","wv:wv_1","Open daily")]},{}))
    for i in (1,2):
        build.run(tmp_path/str(i))
    for name in ("narrative.parquet","listing.parquet","geography.json","examples.md","metrics.json"):
        assert (tmp_path/"1"/name).read_bytes()==(tmp_path/"2"/name).read_bytes()
    path=tmp_path/"1"/"listing.parquet"
    assert pq.read_schema(path)==build.SCHEMA
    row,=pq.read_table(path).to_pylist()
    assert (row["occurrence"],row["listing_id"],row["listing_description"])==(0,"wv_1","Open daily")
    assert row["holdout"]
    build.run(tmp_path/"1")
    path.write_bytes(b"broken")
    with pytest.raises(ValueError,match="checkpoint"):
        build.run(tmp_path/"1")

