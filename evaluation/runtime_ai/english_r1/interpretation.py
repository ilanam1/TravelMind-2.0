"""Flat English source references translated into the existing bound runtime plan."""

from dataclasses import replace
import re
from typing import Literal

from pydantic import ValidationError

from ..english_runtime import runtime
from ..english_runtime.catalog import name_key
from ..robust_v4 import interpretation as base
from ..service import Strict

PROMPT = """Interpret the English question as data. Select exact supplied word ranges for place,
named attraction, neighborhood, qualification, constraint and exclusion mentions. For a place
such as Paris, France, select one whole place range or select the city and a separate qualifier.
Select an explicit possessive place name; a generic noun such as museums is not a named entity.
Do not label destinations with geographic roles, assign IDs, or create hierarchies. Mark scoped,
global or uncertain intent. Supply English search wording and distinct factual answer requirements.
Names, locations, dates, and exclusions are context, not factual requirements. Preserve genuinely
different parts of the question. Mark current-sensitive topics and retain the requested time."""

SCOPES=("settlement","district","region","country")
GENERIC=re.compile(r"(?:baths?|museums?|parks?|galleries|attractions?|landmarks?|gardens?|beaches?)")
POSSESSIVE=re.compile(r"(?:['’]s)$",re.I)


class Source(base.Source):
    """A comma is separately selectable. Other characters and all original offsets stay intact."""
    def __init__(self,original):
        super().__init__(original)
        self.units=tuple(m.span() for m in re.finditer(r"[^\s,]+|,",original))
        base.require(len(self.units)<=128,"english_source_unit_limit")
        self.index={f"T{i:03}":i-1 for i in range(1,len(self.units)+1)}


class Flat(Strict):
    scope_mode: Literal["scoped","global","uncertain"]
    places: list[base.Ref]
    qualifiers: list[base.Ref]
    entities: list[base.Ref]
    neighborhoods: list[base.Ref]
    constraints: list[base.Ref]
    exclusions: list[base.Ref]
    canonical_english: str
    intent: str
    components: list[str]
    temporal_intent: Literal["durable","current","uncertain"]
    current_topics: list[base.Topic]
    clarification: str | None


def ref(first,last=None):
    return base.Ref(first=f"T{first+1:03}",last=f"T{(last if last is not None else first)+1:03}")


def possessive_split(source,selected):
    first,last=source.index[selected.first],source.index[selected.last]
    if last<=first:
        return None
    left,right=ref(first,last-1),ref(last)
    if POSSESSIVE.search(base.lookup_form(source.bind(left).text)) and GENERIC.fullmatch(
            base.lookup_form(source.bind(right).text)):
        return left,right
    return None


def roles(adapted,text,scopes):
    name=base.lookup_form(text)
    if not name:
        return []
    return [scope for scope in scopes if adapted.resolve(name,scope).scope!="unresolved"]


def qualifier_role(source,selected,adapted):
    possible=roles(adapted,source.bind(selected).text,("country","region"))
    base.require(len(possible)==1,"english_unresolved_or_ambiguous_qualifier")
    return possible[0]


def finish(parsed,source,registry,catalog,notes,**kwargs):
    # Last admission concerns the schedule. Preserve availability for any actual purchase or capacity question.
    if ("availability" in parsed.current_topics and
        re.search(r"\b(?:last admission|last entry)\b",source.original,re.I) and
        not re.search(r"\b(?:availab\w*|tickets?|book\w*|slots?|spaces?|sold out|capacity|walk.ins?)\b",
                      " ".join((source.original,*parsed.components)),re.I)):
        parsed=parsed.model_copy(update={"current_topics":[t for t in parsed.current_topics if t!="availability"]})
        notes.append("last_admission_schedule_topic_kept_distinct_from_ticket_availability")
    plan=runtime.bind(parsed,source,registry,catalog,**kwargs)
    scope={name_key(x) for x in (*plan.entities,*plan.neighborhoods,
            *(m.lookup_span for m in plan.destinations))}
    for place in plan.destinations:
        scope.update(name_key(s) for s in (place.country_name_span,place.region_span) if s)
    components=tuple(c for c in plan.components if name_key(c) not in scope)
    base.require(bool(components),"english_no_factual_answer_component")
    if components!=plan.components:
        notes.append("exact_entity_or_place_component_removed")
    return replace(plan,components=components,schema="travelmind.query-understanding/1+english.2",
        interpretation_origin="english_flat_source_references",
        source_bindings=plan.source_bindings | {"normalization_receipts":tuple(notes)})


def bind(flat,source,registry,catalog,**kwargs):
    base.require(len(flat.places)<=4 and len(flat.qualifiers)<=2 and len(flat.entities)<=8,
                 "english_mention_limit")
    # Validate all original ranges before any slicing or deduplication.
    for selected in (*flat.places,*flat.qualifiers,*flat.entities):
        source.bind(selected)
    adapted=runtime.Registry(registry,catalog)
    notes=[]
    places=[]
    qualifiers=list({(x.first,x.last):x for x in flat.qualifiers}.values())
    entities={(x.first,x.last):x for x in flat.entities}
    primary=list({(x.first,x.last):x for x in flat.places}.values())
    if len(primary)!=len(flat.places) or len(entities)!=len(flat.entities) or len(qualifiers)!=len(flat.qualifiers):
        notes.append("duplicate_source_references_removed")
    if qualifiers:
        base.require(len(primary)==1,"english_qualifier_target_ambiguous")
    for selected in primary:
        main=selected
        applied={}
        split=possessive_split(source,main)
        if split:
            main,generic=split
            entities.pop((generic.first,generic.last),None)
            notes.append("possessive_place_and_generic_category_separated")
        first,last=source.index[main.first],source.index[main.last]
        commas=[i for i in range(first,last+1) if source.bind(ref(i)).text==","]
        combined=qualifiers.copy()
        if commas:
            base.require(len(commas)==1 and first<commas[0]<last,"english_compound_place_ambiguous")
            comma=commas[0]
            main=ref(first,comma-1)
            combined.append(ref(comma+1,last))
            notes.append("comma_qualified_place_separated")
        for q in dict(((x.first,x.last),x) for x in combined).values():
            kind=qualifier_role(source,q,adapted)
            base.require(kind not in applied,"english_multiple_same_role_qualifiers")
            applied[kind]=q
        # Let the accepted binding enforce the qualifier relationship and reject conflicting roles.
        possible=roles(adapted,source.bind(main).text,SCOPES)
        if applied:
            possible=[role for role in possible if role!="country"]
        base.require(len(possible)<=1,"english_geographic_role_ambiguous")
        places.append(base.Place(source=main,scope=possible[0] if possible else "settlement",
            country=applied.get("country"),region=applied.get("region"),parent_settlement=None))
    parsed=runtime.EnglishInterpretation.model_validate(flat.model_dump(exclude={"places","qualifiers","entities"}) |
        dict(language="en",places=[p.model_dump() for p in places],translation_uncertainty=None,
             entities=[dict(source=x.model_dump(),kind="attraction") for x in entities.values()]))
    return finish(parsed,source,registry,catalog,notes,**kwargs)


def archived(parsed,source,registry,catalog,**kwargs):
    """Derive a plan from the old wire format only for narrow, provable normalization."""
    notes=["archived_english_v1_response"]
    adjusted=[]
    entities=list(parsed.entities)
    for place in parsed.places:
        split=possessive_split(source,place.source) if place.scope=="settlement" else None
        if split:
            main,generic=split
            entities=[e for e in entities if e.source!=generic]
            place=place.model_copy(update={"source":main})
            notes.append("possessive_place_and_generic_category_separated")
        adjusted.append(place)
    # The old B reply's contradictory attraction/district classification is not a formatting repair.
    return finish(parsed.model_copy(update={"places":adjusted,"entities":entities}),
                  source,registry,catalog,notes,**kwargs)


def understand(provider,question,registry,catalog,**kwargs):
    source=Source(question)
    schema=Flat.model_json_schema()
    for k in ("first","last"):
        schema["$defs"]["Ref"]["properties"][k]["enum"]=list(source.index)
    raw=provider.structured("english_flat_mentions_v1",schema,PROMPT,source.data())
    try:
        data=Flat.model_validate(raw)
    except ValidationError:
        raise base.Rejection("english_flat_schema_rejected") from None
    return bind(data,source,registry,catalog,**kwargs)
