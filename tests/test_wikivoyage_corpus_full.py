import bz2
import json
import sqlite3
from contextlib import closing
import subprocess
import sys

import pytest

from evaluation.corpus_full import inventory,pipeline
from evaluation.corpus_pilot.source import digest


def xml_fixture(path):
    articles=[
        (10,"Alpha",0,"A shared travel sentence.\n{{IsPartOf|Beta}}",None),
        (11,"Beta",0,"A shared travel sentence.",None),
        (12,"Loop one",0,"{{IsPartOf|Loop two}}",None),
        (13,"Loop two",0,"{{IsPartOf|Loop one}}",None),
        (14,"Alias",0,"#REDIRECT [[Beta]]","Beta"),
        (15,"Template:Example",10,"#REDIRECT [[Template:Other]]","Template:Other"),
        (16,"Place_",0,"One.",None),
        (17,"Place",0,"Two.",None),
        (18,"Uncertain",0,"{{IsPartOf|PLACE}}",None),
        (19,"Missing",0,"{{IsPartOf|Absent}}",None),
        (20,"Skip",0,"Beyond the capped fixture.",None),
    ]
    pages=[]
    for key,title,ns,text,redirect in articles:
        redirect_xml=f'<redirect title="{redirect}"/>' if redirect else ""
        pages.append(f"<page><title>{title}</title><ns>{ns}</ns><id>{key}</id>{redirect_xml}"
                     f"<revision><id>{key+100}</id><timestamp>2025-01-01T00:00:00Z</timestamp><text>{text}</text></revision></page>")
    path.write_text('<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.11/" xml:lang="en">'
                    '<siteinfo><dbname>enwikivoyage</dbname><base>https://en.wikivoyage.org/wiki/Main_Page</base></siteinfo>'
                    +''.join(pages)+'</mediawiki>',encoding="utf8")


@pytest.fixture
def config(tmp_path):
    plain=tmp_path/"fixture.xml"
    xml_fixture(plain)
    path=tmp_path/"fixture.xml.bz2"
    path.write_bytes(bz2.compress(plain.read_bytes()))
    checksum=digest(path)
    return dict(kind="bounded_xml",source=str(path),source_sha256=checksum,snapshot=checksum,limit=10,
                partitions=2,inputs=pipeline.fingerprints(),min_free_gib=None,min_available_memory_gib=None)


def test_partition_is_numeric_and_deterministic():
    assert [inventory.partition(str(k),8) for k in (10,11,18,27)]==[2,3,2,3]
    with pytest.raises(ValueError):
        inventory.partition("x",8)


def test_interrupted_resume_and_global_provenance(config,tmp_path,monkeypatch):
    run=tmp_path/"run"
    prepare=pipeline.prepare_page

    def interrupt(page,*args):
        if page["page_id"]=="11":
            raise RuntimeError("simulated interruption")
        return prepare(page,*args)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline,"prepare_page",interrupt)
        with pytest.raises(RuntimeError,match="interruption"):
            pipeline.execute(run,config)
    assert (run/"partition-0000").exists()
    assert not (run/"partition-0001").exists() and not (run/"validated_manifest.json").exists()
    with pytest.raises(ValueError,match="coverage"):
        pipeline.validate_global(run,config)
    first=run/"partition-0000/checkpoint.json"
    before=first.stat().st_mtime_ns

    def assert_resume(page,*args):
        assert int(page["page_id"])%2==1
        return prepare(page,*args)

    monkeypatch.setattr(pipeline,"prepare_page",assert_resume)
    result=pipeline.execute(run,config)
    assert first.stat().st_mtime_ns==before
    assert result["pages"]==10 and result["scope"]=="bounded_xml"
    assert result["cross_partition_duplicate_groups"]==1
    assert result["eligibility"]["index_eligible"]==4
    with closing(sqlite3.connect(run/"inventory/source.sqlite")) as db:
        edges={key:json.loads(payload) for key,payload in db.execute("select id,payload from relationships")}
    assert edges["10"]["tourism_parents"][0]["page_id"]=="11"
    assert edges["12"]["tourism_parents"][0]["disposition"]=="cycle"
    assert edges["14"]["redirects"][0]["page_id"]=="11"
    assert edges["15"]["redirects"][0]["disposition"]=="missing_from_cache"
    assert edges["18"]["tourism_parents"][0]["disposition"]=="ambiguous"
    assert edges["19"]["tourism_parents"][0]["disposition"]=="missing_from_cache"
    assert "20" not in edges
    (run/"partition-0000/documents.parquet").write_bytes(b"corrupt")
    with pytest.raises(ValueError,match="Invalid checkpoint artifact"):
        pipeline.execute(run,config)


def test_cli_requires_explicit_full_build_inputs(tmp_path):
    result=subprocess.run([sys.executable,"-m","evaluation.corpus_full","full-build",
                           "--run-dir",str(tmp_path/"guard")],capture_output=True,text=True)
    assert result.returncode==2 and "explicit XML and SHA-256" in result.stderr
    assert not (tmp_path/"guard").exists()

