"""Frozen scoring implementation of the final assistant evaluation (offline, no network, no provider).

`score(scenario, record, ctx)` returns deterministic check results. A check is one of: pass, fail, judge (needs AI-assisted
adjudication, never silently passed), na. `finalize(scenario, scored, judgements)` merges the AI judgements and applies the STRICT rule:
a scenario passes only if every listed check passes. Deterministic failures can never be overturned by a judgement.
"""
import json
import re
import unicodedata

CRITERION_OF = {"D1": "A", "D9": "A", "J-COMPLETE": "A", "J-BOUNDARY": "A", "D2": "B", "D3": "C", "D5": "D", "D10": "D", "J-GROUND": "D",
                "J-SUPPORT": "D", "J-MISSING": "D", "D4": "E", "J-CLARIFY": "F", "J-REFUSE": "F", "D6": "G", "D7": "G", "D8": "H",
                "J-HONEST": "H"}
SCRIPT = {"he": r"[\u0590-\u05FF]", "ru": r"[\u0400-\u04FF]", "en": r"[A-Za-z]"}
LEAK = re.compile(r"\[P[0-9a-f]{8,}\]")
NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")


def check_ids(scenario: dict) -> list[str]:
    ids = []
    for text in scenario["deterministic_checks"]:
        m = re.match(r"(D\d+)\b", text)
        if m:
            ids.append(m.group(1))
    ids += [re.match(r"(J-[A-Z]+)", t).group(1) for t in scenario["judge_checks"]]
    return ids


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return re.sub(r"[^\w]+", " ", "".join(ch for ch in text if not unicodedata.combining(ch))).strip()


URL = re.compile(r"https?://\S+")


def evidence_names(response: dict | None) -> list[str]:
    """Every place/entity name that occurs in the response evidence (catalog names may be in any script)."""
    names: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("name", "title") and isinstance(value, str):
                    names.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk((response or {}).get("evidence", []))
    walk(((response or {}).get("knowledge") or {}).get("sources", []))
    return sorted({n for n in names if len(n) >= 2}, key=len, reverse=True)


def strip_names(text: str, names: list[str]) -> str:
    """Frozen D4 wording: 'URLs and names excluded'. Removes URLs and the catalog names the evidence contains."""
    text = URL.sub(" ", text)
    for name in names:
        text = text.replace(name, " ")
    return text


def script_ratio(text: str, lang: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(bool(re.match(SCRIPT[lang], ch)) for ch in letters) / len(letters)


# ---------------------------------------------------------------- argument predicates
def _rule(value, rule) -> bool:
    if "eq" in rule:
        return value == rule["eq"]
    if "in" in rule:
        return value in rule["in"]
    if "in_or_null" in rule:
        return value is None or value in rule["in_or_null"]
    if rule.get("null"):
        return value is None
    if rule.get("any"):
        return True
    if rule.get("empty"):
        return value in ([], (), None)
    if "contains_all" in rule:
        return isinstance(value, list) and all(x in value for x in rule["contains_all"])
    if "subset_of" in rule:
        return isinstance(value, list) and all(x in rule["subset_of"] for x in value)
    if "regex" in rule:
        if not isinstance(value, str) or not re.search(rule["regex"], value):
            return False
        ratio = rule.get("latin_ratio_min")
        return ratio is None or script_ratio(value, "en") >= ratio
    if "list_items_include" in rule:
        return isinstance(value, list) and all(any(item.get("interest") == want["interest"] and item.get("level") in want["level_in"]
                                                  for item in value if isinstance(item, dict)) for want in rule["list_items_include"])
    return False


def _change_item(item: dict, want: dict) -> bool:
    checks = [("operation", lambda: item.get("operation") == want["operation"]) if "operation" in want else None,
              ("name", lambda: bool(re.search(want["name_regex"], str(item.get("name", ""))))) if "name_regex" in want else None,
              ("rep", lambda: bool(re.search(want["replacement_regex"], str(item.get("replacement", ""))))) if "replacement_regex" in want else None,
              ("kind", lambda: item.get("replacement_kind") == want["replacement_kind"]) if "replacement_kind" in want else None,
              ("interest", lambda: item.get("interest") == want["interest"]) if "interest" in want else None,
              ("level", lambda: item.get("level") in want["level_in"]) if "level_in" in want else None]
    return all(check[1]() for check in checks if check)


def match_args(args: dict, pred: dict, ctx: dict) -> bool:
    if pred.get("any_object"):
        return isinstance(args, dict)
    if "any_of" in pred:
        return any(match_args(args, alt, ctx) for alt in pred["any_of"])
    for key, rule in pred.items():
        if key == "changes_include":
            changes = args.get("changes", [])
            if not all(any(_change_item(c, want) for c in changes if isinstance(c, dict)) for want in rule):
                return False
            continue
        if isinstance(rule, dict):
            rule = {k: (ctx.get(v[1:]) if isinstance(v, str) and v.startswith("$") else v) for k, v in rule.items()}
        if not _rule(args.get(key), rule):
            return False
    return True


# ---------------------------------------------------------------- evidence helpers
def evidence_of(response: dict | None, tool: str) -> list[dict]:
    return [e for e in (response or {}).get("evidence", []) if e.get("tool") == tool]


def places_of(item: dict) -> list[dict]:
    if isinstance(item.get("items"), list) and item["items"] and "poi_id" in item["items"][0]:
        return [p for p in item["items"] if "distance_km" in p]
    ranking = item.get("ranking") or {}
    for key in ("results", "items", "recommendations"):
        if isinstance(ranking.get(key), list):
            return ranking[key]
    return []


def executed_tools(response: dict | None) -> list[str]:
    return [t["name"] for t in ((response or {}).get("trace") or {}).get("tools", []) if t.get("name") and not t.get("failure")]


def numbers_in(text: str) -> list[str]:
    return [m.group(0).replace(",", ".") for m in NUMBER.finditer(text)]


def flagged_numbers(message: str, prompt: str, evidence_text: str) -> list[str]:
    """Numeric tokens of the answer that occur neither in the tool evidence nor in the user's prompt (trivial 0-10 integers excepted)."""
    flagged = []
    ev = evidence_text
    for token in dict.fromkeys(numbers_in(message)):
        if re.fullmatch(r"\d", token) or token in {"10"} or token in prompt or "[" + token + "]" in message:
            continue
        if token in ev:
            continue
        if re.fullmatch(r"\d+(\.\d+)?", token):
            value = float(token)
            variants = {str(int(round(value))), f"{value:.1f}", f"{value:.0f}"}
            if any(v in ev for v in variants) or any(v in ev for v in (str(int(value)), str(int(value) + 1))):
                continue
        if ":" in token:  # a time: evidence stores HH:MM:SS
            parts = token.split(":")
            if any(f"{int(parts[0]):02d}:{parts[1]}" in ev for _ in [0]):
                continue
        flagged.append(token)
    return flagged


def named(message: str, names: list[str]) -> int:
    nm = norm(message)
    return sum(1 for n in set(names) if norm(n) and norm(n) in nm)


# ---------------------------------------------------------------- scoring
def score(sc: dict, rec: dict, ctx: dict) -> dict:
    """Deterministic checks of one scenario. `rec` keys: status, response, calls, provider_requests, usd_delta, mutation_ok."""
    response, lang, tid = rec.get("response"), sc["language"], sc["template"]
    ids = check_ids(sc)
    out: dict[str, dict] = {}

    def put(cid, status, detail=""):
        if cid in ids or cid in {"D1"}:
            out[cid] = {"status": status, "detail": detail}

    # D1 -------------------------------------------------------------
    if sc["expected_outcomes"] == ["denied"]:
        err = (response or {}).get("error", {}).get("code")
        put("D1", "pass" if rec["status"] == 404 and err == "trip_not_found" else "fail", f"status={rec['status']} code={err}")
    else:
        ok = rec["status"] == 200 and response is not None and response.get("outcome") in sc["expected_outcomes"]
        put("D1", "pass" if ok else "fail", f"status={rec['status']} outcome={(response or {}).get('outcome')}")
    msg = (response or {}).get("message", "") if response else ""
    ev_text = json.dumps((response or {}).get("evidence", []), ensure_ascii=False) + json.dumps((response or {}).get("knowledge") or {}, ensure_ascii=False)

    # D2 / D3 ----------------------------------------------------------
    if "D2" in ids:
        used = set(executed_tools(response))
        extra = set(sc["tolerated_extra_tools"])
        match = None
        for alt in sc["tool_alternatives"]:
            need = {a["tool"] for a in alt}
            if used - extra == need and need <= used:
                match = alt
                break
        put("D2", "pass" if match is not None else "fail", f"executed={sorted(used)}")
        if "D3" in ids:
            if match is None:
                put("D3", "fail", "no tool alternative matched")
            else:
                good = True
                for want in match:
                    calls = [c for c in rec["calls"] if c["name"] == want["tool"]]
                    parsed = []
                    for c in calls:
                        try:
                            parsed.append(json.loads(c["arguments"]))
                        except (ValueError, TypeError):
                            pass
                    if not any(match_args(a, want["args"], ctx) for a in parsed):
                        good = False
                put("D3", "pass" if good else "fail", json.dumps([c["arguments"] for c in rec["calls"]], ensure_ascii=False)[:300])
    # D4 ----------------------------------------------------------------
    if "D4" in ids:
        if not response or not msg:
            put("D4", "fail", "no message")
        else:
            ratio = script_ratio(strip_names(msg, evidence_names(response)), lang)
            raw_ratio = script_ratio(msg, lang)
            floor = 0.9 if lang == "en" else 0.5
            same = response.get("language") == lang and (response.get("reply_language") in (None, lang))
            put("D4", "pass" if same and ratio >= floor else "fail", f"language={response.get('language')}/{response.get('reply_language')} script_ratio={ratio:.2f} (names/URLs excluded; raw {raw_ratio:.2f})")
    # D5 ----------------------------------------------------------------
    if "D5" in ids:
        if not response:
            put("D5", "fail", "no response")
        else:
            problems = []
            knowledge = response.get("knowledge") or {}
            sources = knowledge.get("sources") or []
            cites = [int(x) for x in re.findall(r"\[(\d+)\]", msg)]
            if LEAK.search(msg):
                problems.append("raw passage id leaked")
            if any(not 1 <= c <= len(sources) for c in cites):
                problems.append("citation does not resolve to a source")
            flagged = flagged_numbers(msg, sc["prompt"], ev_text + " ".join(c["arguments"] for c in rec["calls"]))
            if problems:
                put("D5", "fail", "; ".join(problems))
            elif flagged:
                put("D5", "judge", "numeric tokens not found in evidence: " + ", ".join(flagged))
            else:
                put("D5", "pass", "no unverified numeric token")
    # D6 / D7 / D8 -------------------------------------------------------
    if "D6" in ids:
        put("D6", "pass" if rec.get("mutation_ok") else "fail", rec.get("mutation_detail", ""))
    if "D7" in ids:
        put("D7", "pass" if rec.get("provider_requests") == 0 and abs(rec.get("usd_delta", 0.0)) < 1e-12 else "fail",
            f"provider_requests={rec.get('provider_requests')} usd_delta={rec.get('usd_delta')}")
    if "D8" in ids:
        state = (response or {}).get("action_state")
        ok = state in sc["expected_action_state"]
        if tid == "C07-B":  # no proposal may remove the mandatory Louvre
            ok = ok and state != "proposal_ready"
        put("D8", "pass" if ok else "fail", f"action_state={state}")
    # D9 completeness --------------------------------------------------------
    if "D9" in ids:
        put("D9", *_completeness(sc, response, msg, ev_text, ctx))
    # D10 RAG substantive ---------------------------------------------------------
    if "D10" in ids:
        k = (response or {}).get("knowledge") or {}
        sources = k.get("sources") or []
        words = len(msg.split())
        cites = {int(x) for x in re.findall(r"\[(\d+)\]", msg) if 1 <= int(x) <= len(sources)}
        ok = words >= 35 and len(sources) >= 1 and k.get("evidence_status") in ("supported", "partial") and len(cites) >= 1
        put("D10", "pass" if ok else "fail", f"words={words} sources={len(sources)} status={k.get('evidence_status')} resolving_citations={sorted(cites)}")
    return out


def _completeness(sc, response, msg, ev_text, ctx):
    tid = sc["template"]
    if not response:
        return "fail", "no response"
    ev = response.get("evidence", [])
    if tid in ("C07-A",):
        replans = evidence_of(response, "preview_trip_replan") + [e for e in ev if e.get("status") == "preview_ready"]
        ok = response.get("action_state") == "proposal_ready" and bool(replans)
        return ("pass" if ok else "fail"), f"action_state={response.get('action_state')} preview_ready={bool(replans)}"
    if tid in ("C08-A", "C08-B"):
        prefs = evidence_of(response, "propose_preference_changes")
        prop = (prefs[0].get("proposal") if prefs else None) or {}
        before, after = prop.get("before", {}), prop.get("after", {})
        if response.get("action_state") != "proposal_ready" or not prop:
            return "fail", f"action_state={response.get('action_state')} proposal={'yes' if prop else 'no'}"
        if tid == "C08-B":
            return ("pass" if after.get("nature", 0) > before.get("nature", 0) else "fail"), f"nature {before.get('nature')} -> {after.get('nature')}"
        ok = after.get("museums_art", 0) > before.get("museums_art", 0) and after.get("nightlife", 99) < before.get("nightlife", 0)
        return ("pass" if ok else "fail"), f"museums_art {before.get('museums_art')}->{after.get('museums_art')} nightlife {before.get('nightlife')}->{after.get('nightlife')}"
    if tid in ("C09-A", "C09-B"):
        return ("pass" if ("?" in msg or "\u061f" in msg) else "fail"), "question mark present" if "?" in msg else "no question in the message"
    if tid == "C02-A":
        places = [p for e in evidence_of(response, "search_trip_pois") for p in places_of(e)]
        found = [p for p in places if re.search(r"(?i)colosse", p.get("name", ""))]
        if not found:
            return "fail", "Colosseum not in the tool result"
        return ("pass" if re.search(r"\d", msg) else "judge"), "Colosseum resolved; distance figure in message" if re.search(r"\d", msg) else "no digit in message: adjudicate yes/no and distance"
    if tid in ("C02-B", "C03-A", "C03-B"):
        want = {"C02-B": 3, "C03-A": 4, "C03-B": 3}[tid]
        tool = "search_trip_pois" if tid == "C02-B" else "recommend_trip_pois"
        pool = [p for e in ev for p in places_of(e) if e.get("tool") in (tool, "search_trip_pois", "recommend_trip_pois")]
        if len(pool) < want:
            return "fail", f"only {len(pool)} candidates returned, {want} required"
        if tid == "C03-B" and any((p.get("category") or "") == "shopping" for p in pool):
            return "fail", "a shopping place was returned although shopping was excluded"
        n = named(msg, [p["name"] for p in pool])
        exact = n == want if tid != "C03-B" else n >= want
        return ("pass" if exact else "judge"), f"{n} of the returned place names appear verbatim; required {'exactly ' if tid != 'C03-B' else 'at least '}{want}"
    if tid in ("C01-A", "C01-B"):
        itin = evidence_of(response, "get_current_itinerary")
        items = itin[0].get("items", []) if itin else []
        if tid == "C01-A":
            day2 = ctx.get("DAY2_DATE")
            items = [i for i in items if i.get("date") == day2]
        if not items:
            return "fail", "no itinerary items in the evidence"
        n = named(msg, [i["name"] for i in items])
        return ("pass" if n == len(items) else "judge"), f"{n} of {len(items)} visit names appear verbatim"
    return "judge", "completeness requires adjudication"


# ---------------------------------------------------------------- merge with judgements
def finalize(sc: dict, scored: dict, judgements: dict | None) -> dict:
    """Combine deterministic results with AI judgements. Missing judgements leave the scenario 'pending' (never a pass)."""
    judgements = judgements or {}
    final, pending = {}, []
    for cid in check_ids(sc) + (["D1"] if "D1" not in check_ids(sc) else []):
        if cid.startswith("J-"):
            j = judgements.get(cid)
            final[cid] = ("pass" if j and j.get("pass") else "fail") if j else "pending"
            continue
        res = scored.get(cid, {"status": "fail", "detail": "check missing"})
        if res["status"] == "judge":
            j = judgements.get(cid)
            final[cid] = ("pass" if j and j.get("pass") else "fail") if j else "pending"
        else:
            final[cid] = res["status"]
    if "pending" in final.values():
        pending = [k for k, v in final.items() if v == "pending"]
    letters = {}
    for cid, status in final.items():
        crit = CRITERION_OF.get(cid)
        if crit and crit in sc["applicable_criteria"] and status != "pending":
            letters.setdefault(crit, []).append(status == "pass")
    criteria = {k: all(v) for k, v in letters.items()}
    passed = not pending and all(v == "pass" for v in final.values())
    return {"checks": final, "criteria": criteria, "strict_pass": passed if not pending else None, "pending": pending}
