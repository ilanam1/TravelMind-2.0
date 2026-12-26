"""Structured destination admission and conservative occurrence eligibility."""

from dataclasses import dataclass
from pathlib import Path
import re

import duckdb

from backend.config import Settings
from evaluation.corpus_pilot.geographic_context import title_key
from evaluation.lexical_index.retrieval import AllowedOccurrence, require

VERSION = "travelmind.retrieval-context/1"
AREAS = ("region", "island", "geographic_area")
SCOPES = ("settlement", "district", "region", "country")
ORIGINS = ("trusted_trip", "explicit_query", "inferred", "evaluation_oracle")


@dataclass(frozen=True)
class Destination:
    scope: str
    identifier: str
    origin: str
    # Country accompanies accepted settlement, district or area identifiers only when supported.
    country: str | None = None


@dataclass(frozen=True)
class Context:
    scope: str
    origin: str
    targets: tuple[Destination, ...] = ()
    uncertainty: str = ""
    allow_broader: bool = False
    version: str = VERSION


def context_for(*, explicit=None, trip=None, inferred=None, oracle=None, destination_independent=False):
    """Preserve an explicit ambiguity rather than substituting the active trip."""
    require(oracle is None or all(v is None for v in (explicit, trip, inferred)),
            "Evaluation oracle is a separate input mode")
    if destination_independent:
        require(explicit is None and oracle is None, "Conflicting destination-independent request")
        return Context("global", "explicit_query")
    for source, origin in ((oracle, "evaluation_oracle"), (explicit, "explicit_query"),
                           (trip, "trusted_trip"), (inferred, "inferred")):
        if source is not None:
            require(source.origin == origin, "Context origin differs")
            return source
    return Context("unresolved", "inferred", uncertainty="No admitted destination")


@dataclass(frozen=True)
class OccurrenceLocation:
    """Independently verified structured fact supplied by a trusted upstream caller."""
    chunk_id: str
    destination: Destination
    basis: str


class Geography:
    def __init__(self, db, inventory):
        self.db = db
        self.db.execute("attach database ? as geo_source",
                        [Path(inventory).resolve().as_uri() + "?mode=ro"])
        self.db.executescript("""
            create temp table geo as select c.id,p.title,p.title_key,
                json_extract(c.payload,'$.scope') scope,
                case when json_extract(c.payload,'$.direct_disposition')='accepted'
                     then json_extract(c.payload,'$.direct_geonameid') end settlement,
                json_extract(c.payload,'$.district_parent_settlement.geonameid') parent,
                json_extract(c.payload,'$.country_context_code') country,
                json_extract(c.payload,'$.country_context_disposition') country_kind,
                json_extract(c.payload,'$.country_conflict') conflict
              from geo_source.context c join geo_source.pages p using(id) where p.namespace='0';
            create unique index temp.geo_id on geo(id);
            create index temp.geo_title on geo(title_key);
            create index temp.geo_settlement on geo(settlement);
            create index temp.geo_parent on geo(parent);
            create index temp.geo_country on geo(country);
            create temp table edge(child text, parent text, primary key(parent,child)) without rowid;
            insert or ignore into edge
                select c.id, json_extract(e.value,'$.page_id')
                  from geo_source.context c, json_each(c.payload,'$.parent_page_relationships') e
                 where json_extract(e.value,'$.disposition')='resolved'
                   and json_extract(e.value,'$.page_id') is not null;
            create temp table selected_page(id text primary key, reason text, evidence text) without rowid;
        """)

    @staticmethod
    def _country(row):
        if row["country_kind"] == "corroborated_claim" or (
            row["scope"] == "settlement" and row["settlement"] and row["country_kind"] == "claim_only"
        ):
            return row["country"]
        return None

    def _targets(self, rows, scope, origin):
        targets = set()
        for row in rows:
            if row["conflict"]:
                continue
            if scope == "settlement" and row["scope"] == scope:
                identifier = row["settlement"]
            elif scope == "country" and row["scope"] == scope:
                identifier = self._country(row)
            elif scope == "district" and row["scope"] == scope:
                identifier = row["id"] if row["parent"] else None
            elif scope == "region" and row["scope"] in AREAS:
                identifier = row["id"]
            else:
                continue
            if identifier:
                targets.add(Destination(scope, identifier, origin, self._country(row)))
        return targets

    def by_id(self, scope, identifier, origin):
        require(scope in SCOPES and origin in ORIGINS and isinstance(identifier, str),
                "Invalid structured destination")
        column = {"settlement": "settlement", "country": "country", "region": "id", "district": "id"}[scope]
        targets = self._targets(self.db.execute(f"select * from geo where {column}=?", [identifier]),
                                scope, origin)
        require(len(targets) == 1, "Destination ID lacks unique accepted geographic evidence")
        return next(iter(targets))

    def resolve(self, name, *, scope, origin, country=None, geonames=Settings.geonames_path):
        """Resolve an already extracted name. Exact registry aliases are settlement-only."""
        require(scope in SCOPES and origin in ORIGINS and isinstance(name, str) and len(name) <= 256,
                "Invalid destination name")
        require(country is None or isinstance(country, str) and re.fullmatch("[A-Z]{2}", country),
                "Invalid country code")
        rows = self.db.execute("select * from geo where title_key=? order by id", [title_key(name)])
        matches = {row for row in self._targets(rows, scope, origin)
                   if country is None or row.country == country}
        if scope == "settlement":
            # A registry homonym remains ambiguous even if only one place has a Wikivoyage page.
            with duckdb.connect(config={"threads": "1", "memory_limit": "128MB"}) as connection:
                aliases = connection.execute("""
                    select distinct trim(geonameid) from read_parquet(?)
                     where (? is null or upper(trim(country_code)) = ?)
                       and (lower(trim(name)) = ? or lower(trim(asciiname)) = ? or
                           list_contains(list_transform(string_split(coalesce(alternatenames,''), ','),
                                                        a -> lower(trim(a))), ?))
                     limit 2
                    """, [str(geonames), country, country, *([name.strip().lower()] * 3)]).fetchall()
            identifiers = {r[0] for r in aliases} | {row.identifier for row in matches}
            if len(identifiers) > 1:
                return Context("ambiguous", origin, uncertainty="Multiple exact settlement identities")
            if identifiers:
                try:
                    matches = {self.by_id(scope, next(iter(identifiers)), origin)}
                except ValueError:
                    matches = set()
                matches = {target for target in matches if country is None or target.country == country}
        if len(matches) == 1:
            return Context(scope, origin, tuple(matches))
        status = "ambiguous" if matches else "unresolved"
        return Context(status, origin, uncertainty="No unique accepted destination")

    def _pages(self, target, broader):
        identity = target.identifier
        if target.scope == "settlement":
            for row in self.db.execute("""select * from geo
                    where conflict=0 and ((scope='settlement' and settlement=?) or
                    (scope='district' and parent=?))""", (identity, identity)):
                if target.country and self._country(row) not in (None, target.country):
                    continue
                evidence = "direct_settlement" if row["scope"] == "settlement" else "district_parent"
                yield row["id"], evidence, "accepted settlement or district parent"
        elif target.scope == "district":
            yield identity, "district_parent", "requested district page with accepted settlement parent"
            has_local = self.db.execute("select 1 from occurrence where page_id=? limit 1", [identity]).fetchone()
            if broader and not has_local:
                for row in self.db.execute("""select p.id from geo d join geo p on p.settlement=d.parent
                        where d.id=? and p.conflict=0 and p.scope='settlement'""", [identity]):
                    yield row["id"], "tourism_hierarchy", "explicit broader district-parent context"
        elif target.scope == "country":
            for row in self.db.execute("select * from geo where country=? and conflict=0",
                                       [identity]):
                if self._country(row) == identity:
                    evidence = ("corroborated_country" if row["country_kind"] == "corroborated_claim"
                                else "direct_settlement")
                    yield row["id"], evidence, "accepted country context"
        else:
            # UNION removes cycles. A known cross-country edge does not propagate eligibility.
            for row in self.db.execute("""with recursive area(id) as (
                    select ? union select e.child from area a join edge e on e.parent=a.id
                      join geo g on g.id=e.child where g.conflict=0 and
                      (? is null or g.country is null or g.country=? or
                       g.country_kind not in ('corroborated_claim','claim_only')))
                    select id from area""", (identity, target.country, target.country)):
                yield row["id"], "tourism_hierarchy", "resolved tourism area; administrative containment unasserted"

    def allowed(self, context, facts=()):
        """Yield admitted chunk identities. None means an explicitly global request."""
        require(context.version == VERSION and context.origin in ORIGINS, "Context version or origin differs")
        if context.scope in ("global", "unresolved", "ambiguous"):
            require(not context.targets and not facts, "Unexpected IDs for this context scope")
            require(context.scope == "global" or context.uncertainty.strip(), "Missing geographic uncertainty")
            return None if context.scope == "global" else iter(())
        require(context.scope in (*SCOPES, "multiple") and
                1 <= len(context.targets) <= 8 and len(set(context.targets)) == len(context.targets)
                and all(t.scope in SCOPES for t in context.targets)
                and (len(context.targets) >= 2 if context.scope == "multiple" else
                     len(context.targets) == 1 and context.targets[0].scope == context.scope),
                "Invalid target cardinality or scope")
        self.db.execute("delete from selected_page")
        # Prefer a narrower context when multiple targets license the same occurrence.
        order = {"settlement": 0, "district": 0, "region": 1, "country": 2}
        for target in sorted(context.targets, key=lambda t: (order[t.scope], t.scope, t.identifier)):
            require(target.origin == context.origin and
                    self.by_id(target.scope, target.identifier, target.origin) == target,
                    "Destination bindings differ")
            self.db.executemany("insert or ignore into selected_page values (?,?,?)",
                ((page, reason, evidence) for page, evidence, reason in self._pages(target, context.allow_broader)))
        require(len(facts) <= 4096 and len({f.chunk_id for f in facts}) == len(facts),
                "Invalid occurrence-geography assignments")
        overrides = {}
        for fact in facts:
            require(fact.basis in ("verified_entity", "verified_passage") and self.db.execute(
                "select 1 from occurrence where chunk_id=?", [fact.chunk_id]).fetchone(),
                "Invalid trusted occurrence source")
            dest = fact.destination
            require(self.by_id(dest.scope, dest.identifier, dest.origin) == dest,
                    "Occurrence geography lacks accepted evidence")
            compatible = any((dest.scope, dest.identifier) == (t.scope, t.identifier) or
                (t.scope == "country" and dest.country == t.identifier) for t in context.targets)
            if dest.scope == "district":
                parent = self.db.execute("select parent from geo where id=?", [dest.identifier]).fetchone()[0]
                compatible = compatible or any(t.scope == "settlement" and t.identifier == parent
                                              for t in context.targets)
            # Unlike the article context, supplied occurrence-level facts supersede the page association.
            overrides[fact.chunk_id] = (AllowedOccurrence(fact.chunk_id, fact.basis,
                {"settlement": "direct_settlement", "district": "district_parent",
                 "region": "tourism_hierarchy", "country": "corroborated_country"}[dest.scope])
                if compatible else None)

        def rows():
            for cid, reason, evidence in self.db.execute("""select o.chunk_id,p.reason,p.evidence
                    from selected_page p cross join occurrence o indexed by on_page on p.id=o.page_id"""):
                if cid not in overrides:
                    yield AllowedOccurrence(cid, reason, evidence)
            yield from (record for record in overrides.values() if record is not None)
        return rows()
