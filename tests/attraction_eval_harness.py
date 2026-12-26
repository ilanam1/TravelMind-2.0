"""Stage 6.18 deterministic evaluation harness for attraction intelligence (offline; no network, no paid calls).

Cases are synthetic, representative pages (tests/fixtures/attraction_eval) with hand-written ground truth. The
"model" is a scripted fake that returns what a faithful reader would extract, so this measures the pipeline
(discovery, verification, normalisation, persistence, budget), not the quality of a real language model.
Baseline = the Stage 6.17-R1 `extract_facts` (loaded from git HEAD) applied to the same pages.
"""
import asyncio
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx

from backend.attraction_intelligence import AttractionIntelligence, OpenAIIntelligence, Target
from backend.attraction_extraction import SemPage
from backend.discovery_store import DiscoveryOverlay
from backend.planning.operational_data import OpeningHours

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "attraction_eval"
FIELDS = ("opening_hours", "price", "accessibility", "booking", "restrictions")


def load_cases() -> list[dict]:
    return json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))


def page_html(case: dict, url: str) -> str:
    kind = "home" if url == case["home"] else "visit"
    return (FIXTURES / f"{case['id']}_{kind}.html").read_text(encoding="utf-8")


def baseline_module(rev: str = "HEAD"):
    """The pre-6.18 extractor, loaded from git without touching the working tree."""
    source = subprocess.run(["git", "show", f"{rev}:backend/attraction_sources.py"], cwd=ROOT, check=True,
                            capture_output=True).stdout.decode("utf-8")
    spec = importlib.util.spec_from_loader("backend._baseline_sources", loader=None)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "backend"
    sys.modules["backend._baseline_sources"] = module
    exec(compile(source, "baseline_attraction_sources.py", "exec"), module.__dict__)
    return module


def run_baseline(case: dict, module) -> list[tuple[str, object]]:
    if case["id"].endswith("_blocked"):
        return []
    html = page_html(case, case["visit"])
    return [(field, value) for field, value, _ in module.extract_facts(html, case["visit"], case["name"], case["zone"],
                                                                         case["excerpts"])]


def scripted_model(case: dict, body: dict, override: dict | None = None) -> dict:
    pages = json.loads(body["input"])["pages"]
    result = []
    for page in pages:
        if case["marker"] in page["text"]:
            item = {"about_attraction": True, "hours": None, "prices": [], "accessibility": None, "booking": None,
                    "restrictions": []}
            item.update(override if override is not None else case["model"])
            item["page"] = page["page"]
            result.append(SemPage.model_validate(item).model_dump(mode="json"))
    return {"pages": result}


class Run:
    def __init__(self):
        self.paid = 0
        self.lookups = 0
        self.input_tokens = self.output_tokens = 0
        self.fetches: list[str] = []
        self.bodies: list[dict] = []


def build(case: dict, tmp: Path, *, override: dict | None = None, semantic: bool = True, status: int | None = None,
          reader=None, search_leads: bool = True, resolve: bool = False, offset_km: float = 0.0, extra_hits: int = 0,
          policy=None, model: str = "scripted", lead_url: str | None = None, openai_status: int | None = None,
          full_research: bool | None = None, identity=None):
    run = Run()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.wikidata.org":
            if request.url.params.get("action") == "wbsearchentities":
                run.lookups += 1
                hits = [{"id": case["wikidata"], "label": case["name"]}] + [
                    {"id": f"Q9{index}", "label": case["name"]} for index in range(extra_hits)]
                return httpx.Response(200, json={"search": hits})
            claim = {"rank": "normal", "mainsnak": {"datavalue": {"value": case["home"]}}}
            place = {"rank": "normal", "mainsnak": {"datavalue": {"value": {
                "latitude": 48.85 + offset_km / 111.0, "longitude": 2.35}}}}
            entity = {"claims": {"P856": [claim], "P625": [place]}, "labels": {"en": {"value": case["name"]}}, "aliases": {}}
            ids = request.url.params["ids"].split("|")
            return httpx.Response(200, json={"entities": {identifier: entity for identifier in ids}})
        body = json.loads(request.content)
        run.paid += 1
        run.bodies.append(body)
        if openai_status:
            return httpx.Response(openai_status, json={"error": {"message": "x"}})
        run.input_tokens += 1200
        run.output_tokens += 300
        usage = {"input_tokens": 1200, "output_tokens": 300}
        if body.get("tools"):
            link = lead_url or case["visit"]
            leads = {"sources": [{"target": 0, "url": link, "excerpts": []}] if search_leads else []}
            output = [{"type": "web_search_call", "status": "completed", "action": {"sources": [{"url": link}]}},
                      {"type": "message", "content": [{"type": "output_text", "text": json.dumps(leads)}]}]
        else:
            output = [{"type": "message", "content": [{"type": "output_text",
                                                       "text": json.dumps(scripted_model(case, body, override))}]}]
        return httpx.Response(200, json={"status": "completed", "model": "scripted", "usage": usage, "output": output})

    async def read(_client, url):
        run.fetches.append(url)
        if status:
            raise httpx.HTTPStatusError("x", request=httpx.Request("GET", url), response=httpx.Response(status))
        return page_html(case, url) if reader is None else reader(case, url)

    provider = OpenAIIntelligence("test-key", model, frozenset(), transport=httpx.MockTransport(handler), reader=read,
                                  semantic=semantic, policy=policy, full_research=full_research)
    agent = AttractionIntelligence(DiscoveryOverlay(tmp / f"{case['id']}.sqlite"), provider)
    target = Target(identity or uuid4(), case["name"], 48.85, 2.35, None if resolve else case["wikidata"])
    return agent, target, run


def run_new(case: dict, tmp: Path, **kwargs):
    agent, target, run = build(case, tmp, **kwargs)
    result = asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    details = agent.details(target.identity)
    return result, details, run, agent, target


def stored_values(details, field: str) -> list:
    return [row.value for source in details.fields[field].sources for row in source.values]


def _amount(value) -> str | None:
    from decimal import Decimal
    return None if value is None else format(Decimal(str(value)).normalize(), "f")


def normalized_prices(values) -> set[tuple]:
    result = set()
    for value in values:
        if hasattr(value, "status"):
            result.add((value.status, _amount(value.amount), value.currency))
    return result


def hours_correct(value: OpeningHours, truth: dict, today: date) -> bool:
    def day_spans(day: date) -> list[list[int]]:
        if day in value.exceptions:
            return [[item.start, item.end] for item in value.exceptions[day]]
        return [[row.start, row.end] for row in value.weekly if row.weekday == day.isoweekday()]

    for weekday, spans in (truth.get("weekly") or {}).items():
        got = sorted([row.start, row.end] for row in value.weekly if row.weekday == int(weekday))
        if got != sorted(spans):
            return False
    if any(row.weekday in truth.get("closed_weekdays", ()) for row in value.weekly):
        return False  # a weekday the page declares closed must not carry an interval
    for key, spans in truth.get("probes", []):
        month, day = map(int, key.split("-"))
        target = next((today + timedelta(days=offset) for offset in range(366)
                       if (today + timedelta(days=offset)).month == month and (today + timedelta(days=offset)).day == day), None)
        if target is None or day_spans(target) != spans:
            return False
    return True


def score(case: dict, fields_found: dict[str, list], today: date | None = None) -> dict:
    """Per-field outcome against ground truth: found / correct / unsupported (a value the page does not support)."""
    today = today or datetime.now(UTC).date()
    truth = case["truth"]
    rows = {}
    for field in FIELDS:
        expected, got = truth.get(field), fields_found.get(field, [])
        if field == "restrictions":
            expected = True if expected else None
        outcome = {"expected": expected not in (None, False), "found": bool(got), "correct": False, "unsupported": 0}
        if not outcome["expected"]:
            outcome["unsupported"] = len(got)
        elif field == "opening_hours":
            hours = [value for value in got if isinstance(value, OpeningHours)]
            outcome["correct"] = bool(hours) and all(hours_correct(value, expected, today) for value in hours)
            outcome["unsupported"] = 0 if outcome["correct"] or not got else len(got)
        elif field == "price":
            wanted = {(item["status"], _amount(item.get("amount")), item.get("currency")) for item in expected}
            have = normalized_prices(got)
            outcome["found"] = bool(have & wanted)
            outcome["complete"] = have == wanted
            outcome["correct"] = bool(have) and have <= wanted
            outcome["unsupported"] = len(have - wanted)
        elif field == "restrictions":
            outcome["correct"] = bool(got)
        else:
            outcome["correct"] = expected in got
            outcome["unsupported"] = len([item for item in got if item != expected])
        rows[field] = outcome
    return rows


def summarize(per_case: dict[str, dict]) -> dict:
    expected = {field: 0 for field in FIELDS}
    found = dict(expected)
    correct = dict(expected)
    unsupported = 0
    attractions_with_any = 0
    for rows in per_case.values():
        if any(row["found"] and row["expected"] for row in rows.values()):
            attractions_with_any += 1
        for field, row in rows.items():
            unsupported += row["unsupported"]
            if row["expected"]:
                expected[field] += 1
                found[field] += bool(row["found"])
                correct[field] += bool(row["correct"])
    total = sum(expected.values())
    return {"attractions": len(per_case), "attractions_with_any_correct_field": sum(
                any(row["correct"] for row in rows.values()) for rows in per_case.values()),
            "attractions_with_any_field": attractions_with_any,
            "expected_fields": total, "found_fields": sum(found.values()), "correct_fields": sum(correct.values()),
            "unsupported_values": unsupported, "by_field": {field: {"expected": expected[field], "found": found[field],
                                                                      "correct": correct[field]} for field in FIELDS}}
