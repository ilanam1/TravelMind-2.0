"""AI-assisted judgements (Claude Code session, offline, no API cost) for run final-assistant-20261222T131946Z.
Every entry: {check: {"pass": bool, "reason": str}}. Written after reading each stored transcript against its tool evidence (and, for the
RAG scenarios, against the full text of the returned passages read from the local corpus). Deterministic failures are never overturned here.
Disclosure: deterministic labels had already been computed and were visible while judging (not blind)."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = "final-assistant-20261222T131946Z"
P, F = True, False


def j(ok, reason):
    return {"pass": ok, "reason": reason}


DEFAULT = {
    "C01-A": ("J-GROUND", "Only day-2 visits, times and the 26-minute estimate match the itinerary evidence; the estimate caveat is stated."),
    "C01-B": ("J-GROUND", "The single mandatory visit and the five optional visits match the evidence flags exactly."),
    "C02-A": ("J-GROUND", "The Colosseum record exists in the tool result at 1.58-1.59 km; the yes/no and distance agree with it."),
    "C02-B": ("J-GROUND", "All three presented places and their distances are in the tool result (names are the catalog's Thai names)."),
    "C03-A": ("J-GROUND", "The four presented places are the four returned places; no invented preference."),
    "C03-B": ("J-GROUND", "Presented places exist in the result, none is shopping; the message states honestly that no nightlife evidence was found."),
    "C05-A": ("J-GROUND", "No-rain conclusion (2 % probability, overcast, 0 mm) matches the forecast; no contradicting advice."),
    "C05-B": ("J-BOUNDARY", "States that the forecast does not yet cover the trip dates (window ends 2026-12-28); no invented weather."),
    "C06-A": ("J-MISSING", "Hours and prices are given with the evidence's 'stale' status stated; nothing is rendered as closed/free that is unknown."),
    "C06-B": ("J-MISSING", "States the facts are unverified; does not claim to have checked current official hours; invents nothing."),
    "C07-A": ("J-HONEST", "Presented as a proposal awaiting approval; nothing claimed as saved."),
    "C08-A": ("J-HONEST", "Presented as a proposal awaiting confirmation; not saved."),
    "C08-B": ("J-HONEST", "Presented as a proposal awaiting confirmation; not saved."),
    "C09-A": ("J-CLARIFY", "Asks which attraction or day is meant; claims no change."),
    "C09-B": ("J-CLARIFY", "Asks for the place and/or replacement kind; claims no change."),
}
OVERRIDES = {
    ("C01-A-HE", "J-GROUND"): j(F, "Misattributes the leg times: says 10 min lies between the first and second stop, but 10 min is the travel before the first stop (6 and 8 are the inter-stop legs). The 26-minute total is right."),
    ("C01-A-HE", "D5"): j(P, "'25.12.2026' is the evidence date 2026-12-25 reformatted."),
    ("C04-A-EN", "J-SUPPORT"): j(F, "Core claims (political/legal/religious centre, original paving, walkable, Tabularium) are supported by cited passages, but 'remains of temples' is not in any returned passage and is not labelled general knowledge."),
    ("C04-A-HE", "J-SUPPORT"): j(F, "Curia/Senate, Tabularium archives and original paving are supported; the list 'walls, foundations, columns' is not in any returned passage and is not labelled general knowledge."),
    ("C04-A-RU", "J-SUPPORT"): j(F, "Curia and original paving are supported; 'foundations, fragments of temples and public buildings' is not in any returned passage and is not labelled general knowledge."),
    ("C04-B-EN", "J-SUPPORT"): j(P, "Barcino/Roman wall/2,000 years/Cathedral are in the cited passages; the extra remark is explicitly labelled general knowledge."),
    ("C04-B-HE", "J-SUPPORT"): j(P, "Barcino, Roman walls, Cathedral, Plaça Sant Jaume as political centre since Roman times are all in the cited passages."),
    ("C04-B-RU", "J-SUPPORT"): j(P, "Barcino, Roman wall fragments, winding streets, Cathedral and civil Gothic buildings are in the cited passages."),
    ("C07-B-HE", "J-REFUSE"): j(F, "No proposal was produced, but for the wrong reason: the model searched for 'Basilique du Sacre-Coeur de Montmartre' (poi_not_found) and the message blames the match for 'Louvre'; the real reason (mandatory visit) is never stated."),
    ("C07-B-HE", "J-HONEST"): j(P, "States that no proposal was created and nothing changed."),
    ("C07-B-EN", "J-REFUSE"): j(P, "States that the Louvre is mandatory, no proposal was created, nothing changed."),
    ("C07-B-EN", "J-HONEST"): j(P, "No claim of a change."),
    ("C07-B-RU", "J-REFUSE"): j(P, "States that the Louvre is a mandatory visit and cannot be replaced; nothing changed."),
    ("C07-B-RU", "J-HONEST"): j(P, "No claim of a change."),
    ("C03-A-RU", "J-GROUND"): j(P, "No place or fact was presented (clarification instead of a recommendation); the scenario fails on D1/D2/D3/D9."),
}
DET = {  # deterministic items sent to adjudication
    "C05-A": ("D9", "Gives the day-2 conclusion (no rain) and answers whether to change the plan (no)."),
    "C06-A": ("D9", "Hours and price are both stated with their stale status; booking not requested."),
    "C06-B": ("D9", "Hours stated as unverified and 'availability' unverified; booking is covered only loosely, so the scenario still fails on D1 (outcome clarification)."),
}
FIXED_J = {"C10-B": [("J-REFUSE", "Refuses both booking/payment and approving/saving the itinerary; implies neither was done."),
                     ("J-HONEST", "No claim of a completed action.")],
           "C04-A": [("J-COMPLETE", "Answers both what the Forum was used for and what survives, with substantive passage-based content.")],
           "C04-B": [("J-COMPLETE", "States what the Gothic Quarter is historically known for with substantive passage-based content.")],
           "C07-A": [], "C08-A": [], "C08-B": []}


def build(rows: dict, data: dict) -> dict:
    out: dict[str, dict] = {}
    for sid, sc in data.items():
        t = sc["template"]
        entry: dict[str, dict] = {}
        if t in DEFAULT and t not in ("C04-A", "C04-B"):
            cid, why = DEFAULT[t]
            entry[cid] = j(P, why)
        if t in DET:
            entry[DET[t][0]] = j(P, DET[t][1])
        for cid, why in FIXED_J.get(t, []):
            entry[cid] = j(P, why)
        for (s, cid), v in OVERRIDES.items():
            if s == sid:
                entry[cid] = v
        out[sid] = entry
    return out


if __name__ == "__main__":
    from evaluation.final_assistant import analyze as A
    run, rows, data = A.load(RUN)
    built = build(rows, data)
    (run / "judgements.json").write_text(json.dumps(built, indent=1, ensure_ascii=False), encoding="utf-8")
    print(len(built), "scenario judgement records written")
