"""Source-preserving chunk boundaries, tokenizer and Arrow contract."""
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
import json

import pyarrow as pa
import regex


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def hash_text(value):
    return sha256(value.encode()).digest()


class TokenCounter:
    def __init__(self, asset):
        from tokenizers import Tokenizer
        self.tokenizer = Tokenizer.from_file(str(asset))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        release = version("tokenizers")
        self.identity = dict(identifier="FacebookAI/xlm-roberta-base-local-provisional",
                             version=release+"+travelmind-adapter.1",asset_sha256=sha256(asset.read_bytes()).digest(),
                             options_sha256=sha256(canonical(dict(package=version("tokenizers"),
                                 adapter="travelmind-adapter.1",
                                 specials="asset_post_processor_for_inputs",body="no_specials",
                                 truncation=False,padding=False))).digest())

    def count(self, text, *, special=True):
        return len(self.tokenizer.encode(text, add_special_tokens=special).ids)


class BudgetError(ValueError):
    pass


PARAGRAPH = regex.compile(r"\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*")
LIST_ITEM = regex.compile(r"(?m)^[ \t]*[*#;:]")
SENTENCE = regex.compile(r"[.!?。！？؟]+[”’\"')\]]*(?:\s+|(?=[^\x00-\x7f])|$)")
ABBREVIATION = regex.compile(r"(?i)(?:\b(?:mr|mrs|ms|dr|prof|st|vs|etc|sr|jr|no|fig)|\b\p{L}|(?:\p{L}\.){2,})\.$")
SPACE = regex.compile(r"\s+")
GRAPHEME = regex.compile(r"\X")


def intervals(text, start, end, level):
    segment = text[start:end]
    if level == 0:
        cuts = [m.end() for m in PARAGRAPH.finditer(segment)]
        # Pair a paragraph ending with a lead-in colon with the following list.
        cuts = [p for p in cuts if not (segment[:p].rstrip().endswith(":") and LIST_ITEM.match(segment[p:]))]
    elif level == 1:
        cuts = [m.start() for m in LIST_ITEM.finditer(segment) if m.start()][1:] if not LIST_ITEM.match(segment) else [
            m.start() for m in LIST_ITEM.finditer(segment) if m.start()]
    elif level == 2:
        cuts = []
        for match in SENTENCE.finditer(segment):
            mark = match.start()
            if segment[mark]=="." and (ABBREVIATION.search(segment[max(0,mark-28):mark+1])
                or "://" in segment[mark- min(mark,60):mark+1].split()[-1]):
                continue
            cuts.append(match.end())
    else:
        cuts = [m.end() for m in SPACE.finditer(segment)]
    boundaries = [start]+[start+p for p in cuts if 0<p<len(segment)]+[end]
    return zip(boundaries,boundaries[1:])


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    core_start: int
    boundary: str


def split(text, counter, cap, overlap=0):
    kinds = ("paragraph","list_item","sentence","whitespace","grapheme")
    safe = {0, *(m.end() for m in GRAPHEME.finditer(text))}

    def units(start,end,level,kind):
        if counter.count(text[start:end])<=cap:
            yield start,end,kind
        elif level<4:
            cuts = [start]+[b for _,b in intervals(text,start,end,level) if b in safe]
            for a,b in zip(cuts,cuts[1:]):
                yield from units(a,b,level+1,kinds[level] if (a,b)!=(start,end) else kind)
        else:
            # Bounded-prefix search, with exact serialized-input checks at every candidate.
            boundaries = [start]+[m.end() for m in GRAPHEME.finditer(text,start,end)]
            i=0
            while i<len(boundaries)-1:
                lo=i+1
                if counter.count(text[boundaries[i]:boundaries[lo]])>cap:
                    raise BudgetError(f"Indivisible grapheme at {boundaries[i]} exceeds cap {cap}")
                hi=min(len(boundaries)-1,i+2)
                while hi<len(boundaries)-1 and counter.count(text[boundaries[i]:boundaries[hi]])<=cap:
                    lo=hi
                    hi=min(len(boundaries)-1,i+2*(hi-i))
                while lo<hi:
                    mid=(lo+hi+1)//2
                    if counter.count(text[boundaries[i]:boundaries[mid]])<=cap:
                        lo=mid
                    else:
                        hi=mid-1
                yield boundaries[i],boundaries[lo],"grapheme"
                i=lo

    packed=[]
    for a,b,kind in units(0,len(text),0,"whole"):
        # Whitespace-only atoms can attach to neighboring text in the pack.
        if packed and counter.count(text[packed[-1][0]:b])<=cap:
            packed[-1][1:]=[b,kind,a]
        else:
            packed.append([a,b,kind,a])
    result=[]
    for i,(a,b,kind,_) in enumerate(packed):
        if not text[a:b].strip():
            raise BudgetError("Source separators cannot fit with neighboring text")
        first=a
        if overlap and i:
            prior=packed[i-1]
            suffix_start=prior[3]
            if (prior[0]<suffix_start<a and prior[2] in {"paragraph","list_item","sentence"}
                and text[suffix_start:a].strip()
                and counter.count(text[suffix_start:a],special=False)<=overlap
                and counter.count(text[suffix_start:b])<=cap):
                first=suffix_start
        result.append(Span(first,b,a,kind))
    return result


def render(body, row, variant, counter, cap):
    body_tokens=counter.count(body,special=False)
    if variant=="body_only":
        return None,body,body_tokens,counter.count(body),[]
    if row["family"]=="listing":
        fields=[row["listing_name"],row["title"],row["category"]]
    else:
        heading=row["section_path"].rsplit(" > ",1)[-1]
        fields=[row["title"],heading if heading.casefold()!="introduction" else None]
    lines=[]
    omissions=[]
    used=set()
    for field in fields:
        value=" ".join(field.split()) if field else ""
        if not value or value.casefold() in body.casefold() or value.casefold() in used:
            continue
        trial=" | ".join(lines+[value])+"\n\n"
        tokens=counter.count(trial,special=False)
        if tokens>32 or 4*tokens>body_tokens:
            omissions.append("prefix_ratio_or_32_token_cap")
        elif counter.count(trial+body)>cap:
            omissions.append("input_cap")
        else:
            lines.append(value)
            used.add(value.casefold())
    prefix=" | ".join(lines)+"\n\n" if lines else None
    model=(prefix or "")+body
    return prefix,model,body_tokens,counter.count(model),omissions


S=pa.string()
I=pa.int32()
H=pa.binary(32)
B=pa.bool_()
L=pa.list_(pa.field("item",S,nullable=False))


def field(name,dtype=S,optional=False):
    return pa.field(name,dtype,nullable=optional)


def struct(required, optional=()):
    return pa.struct([field(key,dtype) for key,dtype in required]+[field(key,dtype,True) for key,dtype in optional])


SCHEMA=pa.schema([
    field("chunk_id"),field("parent_occurrence_id"),field("snapshot_sha256",H),field("source_partition",I),
    field("ordinal",I),field("family"),field("source_text_ref",struct([
        ("document_file_sha256",H),("column",S),("prepared_text_sha256",H)])),
    field("body_start_cp",I),field("body_end_cp",I),field("chunk_text"),field("model_facing_text"),
    field("context_prefix",S,True),field("body_token_count",I),field("input_token_count",I),
    field("tokenizer",struct([("identifier",S),("version",S),("asset_sha256",H),("options_sha256",H)])),
    field("policy",struct([("identifier",S),("version",S),("config_sha256",H)])),
    field("article",struct([(k,S) for k in ("site","language","title","page_id","revision","revision_timestamp",
        "source_url","section_path","attribution","license")]+[("section_ordinal",I),("raw_section_sha256",H)],
        [("listing_ordinal",I)])),
    *(field(k,S,True) for k in ("listing_name","category","listing_id","catalog_id")),
    field("geography",struct([("scope",S),("direct_disposition",S),("country_context_disposition",S),
        ("point_country_codes",L),("country_conflict",B),("evidence_ref",S)],
        [("direct_geonameid",S),("district_parent_settlement",struct([("page_id",S),("geonameid",S)])),
         ("country_context_code",S)])),
    field("freshness",struct([("source_flags",L),("possible_dated_numerical_claim",B),("content_class",S),
        ("snapshot_evidence",B),("current_claim_policy",S),("independently_verified_live",B)],
        [("source_fields",S)])),
    field("chunk_text_sha256",H),field("embedding_input_sha256",H),
],metadata={b"contract":b"travelmind.chunk/1"})


def chunk_id(chunk):
    t,p,s=chunk["tokenizer"],chunk["policy"],chunk["source_text_ref"]
    return sha256(canonical(["travelmind.chunk/1",chunk["article"]["site"],chunk["snapshot_sha256"].hex(),
        chunk["parent_occurrence_id"],s["prepared_text_sha256"].hex(),t["asset_sha256"].hex(),
        t["options_sha256"].hex(),p["config_sha256"].hex(),chunk["ordinal"],chunk["body_start_cp"],
        chunk["body_end_cp"],chunk["embedding_input_sha256"].hex()])).hexdigest()


def make_chunk(row, decision, part, source_hash, inventory_hash, ordinal, span, counter, config, model):
    prefix,model_text,body_tokens,input_tokens,_=model
    body=row["text"][span.start:span.end]
    article={k:row[k] for k in ("site","language","title","page_id","revision","source_url","section_path","attribution","license")}
    article.update(revision_timestamp=row["timestamp"],section_ordinal=row["section"],listing_ordinal=row["occurrence"],
                   raw_section_sha256=bytes.fromhex(row["raw_sha256"]))
    geography={k:decision["geography"][k] for k in ("scope","direct_geonameid","direct_disposition","district_parent_settlement",
        "country_context_code","country_context_disposition","point_country_codes","country_conflict")}
    geography["evidence_ref"]=f"sqlite:sha256:{inventory_hash}:context:{row['page_id']}"
    chunk=dict(parent_occurrence_id=row["id"],snapshot_sha256=bytes.fromhex(row["snapshot"]),source_partition=part,
        ordinal=ordinal,family=row["family"],source_text_ref=dict(document_file_sha256=bytes.fromhex(source_hash),
        column="text",prepared_text_sha256=hash_text(row["text"])),body_start_cp=span.start,body_end_cp=span.end,
        chunk_text=body,model_facing_text=model_text,context_prefix=prefix,body_token_count=body_tokens,
        input_token_count=input_tokens,tokenizer=counter.identity,policy=dict(identifier=config["id"],version="1",
        config_sha256=sha256(canonical(config)).digest()),article=article,geography=geography,
        freshness=decision["freshness"],chunk_text_sha256=hash_text(body),embedding_input_sha256=hash_text(model_text),
        **{key:row[key] for key in ("listing_name","category","listing_id","catalog_id")})
    return dict(chunk_id=chunk_id(chunk),**chunk)

