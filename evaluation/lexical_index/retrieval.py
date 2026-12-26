"""Read-only FTS5 and exact dense retrieval over explicit occurrence sets."""

from dataclasses import dataclass
from itertools import groupby, islice
from pathlib import Path
import sqlite3

from evaluation.exact_retrieval import store as exact
from . import index

GEO = {"direct_settlement","district_parent","corroborated_country","tourism_hierarchy","point_only",
       "unknown","ambiguous","conflicting"}
require = index.require


@dataclass(frozen=True)
class AllowedOccurrence:
    chunk_id: str
    reason: str
    evidence_type: str


@dataclass(frozen=True)
class Candidate:
    chunk_id: str
    input_key: str
    parent_id: str
    channel: str
    raw_score: float
    rank: int
    eligibility_reason: str
    geographic_evidence_type: str
    provenance_locator: dict
    freshness_restrictions: dict


def expression(text, *, phrase=False):
    """Tokenize literal text before quoting tokens as FTS MATCH operands."""
    if not isinstance(text,str) or len(text)>4096:
        return ""
    words=index.normalized(text).split()
    if not words or len(words)>64:
        return ""
    if phrase:
        return '"'+" ".join(words)+'"'
    return " OR ".join('"'+word+'"' for word in dict.fromkeys(words))


def limits(k,cap):
    require(type(k) is int and 1<=k<=1000 and type(cap) is int and 1<=cap<=k,
            "Invalid result or occurrence limit")


class Retrieval:
    def __init__(self, reader, directory=index.OUT):
        self.reader=reader
        self.directory=directory
        self.db=None
        self.scoped=False

    def __enter__(self):
        file=self.directory/"lexical.sqlite"
        if self.directory==index.OUT:
            index.verify()
        self.db=sqlite3.connect(file.resolve().as_uri()+"?mode=ro",uri=True)
        self.db.row_factory=sqlite3.Row
        try:
            self.db.executescript("""pragma temp_store=FILE;
                create temp table allowed(chunk_id text primary key,reason text,evidence_type text) without rowid;""")
            for name, db in (("locations",self.reader.db),("ledger",self.reader.ledger)):
                path=db.execute("pragma database_list").fetchone()[2]
                self.db.execute(f"attach database ? as {name}",[Path(path).resolve().as_uri()+"?mode=ro"])
        except Exception:
            self.db.close()
            raise
        return self

    def __exit__(self,*args):
        self.db.close()

    def scope(self, allowed=None):
        """Install an explicit scope. None is global and an empty iterable permits nothing."""
        def values():
            for record in allowed:
                require(isinstance(record,AllowedOccurrence) and record.chunk_id and record.reason
                        and record.evidence_type in GEO,"Invalid explicit occurrence scope evidence")
                yield record.chunk_id,record.reason,record.evidence_type
        with self.db:
            self.db.execute("delete from allowed")
            if allowed is not None:
                self.db.executemany("insert into allowed values (?,?,?)",values())
                require(not self.db.execute("""select 1 from allowed a left join occurrence o using(chunk_id)
                    where o.chunk_id is null limit 1""").fetchone(),"Explicit scope contains an unknown occurrence")
        self.scoped=allowed is not None

    def _lexical_hits(self,text, *, k, phrase, max_per_input):
        limits(k,max_per_input)
        match=expression(text,phrase=phrase)
        if not match:
            return []
        join=("join allowed a using(chunk_id)" if self.scoped else "")
        evidence=("a.reason, a.evidence_type" if self.scoped else "'unscoped', 'unknown'")
        query=f"""select o.*, bm25(search,1.0,1.0,1.0,1.0) score, {evidence}
             from search join occurrence o on search.rowid=o.rowid {join}
             where search match ? order by score,o.chunk_id"""
        counts={}
        result=[]
        for row in self.db.execute(query,[match]):
            key=row["input_key"]
            if counts.get(key,0)>=max_per_input:
                continue
            counts[key]=counts.get(key,0)+1
            result.append((row,len(result)+1,row["score"],row[-2],row[-1]))
            if len(result)==k:
                break
        return result

    def lexical(self,text,*,k=10,phrase=False,max_per_input=1):
        return [self._candidate(row,rank,score,"lexical",reason,geo)
                for row,rank,score,reason,geo in self._lexical_hits(
                    text,k=k,phrase=phrase,max_per_input=max_per_input)]

    def _candidate(self,row,rank,score,channel,reason,geo):
        current=self.reader._metadata(row)
        article=current["article"]
        require((row["page_id"],row["revision"])==(article["page_id"],article["revision"]),
                "Retrieval source provenance differs")
        return Candidate(row["chunk_id"],row["input_key"],row["parent_id"],channel,float(score),rank,reason,geo,
                         dict(part=row["part"],row_group=row["row_group"],row_offset=row["row_offset"],
                              page_id=row["page_id"],revision=row["revision"],source_url=article["source_url"],
                              title=article["title"],section_path=article["section_path"],
                              attribution=article["attribution"],license=article["license"],
                              geography_ref=current["geography"]["evidence_ref"],catalog_id=current["catalog_id"]),
                         current["freshness"])

    def evidence(self, candidate):
        """Fetch original chunk text and typed geography using accepted locators."""
        chunk=self.reader.chunk(candidate.chunk_id)
        require(chunk is not None and chunk["input_key"]==candidate.input_key and
                chunk["parent_occurrence_id"]==candidate.parent_id,"Candidate differs from source evidence")
        return {"chunk":chunk,"geography":self.reader.geography(chunk)}

    def eligible_locations(self):
        require(self.scoped,"Dense scoped search requires explicit eligible occurrences")
        cursor=self.db.execute("""with eligible as (
            select distinct input_key from allowed join occurrence using(chunk_id))
            select i.key,coalesce(v.job,'pilot') job,coalesce(v.shard,i.pilot_shard) shard,
                   coalesce(v.vector_row,i.pilot_row) vector_row from eligible z
            join locations.inputs i on z.input_key=i.key
            left join ledger.vectors v on i.key=v.input_key
            order by job,shard,vector_row""")
        yield from cursor

    def scoped_blocks(self,block_rows):
        require(type(block_rows) is int and 1<=block_rows<=exact.BLOCK_MAX,"Invalid bounded dense block size")
        for location,values in groupby(self.eligible_locations(),key=lambda row:(row["job"],row["shard"])):
            shard=self.reader.shard_lookup.get(location)
            require(shard is not None,"Missing scoped vector shard")
            ordered=self.reader._keys(shard)
            matrix=self.reader._array(shard)
            while batch:=list(islice(values,block_rows)):
                indices=[r["vector_row"] for r in batch]
                keys=[r["key"] for r in batch]
                require(all(type(i) is int and 0<=i<len(ordered) and key==ordered[i]
                            for i,key in zip(indices,keys,strict=True)),"Scoped key or shard offset differs")
                yield keys,matrix[indices]
            del matrix

    def dense_hits(self,vector,model,*,k=10,block_rows=4096):
        require(exact.windows_memory()>=exact.MIN_RAM,"Insufficient RAM for the bounded dense scan")
        eligible=self.db.execute("""select count(*),count(distinct input_key)
            from allowed join occurrence using(chunk_id)""").fetchone()
        hits,count=exact.exact(self.scoped_blocks(block_rows),vector,model,k)
        require(count==eligible[1],"Scoped dense scan omitted an eligible key")
        return hits,dict(occurrences=eligible[0],unique_keys=eligible[1],vectors_scored=count)

    def expand_dense(self,hits,*,k,max_per_input):
        limits(k,max_per_input)
        require(self.scoped and len({h.key for h in hits})==len(hits),"Dense expansions require unique scoped input keys")
        result=[]
        after={h.key:"" for h in hits}
        for _ in range(max_per_input):
            for rank,hit in enumerate(hits,1):
                if len(result)==k:
                    return result
                row=self.db.execute("""select o.*,a.reason,a.evidence_type from occurrence o
                    join allowed a using(chunk_id) where o.input_key=? and o.chunk_id>?
                    order by o.chunk_id limit 1""",[hit.key,after[hit.key]]).fetchone()
                if row is not None:
                    after[hit.key]=row["chunk_id"]
                    result.append(self._candidate(row,rank,hit.score,"dense",row["reason"],row["evidence_type"]))
        return result

    def dense(self,vector,model,*,k=10,block_rows=4096,max_per_input=1):
        hits,coverage=self.dense_hits(vector,model,k=k,block_rows=block_rows)
        return self.expand_dense(hits,k=k,max_per_input=max_per_input),coverage


def page_scope(reader, adapter, *, country=None, settlement=None):
    """Benchmark-only explicit scopes from accepted page records."""
    import json
    require(bool(country)^bool(settlement),"Supply one typed geography value")
    for page,payload in reader.inventory.execute("select id,payload from context order by id"):
        g=json.loads(payload)
        if g["country_conflict"]:
            continue
        if country and (g["country_context_code"]==country and g["country_context_disposition"]=="corroborated_claim"):
            evidence="corroborated_country"
        elif settlement and g["scope"]=="settlement" and g["direct_disposition"]=="accepted" and g["direct_geonameid"]==settlement:
            evidence="direct_settlement"
        else:
            continue
        for row in adapter.db.execute("select chunk_id from occurrence where page_id=? order by chunk_id",[page]):
            yield AllowedOccurrence(row[0],"technical accepted page scope",evidence)
