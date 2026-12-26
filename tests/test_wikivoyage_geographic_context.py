import json

import pyarrow.parquet as pq
import pytest

from evaluation.corpus_pilot.geographic_context import build_context, source_parents
from evaluation.corpus_pilot.source import BASE, OUT


def rectangle(code,name,west,east):
    ring=[[west,-10],[east,-10],[east,10],[west,10],[west,-10]]
    return dict(bbox=[west,-10,east,10],geometry=dict(type="Polygon",coordinates=[ring]),
                properties=dict(ISO_A2=code,ADMIN=name))


def geo(scope, point=None, direct=None, candidates=()):
    return dict(scope=scope, source_coordinates=point, geonameid=direct, candidates=list(candidates),
                disposition="accepted" if direct else "unresolved")


def test_parent_resolution_normalization_conflicts_and_cycles():
    titles = {"a":"Paris","b":"Paris (Texas)","c":"Paris/1st arrondissement","d":"France",
              "e":"A loop","f":"B loop","g":"Georgia","h":"GEORGIA","i":"Cross-border itinerary",
              "j":"District with conflict","k":"District with two parents"}
    references = {key:[] for key in titles}
    references.update(c=source_parents("{{IsPartOf|[[PARIS|the city]]}}\n{{IsPartOf|North_West}}\n{{IsPartOf|Georgia}}"),
                      e=[("B loop","B loop")],f=[("A loop","A loop")],j=[("Paris","Paris")],
                      k=[("Paris","Paris"),("Paris (Texas)","Paris (Texas)")])
    facts = {key:geo("unknown") for key in titles}
    facts.update(a=geo("settlement",[0,1],"fr-paris",[dict(id="fr-paris",country="FR",km=0)]),
                 b=geo("settlement",[0,-1],"us-paris",[dict(id="us-paris",country="US",km=0)]),
                 c=geo("district",[0,1]),d=geo("country",[0,1]),i=geo("itinerary",[0,1]),
                 j=geo("district",[0,-1]),k=geo("district"))
    features=[rectangle("FR","France",0,10),rectangle("US","United States",-10,0)]
    pages={key:dict(title=title) for key,title in titles.items()}
    result=build_context(pages,facts,references,features,{"j"})
    assert result==build_context(dict(reversed(list(pages.items()))),dict(reversed(list(facts.items()))),
                                 dict(reversed(list(references.items()))),features,{"j"})
    assert result["b"]["direct_geonameid"]=="us-paris"
    district=result["c"]
    assert district["direct_geonameid"] is None and district["district_parent_settlement"]["geonameid"]=="fr-paris"
    assert [e["disposition"] for e in district["parent_page_relationships"]]==[
        "resolved","missing_from_cache","ambiguous"]
    assert result["d"]["country_context_code"]=="FR" and result["d"]["direct_geonameid"] is None
    assert result["e"]["parent_page_relationships"][0]["disposition"]=="cycle"
    assert result["f"]["parent_page_relationships"][0]["disposition"]=="cycle"
    assert result["j"]["country_conflict"] and result["j"]["district_parent_settlement"] is None
    assert len(result["k"]["district_parent_settlement_candidates"])==2
    assert result["k"]["district_parent_settlement"] is None
    assert result["i"]["country_context_code"] is None and result["i"]["point_country_codes"]==["FR"]


def test_source_parent_parser_skips_embedded_markup():
    assert source_parents("<!-- {{IsPartOf|Ignored}} -->{{wrapper|{{IsPartOf|Embedded}}}}"
                          "{{IsPartOf|[[North_West|North west]]}}{{IsPartOf|{{unknown}}}}") == [
        ("[[North_West|North west]]","North_West"),("{{unknown}}",None)]


def test_development_geographic_cases():
    path=OUT/"pages.parquet"
    if not path.exists():
        pytest.skip("Optional local pilot snapshot is absent")
    titles={"Paris","Paris (Texas)","Paris/1st arrondissement","Bangkok/Yaowarat and Phahurat","Bangkok",
            "Honolulu/Waikiki","Honolulu","Japan","Brazil","Sicily","Easter Island","Allentown (New Jersey)",
            "Travel insurance"}
    pages={row["page_id"]:row for row in pq.read_table(path,filters=[("title","in",sorted(titles))]).to_pylist()}
    sample=json.loads((OUT/"sample.json").read_bytes())
    assert not set(pages).intersection(sample["holdout"])
    all_geo=json.loads((BASE/"r1/documents/geography.json").read_bytes())
    boundary=BASE.parents[1]/"data/processed/osm/natural_earth_10m_countries.geojson"
    context=build_context(pages,{key:all_geo[key] for key in pages},
                          {key:source_parents(p["body"]) for key,p in pages.items()},
                          json.loads(boundary.read_bytes())["features"],set())
    by_title={r["title"]:r for r in context.values()}
    assert by_title.keys()==titles
    assert [by_title[t]["direct_geonameid"] for t in ("Paris","Paris (Texas)")]==["2988507","4717560"]
    for title,expected in [("Paris/1st arrondissement","2988507"),("Bangkok/Yaowarat and Phahurat","1609350"),
                           ("Honolulu/Waikiki","5856195")]:
        assert by_title[title]["district_parent_settlement"]["geonameid"]==expected
        assert by_title[title]["direct_geonameid"] is None
    for title,code in [("Japan","JP"),("Brazil","BR"),("Sicily","IT"),("Easter Island","CL")]:
        assert code in {c for claim in by_title[title]["country_claims"] for c in claim["country_codes"]}
        assert by_title[title]["direct_geonameid"] is None
    assert by_title["Allentown (New Jersey)"]["direct_geonameid"] is None
    assert by_title["Allentown (New Jersey)"]["direct_disposition"]=="ambiguous"
    assert by_title["Travel insurance"]["country_context_code"] is None
