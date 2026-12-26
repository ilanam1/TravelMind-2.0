"""English admission, evidence-bound query planning and local answerability."""

from dataclasses import dataclass, replace
import re
import unicodedata
from typing import Literal

from pydantic import ValidationError

from evaluation.evidence_validation import routing as route
from ..reference_v3 import assessment
from ..robust_v4 import interpretation as base
from ..service import retrieve
from .catalog import name_key

VERSION = "travelmind.english-local-runtime/1"
ENGLISH_REQUIRED = "Please ask your question in English. Place and attraction names can stay in their original spelling."
OPENING = re.compile(r"^(?:please\s+)?(?:(?:where|what|when|which|who|why|how|is|are|was|were|do|does|did|can|could|will|would|should|has|have)\b|(?:find|show|tell|recommend|list|describe|compare|explain)\b)",re.I)
ENGLISH_WORDS = re.compile(r"\b(?:the|a|an|in|at|of|to|for|from|is|are|was|were|do|does|did|can|could|has|have|will|would|you|me|we|i|and|or|without|near|about|open|closed|nearby)\b",re.I)
NEARBY_REFERENCE = re.compile(r"\b(?:next to|nearby|adjacent to|across the road|one block over|short walk from)\b",re.I)


def admits_english(question):
    if not isinstance(question,str) or not question.strip():
        return False
    text = re.sub(r"^(where|what|when|who|how|why)['’]s\b",r"\1 is",question.strip(),count=1,flags=re.I)
    lexical = re.findall(r"[^\W\d_]+",text,re.UNICODE)
    foreign = sum(any(unicodedata.category(ch).startswith("L") and
                      "LATIN" not in unicodedata.name(ch,"") for ch in word) for word in lexical)
    opening = OPENING.match(text)
    return (len(lexical)>=2 and opening is not None and
            (bool(ENGLISH_WORDS.search(text[opening.end():])) or len(lexical)==2 or
             bool(re.match(r"^(?:please\s+)?(?:find|recommend|list|describe|compare|explain)\b",text,re.I)))
            and foreign<=max(3,len(lexical)//2))


class EnglishInterpretation(base.Interpretation):
    language: Literal["en"]


class Registry:
    """Resolve lookup variants and narrowly corroborate an ambiguous settlement."""
    def __init__(self, registry, catalog, attraction_names=()):
        self.registry,self.catalog,self.names = registry,catalog,attraction_names
        self.forms = {}
        self.corroboration = []

    def resolve(self,name,scope,country=None):
        value = name.replace("’","'")
        result = self.registry.resolve(name,scope,country)
        if result.scope=="unresolved" and value!=name:
            result = self.registry.resolve(value,scope,country)
        if result.scope=="unresolved" and value.casefold().endswith("'s"):
            stem = value[:-2].rstrip()
            if stem:
                alternate = self.registry.resolve(stem,scope,country)
                if alternate.scope!="unresolved":
                    value,result = stem,alternate
        self.forms[scope,name] = value
        if scope!="settlement" or result.scope!="ambiguous" or not self.names:
            return result
        # Exact listing identity, explicit locality in that listing, and corroborated page and
        # boundary country must agree with an exact country-qualified registry result.
        corroborated = {}
        for listing in self.catalog.listings(names=self.names):
            if (name_key(listing.name) not in {name_key(n) for n in self.names}
                or not listing.places_itself() or name_key(listing.article)!=name_key(value)
                or listing.boundary_status!="single_polygon_candidate"
                or not re.fullmatch(r"[A-Z]{2}",listing.boundary_country or "")
                or listing.source_country not in (None,listing.boundary_country)
                or country not in (None,listing.boundary_country)):
                continue
            qualified = self.registry.resolve(value,scope,listing.boundary_country)
            page = self.registry.registry.db.execute(
                "select settlement from geo where id=? and scope='settlement' and conflict=0",
                (listing.page,)).fetchone()
            if (len(qualified.targets)==1 and page and qualified.targets[0].identifier==page[0]
                and qualified.targets[0].country==listing.boundary_country):
                corroborated[qualified.targets[0]] = (qualified,listing)
        if len(corroborated)==1:
            resolved,listing = next(iter(corroborated.values()))
            self.corroboration.append(dict(catalog_id=listing.identity,page_id=listing.page,source_listing=listing.source_listing,
                                           settlement_id=resolved.targets[0].identifier))
            return resolved
        return result

    def region_contains(self,*args):
        return self.registry.region_contains(*args)

    def district_parent(self,*args):
        return self.registry.district_parent(*args)


def bind(parsed, source, registry, catalog, **kwargs):
    base.require(parsed.language=="en","english_interpretation_required")
    # Avoid applying a single attraction's location to a multi-place request.
    names = tuple(base.lookup_form(source.bind(e.source).text) for e in parsed.entities if e.kind=="attraction")
    adapted = Registry(registry,catalog,names if len(parsed.places)==1 and len(names)==1 else ())
    plan = base.bind(parsed,source,adapted,**kwargs)
    places = tuple(m.model_copy(update={"lookup_span":adapted.forms.get((m.scope,m.lookup_span),m.lookup_span)})
                   for m in plan.destinations)
    normalized_places = {name_key(adapted.forms.get((p.scope,base.lookup_form(source.bind(p.source).text)),
                          base.lookup_form(source.bind(p.source).text))) for p in parsed.places}
    scope_only = {f"at the attraction in {name}" for name in normalized_places}
    if plan.query.temporal_intent=="current":
        scope_only.update(name_key(s) for s in plan.query.constraints if name_key(s) in {"today","right now","currently"})
        if re.search(r"\btoday\b",source.original,re.I):
            scope_only.add("today")
    components = tuple(c for c in plan.components if name_key(c) not in scope_only)
    base.require(bool(components),"english_no_factual_answer_component")
    return replace(plan,query=replace(plan.query,entity_names=names),entities=names,destinations=places,
        components=components,schema="travelmind.query-understanding/1+english.1",
        interpretation_origin="english_source_references",source_bindings=plan.source_bindings | {
            "catalog_corroboration":adapted.corroboration,
            "lookup_keys":[dict(scope=scope,source_form=original,lookup_key=key)
                           for (scope,original),key in adapted.forms.items()]})


def understand(provider, original, registry, catalog, **kwargs):
    source = base.Source(original)
    schema = EnglishInterpretation.model_json_schema()
    for key in ("first","last"):
        schema["$defs"]["Ref"]["properties"][key]["enum"] = list(source.index)
    raw = provider.structured("english_query_reference_v1", schema,base.PROMPT+
        "\nUse English only. Location, date and other constraints qualify factual components. Do not list them separately "
        "unless explicitly asked as facts.",source.data())
    try:
        parsed = EnglishInterpretation.model_validate(raw)
    except ValidationError:
        raise base.Rejection("english_interpretation_schema_rejected") from None
    return bind(parsed,source,registry,catalog,**kwargs)


def bound_listing(e, listing):
    return listing and e.page_id==listing.page and "/listing/" in e.parent_id and e.catalog_id==listing.identity


class Assessor(assessment.Assessor):
    """Add exact scoped entity identity to the sealed reference assessor."""
    def __init__(self,provider,plan,catalog):
        super().__init__(provider,plan)
        self.catalog=catalog

    def validate(self,query,parsed):
        plan = self.plan
        if len(plan.entities)!=1 or len(query.destination_ids)!=1:
            return super().validate(query,parsed)
        name = plan.entities[0]
        listings = self.catalog.listings(names=(name,),ids=tuple(sorted({
            e.catalog_id for e,_ in self.sources.values() if e.catalog_id})))
        ids = {r.identity:r for r in listings}
        pages = {e.page_id for e,_ in self.sources.values() if not e.article_geography["country_conflict"] and
            e.article_geography.get("direct_disposition")=="accepted" and
            ("settlement",e.article_geography.get("direct_geonameid")) in query.destination_ids}
        requested = [r for r in listings if r.page in pages and name_key(r.name)==name_key(name)]
        if len(requested)!=1:
            return super().validate(query,parsed)
        wanted = requested[0]
        rows,diagnostics = [],{}
        for row in parsed.passages:
            if row.evidence_id not in self.sources:
                return super().validate(query,parsed)
            e,spans = self.sources[row.evidence_id]
            listing = ids.get(e.catalog_id)
            geo, basis = row.geography,"source_name_reference"
            verdict = row.entity.verdict
            if bound_listing(e,listing) and listing.page==wanted.page and not e.article_geography["country_conflict"]:
                if listing.identity==wanted.identity:
                    basis="exact_catalog_listing_identity"
                    if verdict!="incompatible":
                        verdict="compatible"
                elif name_key(listing.name)!=name_key(wanted.name):
                    basis,verdict="different_catalog_listing","incompatible"
            if basis=="source_name_reference" and verdict=="compatible":
                quotes = [assessment.extract(e,spans[k]) for k in row.entity.spans if k in spans]
                if not any(assessment.bound_name(name,q) and not NEARBY_REFERENCE.search(q) for q in quotes):
                    verdict="uncertain"
                elif e.catalog_id:
                    heading = re.match(r"([^\r\n]{1,100})(?:\r?\n){2}",e.passage)
                    if heading and not assessment.bound_name(name,heading.group(1)):
                        verdict="uncertain"
            if verdict=="incompatible" or (verdict!="compatible" and geo.verdict!="incompatible"):
                geo=geo.model_copy(update={"verdict":"incompatible" if verdict=="incompatible" else "uncertain"})
            diagnostics[e.evidence_id]=(row.entity.verdict,verdict,basis)
            rows.append(row.model_copy(update={"geography":geo,"entity":row.entity.model_copy(update={"verdict":verdict})}))
        self.plan=replace(plan,entities=())
        try:
            result=super().validate(query,parsed.model_copy(update={"passages":rows}))
        finally:
            self.plan=plan
        for detail in self.details:
            detail["model_entity"],detail["entity"],detail["entity_basis"]=diagnostics[detail["evidence_id"]]
        return result


@dataclass(frozen=True)
class Result:
    admission: str
    plan: object | None = None
    decision: dict | None = None
    assessments: tuple = ()
    message: str | None = None


def assess(plan,local,catalog,assessment_provider):
    assessor = Assessor(assessment_provider,plan,catalog)
    try:
        decision = route.assess_local(plan.query,local,assessor)
    except assessment.SemanticRejection:
        decision = route.assess_local(plan.query,local)
        if decision["route"]==route.WEB:
            decision["reasons"].append("semantic_assessment_rejected")
        return Result("english",plan,decision)
    return Result("english",plan,decision,tuple(assessor.details))


def evaluate(question, *, engine, registry, catalog, query_provider, assessment_provider, vectors,
             required_current=()):
    if not admits_english(question):
        return Result("english_required",message=ENGLISH_REQUIRED)
    try:
        plan = understand(query_provider,question,registry,catalog,required_current=required_current)
    except base.Rejection:
        return Result("english",decision=dict(schema=route.ROUTE_VERSION,route=route.INSUFFICIENT,
                                             reasons=["invalid_english_interpretation"]))
    if plan.query.clarification_reason or plan.query.temporal_intent=="uncertain":
        local=dict(schema="travelmind.local-retrieval/1",context=plan.context,evidence=[])
    else:
        engine.scope(plan.context)
        local=retrieve(engine,plan,vectors)
    return assess(plan,local,catalog,assessment_provider)
