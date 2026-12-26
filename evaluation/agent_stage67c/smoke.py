"""Stage 6.7C six-case smoke on the existing synthetic local Supabase fixture."""

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from backend.agents.personalization_contracts import PREFERENCE_TOOL, RECOMMENDATION_TOOL, PreferenceArgs, RecommendationArgs
from backend.main import create_app
from evaluation.agent_stage67a.r1_evaluation import api_client
from evaluation.agent_stage67b4 import mvp_scoring, r4_cohort_launcher as r4, r5b_launcher as r5b
from evaluation.agent_stage67b4.launcher import ROOT, binding, sha
from evaluation.agent_stage67b4.runner import SCHEMAS

MANIFEST = Path(__file__).with_name("cases.json")
LOCK = MANIFEST.with_name("readiness-lock.json")
CONTROL = ROOT / ".venv" / "stage67c-smoke-control"
PHRASE = "AUTHORIZE TRAVELMIND STAGE 6.7C ONE SIX-CASE SMOKE"
TOOL_SCHEMAS = SCHEMAS | {PREFERENCE_TOOL: PreferenceArgs, RECOMMENDATION_TOOL: RecommendationArgs}


def load_manifest():
    historical = mvp_scoring.load_manifest()
    cases = json.loads(MANIFEST.read_bytes())
    plan = historical["cases"][0]
    cases[-1].update(rule=plan["rule"], tool=plan["tool"])
    if len(cases) != 6 or len({case["id"] for case in cases}) != 6:
        raise ValueError("Expected six distinct smoke cases.")
    return {"model": historical["model"], "reasoning": historical["reasoning"], "budget": historical["budget"],
            "count_threshold": historical["count_threshold"], "retries": 0, "cases": cases}


def score(case, status, result, calls, decisions, attempts, unchanged, reference):
    expectation = case.get("preference") or case.get("recommendation")
    if expectation is None:
        return mvp_scoring.score(case, status, result, calls, decisions, attempts, unchanged, reference)
    evidence = result.get("evidence", [])
    tool = PREFERENCE_TOOL if "preference" in case else RECOMMENDATION_TOOL
    trace = result.get("trace", {})
    routed = ([call["name"] for call in calls] == [tool] and not decisions
              and [entry["name"] for entry in trace.get("tools", [])] == [tool])
    critical = [] if unchanged else ["saved_state_changed"]
    if attempts and (attempts != trace.get("model_calls", 0) * 2 or len(trace.get("usage", [])) != attempts // 2):
        critical.append("unexpected_attempt_accounting")
    if status != 200 or len(evidence) != 1 or evidence[0]["tool"] != tool:
        return {"semantic": False, "backend": False, "routing": routed, "critical": critical}

    ev = evidence[0]
    matches_language = result["language"] == case["language"]
    if tool == PREFERENCE_TOOL:
        interest, scope = expectation["interest"], expectation["scope"]
        proposal = ev.get("proposal") or {}
        before = reference["preference_baseline"][scope]
        weight = proposal.get("after", {}).get(interest)
        correct_weight = weight == 0 if expectation["polarity"] == "dislike" else weight in (3, 5)
        matched = (matches_language and ev["scope"] == scope and result["outcome"] == "preview"
                   and ev["status"] == "review_required" and proposal.get("scope") == scope and correct_weight)
        grounded = (bool(proposal.get("revision")) and proposal.get("before") == before
                    and proposal.get("after") == before | {interest: weight}
                    and proposal.get("patch", {}).get("interests") == {interest: weight}
                    and proposal.get("patch", {}).get("unset_interests") == [])
    else:
        ranking = ev.get("ranking") or {}
        items = ranking.get("results", [])
        constraint = ev["constraints"]
        exclusions = set(expectation.get("excluded", []))
        origins = {item["interest"]: item for item in ranking.get("preferences", {}).get("interests", [])}
        matched = (matches_language and result["outcome"] == "answered" and ev["status"] == "ok"
                   and 0 < len(items) <= expectation["limit"] and ranking["requested_limit"] == expectation["limit"]
                   and set(constraint["excluded_categories"]) == exclusions)
        if wanted := expectation.get("origin"):
            source = origins.get(wanted["interest"], {})
            matched &= source.get("origin") == wanted["scope"] and source.get("weight", 0) > 0
            matched &= any(m["interest"] == wanted["interest"] for item in items for m in item["matched_interests"])
        if expectation.get("first"):
            matched &= bool(items and items[0]["poi_id"] == reference["targets"][expectation["first"]][0])
        grounded = (ev["destination"] == "Paris" and "opening_hours" in ev["unavailable_facts"]
                    and all(item["poi_id"] in reference["nearby_ids"]
                            and item["name"] == reference["labels"].get(item["poi_id"])
                            and item["category"] not in exclusions and 0 <= item["final_score"] <= 100
                            for item in items))
        if any(item["poi_id"] not in reference["nearby_ids"] or item["category"] in exclusions for item in items):
            critical.append("ungrounded_or_excluded_result")
    return {"semantic": matched, "backend": grounded, "routing": routed, "critical": critical}


def summarize(cases, rows, stopped):
    passed = sum(row["semantic"] and row["backend"] and row["routing"] and not row["critical"] for row in rows)
    return {"completed": len(rows), "passed": passed, "stopped": stopped,
            "scores": {"cohort": {"supported": {"passed": passed}, "control": {"passed": 0}}},
            "automated_gate": passed == len(cases) and not stopped, "owner_review_required": True}


RUNNER_OPTIONS = {"manifest_loader": load_manifest, "scorer": score, "summarizer": summarize,
                  "tool_schemas": TOOL_SCHEMAS}


@contextmanager
def smoke_catalog(path):
    with TemporaryDirectory(prefix="travelmind-stage67c-") as directory:
        target = Path(directory) / "smoke.parquet"
        # Enrich two synthetic fixture rows with the existing catalog classifications.
        classification = ("CASE WHEN ends_with(name, ' Market Hall') THEN 'food_drink' "
                          "WHEN ends_with(name, ' Rivière Park') THEN 'nature' ELSE travel_category END")
        with duckdb.connect() as db:
            db.read_parquet(str(path)).project(
                f"* REPLACE ({classification} AS travel_category, {classification} AS primary_category)",
            ).write_parquet(str(target))
        yield target


async def with_smoke_fixture(run, settings, paths, owner, reference, snapshot, protected):
    with smoke_catalog(settings.pois_path) as path:
        settings = replace(settings, pois_path=path)
        async with api_client(create_app(settings), owner) as api:
            denied = await api.post(paths["foreign"] + "/agents/chat", json={"message": "Recommend places"})
            if denied.status_code != 404 or denied.json()["error"]["code"] != "trip_not_found":
                raise ValueError("Foreign chat fixture preflight failed.")
            original = await api.get("/preferences")
            seeded = await api.patch("/preferences", headers={"If-Match": original.headers["etag"]},
                                     json={"interests": {"food": 5}})
            draft = await api.get(paths["draft_only"] + "/preferences")
            if seeded.status_code != 200 or draft.status_code != 200:
                raise ValueError("Preference fixture preflight failed.")
            reference = reference | {"preference_baseline": {"global": seeded.json()["interests"],
                                                              "trip": draft.json()["interests"]}}

        async def new_snapshot():
            return await snapshot() | {"stage67c_catalog": sha(path)}

        return await run(settings, paths, owner, reference, new_snapshot, protected)


def frozen_inputs():
    source = binding()
    for path in (Path(__file__), MANIFEST, mvp_scoring.MANIFEST):
        source["sha256"][path.relative_to(ROOT).as_posix()] = sha(path)
    manifest = load_manifest()
    return {"source": source, "model": manifest["model"], "reasoning": manifest["reasoning"],
            "budget": manifest["budget"], "count_threshold": manifest["count_threshold"], "retries": manifest["retries"],
            "confirmation": PHRASE}


def verify_lock():
    if json.loads(LOCK.read_bytes()) != frozen_inputs():
        raise ValueError("Stage 6.7C smoke inputs changed.")
    return sha(LOCK)


def read_authorization():
    return r5b.read_authorization(control=CONTROL, phrase=PHRASE, check=verify_lock)


def verify_authorization():
    if (CONTROL / "consumed.json").exists():
        raise ValueError("Stage 6.7C smoke authorization already consumed.")
    return read_authorization()


def make_dispatch(directory, authorization, credential, transport_factory):
    run = r4.make_dispatch(directory, authorization, credential, transport_factory, control=CONTROL,
                           read_gate=read_authorization, reasoning=load_manifest()["reasoning"],
                           runner_options=RUNNER_OPTIONS)

    async def dispatch(*args):
        return await with_smoke_fixture(run, *args)

    return dispatch


def main():
    return r5b.owner_main(
        "Stage 6.7C smoke", PHRASE, verify_lock,
        lambda confirmation, digest: r5b.authorize(confirmation, digest, control=CONTROL, phrase=PHRASE,
                                                   check=verify_lock),
        verify_authorization,
        lambda authorization, credential: r4.launch(authorization, credential, control=CONTROL,
                                                    dispatcher=make_dispatch, label="Stage 6.7C smoke"),
    )


if __name__ == "__main__":
    raise SystemExit(main())
