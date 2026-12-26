import json

import pyarrow.parquet as pq
import pytest

from evaluation.corpus_pilot.prepare import parse
from evaluation.corpus_pilot.source import OUT
from evaluation.wikivoyage_audit.source_audit import sections


def test_literal_templates_preserve_unicode_literals_and_source_units():
    raw = "{{center|{{lang|ja|日本語}}}} ({{IPA|/ɲ/}}) {{flag|Côte d’Ivoire}} {{convert|1,250|km|mi|abbr=on}}"
    text, events, issues, _ = parse(raw)
    assert text == "日本語 (/ɲ/) Côte d’Ivoire 1,250 km"
    assert not issues
    assert events["source_quantity:convert"] == 1


@pytest.mark.parametrize("raw", [
    "{{convert|1|to|2|km|mi}}", "{{convert|12|km|mi|disp=out}}", "{{convert|1|km|abbr=on|abbr=off}}",
    "{{IATA|ABC|other}}", "{{lang|ja|{{unknown|東京}}}}", "{{infobox|warning=Closed}}",
])
def test_uncertain_templates_stay_explicit(raw):
    _, events, issues, _ = parse(raw)
    assert "unsupported_template" in issues
    assert any(key.startswith("unsupported:") for key in events)


def test_inline_and_standalone_occurrences_have_different_rendering():
    raw = (
        "Take {{marker|name={{lang|ja|東京}} ferry}} {{dead link|date=October 2026|bot=InternetArchiveBot}} from port.\n"
        "*{{marker|name=[[Hiroshima]]}} — historic gardens\n"
        "* {{flag|Finland}} {{listing|name=Finland|content=Consular information}}\n"
        "* {{eat|name=Café|content=Regional cooking}}"
    )
    text, events, issues, items = parse(raw)
    assert text == "Take 東京 ferry from port.\n* Hiroshima — historic gardens"
    assert len(items) == 4 and items[-1][3] == "Regional cooking"
    assert not issues and events["metadata:dead link"] == 1
    assert events["inline_listing_label"] == 2


def test_inline_missing_name_is_quarantinable():
    assert "inline_listing_missing_name" in parse("Take the {{marker|type=go}} from port.")[2]


@pytest.mark.parametrize(("title","heading","expected"), [
    ("Helsinki/South","Get around",("take the HSL ferry from the Market Square",)),
    ("Japan","Cities",("* Tokyo — the capital","* Hiroshima — large port city","* Sendai —")),
    ("Brazil","Get in > By plane",("Airport (GRU)","Airport (GIG)")),
    ("L'Estartit","Get in > By plane",("Airport (GRO)","Airport (BCN)")),
])
def test_reviewed_development_sections(title,heading,expected):
    cache = OUT / "pages.parquet"
    if not cache.is_file():
        pytest.skip("Optional local pilot snapshot is absent")
    holdout = set(json.loads((OUT/"sample.json").read_bytes())["holdout"])
    page, = [p for p in pq.read_table(cache,filters=[("title","=",title)]).to_pylist()]
    assert page["page_id"] not in holdout
    raw, = [raw for _,_,path,raw in sections(page["body"]) if path==heading]
    prepared, _, _, _ = parse(raw)
    assert all(piece in prepared for piece in expected)
