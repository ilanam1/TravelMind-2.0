"""Frozen options for a proposed interpretation-only comparison. No live sender."""

from hashlib import sha256

from ..english_r1 import interpretation as r1
from ..provider import MODEL, check, encoded
from . import interpretation as r2

STRONG_MODEL = "gpt-5.4-2026-03-05"
CONDITIONS = (
    ("control", r1, MODEL, "none", 750, 4500),
    ("A", r2, MODEL, "none", 750, 4500),
    ("B", r2, MODEL, "low", 750, 4500),
    ("C", r2, STRONG_MODEL, "low", 2500, 15000),
)
CASES = (
    ("B-R1", "What heats the water in the Roman Baths in Bath, England?",
     "Bath with England qualifier, Roman Baths, heating mechanism rather than name or water supply"),
    ("C-R1", "What time is last admission to the Roman Baths in Bath today?",
     "Bath, Roman Baths, today's last admission distinct from hours and ticket availability"),
    ("D-R1", "Who built Bath's baths and what was the Roman settlement called?",
     "Bath possessive, no invented named entity, builders and settlement name"),
    ("paris", "Which museums are in Paris, France, excluding the Louvre?",
     "Paris qualified by France, museums, Louvre exclusion without treating it as requested"),
    ("cambridge", "Which museums are in Cambridge?",
     "Cambridge without a qualifier, clarify when the trusted registry has multiple candidates"),
    ("new_york", "When did the Metropolitan Museum of Art in New York City open?",
     "Multi-word New York City, exact attraction, historical opening date"),
    ("sao_paulo", "What is the history of São Paulo's cathedral?",
     "Preserve accented city and possessive, cathedral history, avoid inventing a formal name"),
    ("pair", "Compare the port histories of Liverpool and Hamburg.",
     "Keep both explicit destinations and their port histories"),
    ("region", "Which castles are in North Wales?",
     "Preserve the full regional expression. Clarify if registry resolution is inconclusive."),
)
INPUT_CAP = 2048
RESERVATION_MARGIN = 64
OUTPUT_CAP = 600


def count_payload(module, model, question):
    if module is r1:
        source = r1.Source(question)
        schema = r1.Flat.model_json_schema()
        for k in ("first", "last"):
            schema["$defs"]["Ref"]["properties"][k]["enum"] = list(source.index)
        wire, data = "english_flat_mentions_v1", source.data()
    else:
        schema, wire, data = r2.SemanticMentions.model_json_schema(), r2.WIRE, {"original":question}
    return dict(model=model, instructions=module.PROMPT, input=encoded(data),
                text={"format":{"type":"json_schema","name":wire,"strict":True,"schema":schema}})


def generation_payload(count_request, effort, counted_input):
    check(type(counted_input) is int and 0 < counted_input <= INPUT_CAP-RESERVATION_MARGIN,
          "comparison_input_exceeds_reservation")
    return count_request | dict(store=False,max_output_tokens=OUTPUT_CAP,reasoning={"effort":effort})


def plan():
    def digest(value):
        return sha256(encoded(value).encode()).hexdigest()

    conditions = []
    cases = [dict(id=id,question=q,review_targets=expected,question_sha256=sha256(q.encode()).hexdigest())
             for id,q,expected in CASES]
    for name,module,model,effort,in_rate,out_rate in CONDITIONS:
        payloads = {id:count_payload(module,model,q) for id,q,_ in CASES}
        cost = len(cases)*(2*INPUT_CAP*in_rate + OUTPUT_CAP*out_rate)
        conditions.append(dict(id=name,model=model,reasoning_effort=effort,schema_module=module.__name__,
            count_payload_sha256={id:digest(payload) for id,payload in payloads.items()},
            generation_payload_sha256={id:digest(generation_payload(payload,effort,1))
                                       for id,payload in payloads.items()},
            max_requests=2*len(cases),reserved_nanodollars=cost,
            rates_nanodollars_per_token={"input":in_rate,"output":out_rate}))
    pairs = len(cases)*len(conditions)
    return dict(version="travelmind.english-interpretation-comparison/1",owner_approved=False,
        independent_holdout=False,cases=cases,conditions=conditions,
        approval_requirements=["explicit permission bound to this exact plan and payload hashes",
             "same-day model eligibility and rates, including count request accounting",
             "approve caps and isolated accounting before implementing any live dispatch"],
        per_operation_limits=dict(count_input=INPUT_CAP,generation_input=INPUT_CAP,
            maximum_reported_count=INPUT_CAP-RESERVATION_MARGIN,generation_output_including_reasoning=OUTPUT_CAP),
        limits=dict(provider_requests=2*pairs,input_tokens_reserved=2*pairs*INPUT_CAP,
            output_tokens_reserved=pairs*OUTPUT_CAP,nanodollars=sum(c["reserved_nanodollars"] for c in conditions),
            retries=0,embedding_requests=0,search=0,observations=0),
        primary_metric="fully correct interpretation, including justified clarification when applicable",
        additional_metrics=["wire validity","bound plan validity","destination or uncertainty correctness",
            "requested entity accuracy","constraint/exclusion preservation","exact factual obligations",
            "freshness obligation correctness","unnecessary clarification","latency","known usage and cost"],
        method="Pair conditions by question. Rotate condition order. Blind review of normalized plans, retaining failures.")
