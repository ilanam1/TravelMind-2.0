"""Offline local-evidence validation and routing, with an injectable semantic interface."""

from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from evaluation.chunking_pilot.core import chunk_id as sealed_chunk_id
from evaluation.chunking_readiness.embedding_r3.storage import fingerprint

QUERY_VERSION = "travelmind.query-understanding/1"
VERDICT_VERSION = "travelmind.evidence-verdict/1"
ROUTE_VERSION = "travelmind.answerability/1"
LOCAL = "LOCAL_EVIDENCE_SUFFICIENT"
WEB = "WEB_SEARCH_REQUIRED"
CLARIFY = "CLARIFICATION_REQUIRED"
INSUFFICIENT = "INSUFFICIENT_RELIABLE_EVIDENCE"
LIVE_TOPICS = frozenset({"prices","opening_hours","weather","transport_conditions","safety","legal_rules",
                         "availability","schedule","health"})
ORIGINS = frozenset({"untransformed","oracle_paired_english","caller_supplied","future_semantic_assessor"})


@dataclass(frozen=True)
class UnderstoodQuery:
    original: str
    language: str
    canonical_english: str | None = None
    entity_names: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    destination_ids: tuple[tuple[str, str], ...] = ()
    constraints: tuple[str, ...] = ()
    temporal_intent: str = "durable"
    current_topics: tuple[str, ...] = ()
    transformation_origin: str = "untransformed"
    translation_uncertainty: str | None = None
    clarification_reason: str | None = None
    schema: str = QUERY_VERSION


@dataclass(frozen=True)
class VerifiedEntityLocation:
    """Passed only by a trusted resolver with independently accepted identity evidence."""
    evidence_id: str
    catalog_id: str
    destination: tuple[str, str]
    provenance: str


@dataclass(frozen=True)
class Evidence:
    evidence_id: str
    chunk_id: str
    parent_id: str
    snapshot: str
    passage: str
    page_id: str
    revision: str
    url: str
    title: str
    attribution: str
    license: str
    article_geography: dict
    passage_location: str
    catalog_id: str | None
    freshness: dict
    deterministic_geography: str


@dataclass(frozen=True)
class PassageAssessment:
    evidence_id: str
    relevance: str
    geography: str
    support: str
    reason: str
    current_verification_required: bool = False
    conflicting: bool = False


@dataclass(frozen=True)
class JointAssessment:
    evidence_ids: tuple[str, ...]
    supported_claims: tuple[str, ...]
    missing_constraints: tuple[str, ...]
    compatible: bool
    reason: str


@dataclass(frozen=True)
class SemanticAssessment:
    passages: tuple[PassageAssessment, ...] = ()
    joint: JointAssessment | None = None


class SemanticAssessor(Protocol):
    def assess(self, query: UnderstoodQuery, evidence: tuple[Evidence, ...]) -> SemanticAssessment:
        """Assess passage meaning separately from retrieval rank. No retrieval scores are provided."""


def require(value, message):
    if not value:
        raise ValueError(message)


def numeric_id(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0


def destination_key(pair):
    if not isinstance(pair, tuple) or len(pair) != 2:
        return False
    scope, identifier = pair
    if scope == "country":
        return isinstance(identifier,str) and len(identifier) == 2 and identifier.isascii() and identifier.isupper()
    return scope in ("settlement","district","region") and numeric_id(identifier)


def project(row, query, trusted):
    chunk = row["chunk"]
    article = chunk["article"]
    page, revision, url = article["page_id"], article["revision"], article["source_url"]
    source = urlsplit(url)
    require(numeric_id(page) and numeric_id(revision) and source.scheme == "https" and
            source.netloc == "en.wikivoyage.org" and source.path == "/w/index.php" and
            parse_qs(source.query).get("oldid") == [revision] and article["attribution"] and article["license"]
            and article["title"], "invalid_pinned_citation")
    body = chunk["chunk_text"]
    start, end = chunk["body_start_cp"], chunk["body_end_cp"]
    require(isinstance(body,str) and body.strip() and type(start) is int and type(end) is int and
            0 <= start < end and end - start == len(body), "invalid_exact_passage")
    text_sha = sha256(body.encode()).digest()
    require(chunk["chunk_text_sha256"] == text_sha, "passage_digest_mismatch")
    parent_id, chunk_id = chunk["parent_occurrence_id"], chunk["chunk_id"]
    snapshot = chunk["snapshot_sha256"]
    require(isinstance(snapshot,bytes) and len(snapshot) == 32 and sealed_chunk_id(chunk) == chunk_id,
            "sealed_chunk_identity_mismatch")
    key = fingerprint([parent_id,start,end,text_sha.hex()])
    require(parent_id and chunk_id and row["candidates"] and all(
        (c.chunk_id,c.parent_id) == (chunk_id,parent_id) and
        (c.provenance_locator["page_id"],c.provenance_locator["revision"],c.provenance_locator["source_url"])
        == (page,revision,url) for c in row["candidates"]), "candidate_provenance_mismatch")
    geography = row["geography"]["source_page"]
    flags = chunk["freshness"]["source_flags"]
    require("country_conflict" in geography and isinstance(flags,(list,tuple)) and
            all(isinstance(flag,str) for flag in flags) and
            chunk["freshness"]["snapshot_evidence"] is True and
            chunk["freshness"]["independently_verified_live"] is False, "missing_source_restrictions")
    fact = trusted.get(key)
    if fact:
        require(fact.catalog_id and fact.catalog_id == chunk["catalog_id"] and
                destination_key(fact.destination) and fact.provenance.strip(), "trusted_fact_provenance_mismatch")
    if geography["country_conflict"] and not fact:
        deterministic = "uncertain"
    elif fact and query.destination_ids:
        if fact.destination in query.destination_ids:
            deterministic = "compatible"
        else:
            comparable = all(fact.destination[0] == t[0] for t in query.destination_ids)
            deterministic = "incompatible" if comparable else "uncertain"
    else:
        deterministic = "uncertain" if query.destination_ids else "not_applicable"
    return Evidence(key,chunk_id,parent_id,snapshot.hex(),body,page,revision,url,article["title"],article["attribution"],article["license"],
                    geography,row["passage_location"],chunk["catalog_id"],chunk["freshness"],deterministic)


def assess_local(query, local, assessor: SemanticAssessor | None = None, *,
                 verified_locations=(), verification_exhausted=False):
    """Validate provenance and route. Semantic assessment must be injected."""
    require(query.schema == QUERY_VERSION and query.original.strip() and query.language.strip()
            and query.transformation_origin in ORIGINS and
            (not query.canonical_english or query.transformation_origin != "untransformed")
            and set(query.current_topics) <= LIVE_TOPICS and query.temporal_intent in ("durable","current","uncertain")
            and all(destination_key(t) for t in query.destination_ids),
            "Invalid query-understanding contract")
    require(local["schema"] == "travelmind.local-retrieval/1" and len(local["evidence"]) <= 10,
            "Invalid local retrieval contract or collection size")
    context = local.get("context")
    context_scope = getattr(context,"scope",None)
    explicit_targets = tuple((t.scope,t.identifier) for t in getattr(context,"targets",()))
    require(all(destination_key(t) for t in explicit_targets), "Invalid retrieved context identity")
    if explicit_targets:
        require(not query.destination_ids or set(query.destination_ids) == set(explicit_targets),
                "Interpretation and retrieval destination differ")
        query = replace(query,destination_ids=explicit_targets)
    trusted = {f.evidence_id:f for f in verified_locations}
    require(len(trusted) == len(verified_locations), "Duplicate trusted entity-location facts")
    admitted = {}
    rejected = []
    for row in local["evidence"]:
        try:
            evidence = project(row,query,trusted)
            require(evidence.evidence_id not in admitted, "duplicate_evidence_identity")
            admitted[evidence.evidence_id] = evidence
        except (KeyError,TypeError,ValueError,AttributeError) as exc:
            rejected.append({"reason":str(exc)})
    assessable = {k:e for k,e in admitted.items() if e.deterministic_geography != "incompatible"}
    facts = assessor.assess(query,tuple(assessable.values())) if assessor and assessable else SemanticAssessment()
    semantic = {r.evidence_id:r for r in facts.passages}
    require(len(semantic) == len(facts.passages) and semantic.keys() <= assessable.keys() and
            all(r.relevance in ("relevant","irrelevant","uncertain") and
                r.geography in ("compatible","incompatible","uncertain","not_applicable") and
                r.support in ("none","partial","complete") and r.reason.strip()
                and type(r.current_verification_required) is bool and type(r.conflicting) is bool
                for r in semantic.values()), "Invalid semantic assessment binding")
    usable, complete, verdicts = set(), set(), []
    for key,e in admitted.items():
        row = semantic.get(key)
        provenance = dict(chunk_id=e.chunk_id,parent_id=e.parent_id,snapshot_sha256=e.snapshot,page_id=e.page_id,revision=e.revision,
                          source_url=e.url,title=e.title,attribution=e.attribution,license=e.license)
        geographic = "incompatible" if e.deterministic_geography == "incompatible" else (
            row.geography if row else e.deterministic_geography)
        unresolved_source_conflict = e.article_geography["country_conflict"] and key not in trusted
        if unresolved_source_conflict and geographic == "compatible":
            geographic = "uncertain"
        if geographic == "not_applicable" and query.destination_ids:
            geographic = "uncertain"
        relevant = row.relevance if row else "uncertain"
        support = row.support if row else "none"
        verified_needed = bool(row and row.current_verification_required)
        conflict = bool(row and row.conflicting or unresolved_source_conflict)
        if (relevant == "relevant" and support != "none" and geographic in ("compatible","not_applicable")
                and not verified_needed and not conflict):
            usable.add(key)
            if support == "complete":
                complete.add(key)
        verdicts.append(dict(schema=VERDICT_VERSION,evidence_id=key,provenance=provenance,
            deterministic_geography=e.deterministic_geography, geography=geographic, relevance=relevant,
            support=support, freshness=e.freshness, current_verification_required=verified_needed,
            conflicting=conflict, assessor_reason=row.reason if row else None))
    joint = facts.joint
    if joint:
        require(len(set(joint.evidence_ids)) == len(joint.evidence_ids) >= 2 and
                set(joint.evidence_ids) <= semantic.keys() and joint.reason.strip()
                and type(joint.compatible) is bool,
                "Joint support requires distinct assessed passages and explicit compatibility")
    joint_valid = bool(joint and joint.compatible and joint.supported_claims and not joint.missing_constraints
                       and set(joint.evidence_ids) <= usable)
    reason = query.clarification_reason
    if reason or context_scope == "ambiguous" or query.temporal_intent == "uncertain":
        state, causes = CLARIFY, [reason or "ambiguous_scope_or_temporal_intent"]
    else:
        causes = []
        if query.temporal_intent == "current" or query.current_topics or any(
            v["current_verification_required"] and v["relevance"] == "relevant" for v in verdicts):
            causes.append("current_verification_required")
        if any(v["conflicting"] and v["relevance"] == "relevant" for v in verdicts) or (joint and not joint.compatible):
            causes.append("conflicting_evidence")
        if not complete and not joint_valid:
            causes.append("insufficient_support" if admitted else "missing_or_invalid_local_evidence")
        state = (INSUFFICIENT if verification_exhausted else WEB) if causes else LOCAL
    return dict(schema=ROUTE_VERSION,route=state,reasons=causes,verdicts=verdicts,rejected=rejected,
        sufficient_evidence_ids=sorted(complete) if state == LOCAL else [],
        joint_evidence_ids=list(joint.evidence_ids) if state == LOCAL and joint_valid else [],
        semantic_assessor_injected=assessor is not None, current_topics=list(query.current_topics))
