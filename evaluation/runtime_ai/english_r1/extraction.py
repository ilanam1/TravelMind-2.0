"""Exact approved-URL mapping and document-scoped English schedule extraction."""

from calendar import month_name
from dataclasses import dataclass
from datetime import date, timedelta, datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import re

from ..english_answer import observations as original
from ..english_answer.providers import Unavailable, Unsafe, digest

TRACKING = {
    "https://www.romanbaths.co.uk/visit": frozenset({"link=sliderButtonRoman"}),
    "https://www.romanbaths.co.uk/node/126": frozenset({"utm_source=openai"}),
}
LAST = re.compile(r"\b(?:last admission|last entry|final admission)\b",re.I)
CLOCK = re.compile(r"(?<!\d)\d{1,2}(?:[:.]\d\d(?:\s*(?:a\.?m\.?|p\.?m\.?))?|\s*(?:a\.?m\.?|p\.?m\.?))(?!\w)",re.I)
EXCEPTION = re.compile(r"\b(?:closed|closures?|except(?:ion)?s?|special (?:opening|hours)|bank holidays?|"
                       r"public holidays?|school holidays?|hours may vary|subject to change)\b",re.I)
CHROME = re.compile(r"(?:^|[-_ ])(?:nav|navigation|menu|footer|cookie|consent|promo|banner|breadcrumbs?)(?:$|[-_ ])",re.I)
BLOCKS={"p","li","h1","h2","h3","h4","h5","h6","caption","th","td","dt","dd"}
SKIP={"nav","footer","aside","script","style","template","noscript","iframe","object","svg","head"}
VOID={"br","img","meta","link","hr","input","area","base","col","embed","param","source","track","wbr"}
STOP={"the","and","for","what","when","where","time","today","this","that","is","to","of","at","in","are","from"}


def canonicalize(url,allowed,tracking=TRACKING):
    if not isinstance(url,str) or "#" in url or len(url)>2048:
        raise Unavailable("discovered_url_not_admitted")
    target,separator,query=url.partition("?")
    original.public_url(target)
    if target not in allowed:
        raise Unavailable("discovered_url_not_approved")
    # Only literal reviewed name/value pairs on an exact approved URL are removable.
    # No decoding, reordering, duplicate parameters, fragments or path normalization.
    if separator and query not in tracking.get(target,()):
        raise Unavailable("discovered_query_not_reviewed")
    return dict(discovered_url=url,canonical_url=target,removed_tracking=query if separator else None,
                normalization_policy="travelmind.exact-tracking/1")


@dataclass(frozen=True)
class Block:
    index: int
    text: str
    tag: str
    main: bool
    headings: tuple[int,...]
    table: int | None = None
    row: int | None = None
    col: int | None = None
    truncated: bool = False


class Document(HTMLParser):
    """Bounded HTML text blocks. Cells and headings are never stitched into a quotation."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack=[]
        self.blocks=[]
        self.headings=[]
        self.table_id=0
        self.next_index=0

    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_starttag(self,tag,attrs):
        props=dict(attrs)
        suppressed=bool(self.stack and self.stack[-1]["suppressed"])
        suppressed |= (tag in SKIP or (tag=="header" and not any(x["main"] for x in self.stack)) or
            "hidden" in props or props.get("aria-hidden")=="true" or
            props.get("role") in {"navigation","banner","contentinfo"} or
            bool(CHROME.search(" ".join(props.get(k) or "" for k in ("id","class")))))
        if tag in VOID:
            if tag=="br":
                self.handle_data("\n")
            return
        if len(self.stack)>256:
            raise Unavailable("source_html_depth_limit")
        entry=dict(tag=tag,suppressed=suppressed,main=(tag in {"main","article"} or
                   props.get("role")=="main" or any(x["main"] for x in self.stack)),
                   pieces=[] if tag in BLOCKS and not suppressed else None)
        if tag=="table":
            self.table_id+=1
            entry.update(table=self.table_id,next_row=0)
        elif tag=="tr":
            table=next((x for x in reversed(self.stack) if x["tag"]=="table"),None)
            if table:
                entry.update(row=table["next_row"],next_col=0,table=table["table"])
                table["next_row"]+=1
        elif tag in {"td","th"}:
            row=next((x for x in reversed(self.stack) if "next_col" in x),None)
            if row:
                entry.update(table=row["table"],row=row["row"],col=row["next_col"])
                row["next_col"]+=1
                table=next(x for x in reversed(self.stack) if x["tag"]=="table")
                # Merged cells require layout interpretation that this bounded parser does not perform.
                if props.get("rowspan","1")!="1" or props.get("colspan","1")!="1":
                    table["merged"]=True
        elif tag=="caption":
            table=next((x for x in reversed(self.stack) if x["tag"]=="table"),None)
            if table:
                entry["table"]=table["table"]
        elif tag in {"main","article","section"}:
            entry["outer_headings"]=self.headings.copy()
            self.headings=[]
        self.stack.append(entry)

    def handle_endtag(self,tag):
        match=next((i for i in range(len(self.stack)-1,-1,-1) if self.stack[i]["tag"]==tag),None)
        if match is None:
            return
        while len(self.stack)>match:
            entry=self.stack.pop()
            if entry.get("merged"):
                self.blocks=[b for b in self.blocks if b.table!=entry["table"]]
            if "outer_headings" in entry:
                self.headings=entry["outer_headings"]
            if entry["pieces"] is None:
                continue
            full="".join(entry["pieces"])
            text=full[:400]
            if not text.strip():
                continue
            if len(self.blocks)>=2048:
                raise Unavailable("source_html_block_limit")
            tag=entry["tag"]
            idx=self.next_index
            if tag in {"h1","h2","h3","h4","h5","h6"}:
                level=int(tag[1])
                self.headings=[(n,i) for n,i in self.headings if n<level]
                self.headings.append((level,idx))
            self.blocks.append(Block(idx,text,tag,entry["main"],tuple(i for _,i in self.headings),
                                     entry.get("table"),entry.get("row"),entry.get("col"),len(full)>400))
            self.next_index+=1
            # A paragraph inside a table cell still belongs to that cell, without a second quotation.

    def handle_data(self,data):
        if self.stack and self.stack[-1]["suppressed"]:
            return
        captures=[x for x in self.stack if x["pieces"] is not None]
        if captures:
            parent=next((x for x in reversed(captures) if x["tag"] in {"td","th"}),captures[-1])
            parent["pieces"].append(data)


def blocks_for(mime,raw):
    if not isinstance(raw,bytes) or len(raw)>original.MAX_BYTES or mime not in {"text/plain","text/html"}:
        raise Unavailable("unusable_source_response")
    try:
        text=raw.decode("utf-8","strict")
    except UnicodeDecodeError:
        raise Unavailable("source_decode_failed") from None
    if mime=="text/plain":
        return [Block(i,line[:400],"p",True,(),truncated=len(line)>400)
                for i,line in enumerate(text.splitlines()[:2048]) if line.strip()]
    doc=Document()
    doc.feed(text)
    doc.close()
    primary=[b for b in doc.blocks if b.main]
    return primary or doc.blocks


MONTHS={name.casefold():i for i,name in enumerate(month_name) if name}
MONTH=r"(?:"+"|".join(MONTHS)+r")"
ISO=r"\d{4}-\d{2}-\d{2}"
RANGE=re.compile(rf"(?<!\d)({ISO})\s*(?:to|through|–|—|-)\s*({ISO})(?!\d)",re.I)
SHORT_RANGE=re.compile(rf"\b(\d{{1,2}})\s*[-–—]\s*(\d{{1,2}})\s+({MONTH})\s+(\d{{4}})\b",re.I)
MONTH_ONLY=re.compile(rf"\b({MONTH})\s+(\d{{4}})\b",re.I)
DAY_FIRST=re.compile(rf"\b(\d{{1,2}})\s+({MONTH})\s+(\d{{4}})\b",re.I)
MONTH_FIRST=re.compile(rf"\b({MONTH})\s+(\d{{1,2}}),\s*(\d{{4}})\b",re.I)
LONG_RANGE=re.compile(rf"\b(\d{{1,2}}) ({MONTH}) (\d{{4}})\s*(?:to|through|–|—)\s*"
                      rf"(\d{{1,2}}) ({MONTH}) (\d{{4}})\b",re.I)
NON_APPLICABLE=re.compile(r"\b(?:published|updated|last modified|copyright|posted|first opened|prices valid)\b",re.I)
SCHEDULE_SECTION=re.compile(r"\b(?:opening(?: hours| times)?|schedule|admission|entry|timetable|service)\b",re.I)


def period_for(text,*,heading=False):
    """Explicit dated range or bounded schedule heading; withhold ambiguous or undated seasons."""
    text=text.strip()
    if NON_APPLICABLE.search(text):
        return None
    try:
        found=list(RANGE.finditer(text))
        if len(found)==1:
            start,end=map(date.fromisoformat,found[0].groups())
            return (start,end) if start<=end else None
        found=list(SHORT_RANGE.finditer(text))
        if len(found)==1:
            first,last,month,year=found[0].groups()
            start,end=(date(int(year),MONTHS[month.casefold()],int(d)) for d in (first,last))
            return (start,end) if start<=end else None
        found=list(LONG_RANGE.finditer(text))
        if len(found)==1:
            first,mo,year,last,end_mo,end_year=found[0].groups()
            start,end=(date(int(y),MONTHS[m.casefold()],int(d)) for d,m,y in
                       ((first,mo,year),(last,end_mo,end_year)))
            return (start,end) if start<=end else None
        singles=[date.fromisoformat(m) for m in re.findall(rf"(?<!\d){ISO}(?!\d)",text)]
        singles.extend(date(int(y),MONTHS[m.lower()],int(d)) for d,m,y in DAY_FIRST.findall(text))
        singles.extend(date(int(y),MONTHS[m.lower()],int(d)) for m,d,y in MONTH_FIRST.findall(text))
        if singles:
            return (singles[0],singles[0]) if len(singles)==1 else None
        explicit_month=re.search(rf"\b(?:during|for|effective(?: in)?)\s+{MONTH}\s+\d{{4}}\b",text,re.I)
        match=MONTH_ONLY.search(text) if heading or explicit_month else None
        if match and (MONTH_ONLY.fullmatch(text) or SCHEDULE_SECTION.search(text)):
            month,year=MONTHS[match[1].casefold()],int(match[2])
            return date(year,month,1),date(year+int(month==12),month%12+1,1)-timedelta(days=1)
    except ValueError:
        return None
    return None


def clock_values(text):
    """Compare explicit clock times across cells without equating a label to a value."""
    values=set()
    for match in CLOCK.finditer(text):
        compact=re.sub(r"\s+","",match[0].lower()).replace("a.m.","am").replace("p.m.","pm")
        parsed=re.fullmatch(r"(\d{1,2})(?:[.:](\d{2}))?(am|pm)?",compact.rstrip("."))
        if not parsed:
            continue
        hour,minute=int(parsed[1]),int(parsed[2] or "0")
        if minute>=60 or hour>23 or parsed[3] and not 1<=hour<=12:
            continue
        if parsed[3]:
            hour=hour%12+(12 if parsed[3]=="pm" else 0)
        values.add(hour*60+minute)
    return values


DAY_NAMES=("monday","tuesday","wednesday","thursday","friday","saturday","sunday")
WEEKDAY=r"(?:"+"|".join((*DAY_NAMES,*(name[:3] for name in DAY_NAMES)))+r")"
WEEKDAY_RANGE=re.compile(rf"\b({WEEKDAY})\s*(?:to|through|-|–|—)\s*({WEEKDAY})\b",re.I)


def weekdays(text):
    text=text.casefold()
    found=set()
    if re.search(r"\bweekdays?\b",text):
        found.update(range(5))
    if re.search(r"\bweekends?\b",text):
        found.update((5,6))
    indices={n[:3]:i for i,n in enumerate(DAY_NAMES)}
    for match in WEEKDAY_RANGE.finditer(text):
        a,b=(indices[n[:3]] for n in match.groups())
        found.update(i%7 for i in range(a,b+1 if b>=a else b+8))
    found.update(indices[m[:3]] for m in re.findall(rf"\b({WEEKDAY})s?\b",text))
    return found


@dataclass(frozen=True)
class Selection:
    block: Block
    dependencies: tuple[int,...]=()
    effective: tuple[date,date] | None=None
    fact: bool=False


def selects(blocks, context):
    """Select up to eight exact fragments, with separate date and column references."""
    components=[c["question"] for c in context["components"].values()]
    terms=set(re.findall(r"[a-z]+"," ".join(components).casefold()))-STOP
    requires_last=any(LAST.search(c) for c in components)
    window=context.get("current_window")
    by_id={b.index:b for b in blocks}
    selected={}
    if not window:
        ranked=sorted(blocks,key=lambda b:(-len(terms.intersection(re.findall(r"[a-z]+",b.text.casefold()))),
                                           not b.main,b.tag.startswith("h"),b.index))
        return [Selection(b) for b in ranked[:8]],False
    day=date.fromisoformat(window["day"])
    high=bool(set(context["current_topics"])&{"safety","legal_rules","health"})
    by_table={}
    for b in blocks:
        if b.table is not None:
            by_table.setdefault(b.table,[]).append(b)
    candidates=[]
    undated_values=set()
    conflicted=False
    for b in blocks:
        table=by_table.get(b.table,[])
        row=[r for r in table if r.row==b.row and r.index!=b.index and r.tag in {"td","th"}]
        parents=[by_id[i] for i in reversed(b.headings) if i in by_id and i!=b.index]
        if b.truncated:
            if LAST.search(b.text) or SCHEDULE_SECTION.search(b.text) or any(SCHEDULE_SECTION.search(p.text) for p in parents):
                conflicted=True
            continue
        possible=[b] if high else [b]+row+[r for r in table if r.tag=="caption"]+parents
        periods=[(r,None if r.truncated else period_for(
                      r.text,heading=r.tag.startswith("h") and r.tag!="th" or r.tag=="caption"))
                 for r in possible]
        # The closest explicit date (including a non-applicable one) prevents inheritance from a broader heading.
        date_ref,effective=next(((r,p) for r,p in periods if p), (None,None))
        if not periods[0][1] and (RANGE.search(b.text) or SHORT_RANGE.search(b.text) or
                sum(len(regex.findall(b.text)) for regex in (DAY_FIRST,MONTH_FIRST))>1):
            date_ref,effective=None,None
        in_force=bool(effective and effective[0]<=day<=effective[1])
        day_refs=[r for r in possible if weekdays(r.text)]
        if day_refs and any(day.weekday() not in weekdays(r.text) for r in day_refs):
            continue
        if EXCEPTION.search(b.text):
            if not effective or in_force:
                conflicted=True
            continue
        header=next((r for r in reversed(table) if r.tag=="th" and r.col==b.col and
                     r.row is not None and b.row is not None and r.row<b.row and LAST.search(r.text)),None)
        direct=False
        if requires_last:
            # "Open 9 am–5 pm, last admission applies" is not a timed last-admission statement.
            label=LAST.search(b.text)
            after_label=b.text[label.end():] if label else ""
            direct=bool(label and CLOCK.search(after_label) and
                        not re.search(r"\b(?:opening|closes?|hours)\b",after_label.split(".",1)[0],re.I))
            if b.tag.startswith("h") and b.tag!="th" or b.tag in {"th","caption"}:
                continue
            fact=direct or bool(header and b.tag=="td" and CLOCK.search(b.text))
            if not fact:
                continue
            values=clock_values(after_label if direct else b.text)
            if len(values)!=1:
                conflicted |= in_force or effective is None
                continue
            value=next(iter(values))
            if effective is None:
                undated_values.add(value)
        else:
            if b.tag in {"th","caption"} or b.tag.startswith("h") or not terms.intersection(
                    re.findall(r"[a-z]+",b.text.casefold())):
                continue
            value=""
        if not in_force:
            continue
        deps={r.index for r in ((date_ref,) if header is None or direct else (date_ref,header)) if r.index!=b.index}
        deps.update(r.index for r in day_refs if r.index!=b.index)
        candidates.append((b,effective,tuple(sorted(deps)),value))
    if requires_last and candidates and len({x[3] for x in candidates}|undated_values)>1:
        conflicted=True
    for b,period,deps,_ in candidates:
        if len(set(selected)|{b.index,*deps})>8:
            # Do not hide potentially conflicting candidates by selecting an unrepresentative subset.
            conflicted=True
            break
        selected[b.index]=Selection(b,deps,period,True)
        for i in deps:
            selected.setdefault(i,Selection(by_id[i],effective=period))
    return list(selected.values()),conflicted


@dataclass(frozen=True)
class Captured:
    url_receipt: dict
    authority: original.Authority
    fetched_utc: str
    document_sha256: str
    response_id: str
    response_sha256: str
    excerpts: tuple[Selection,...]
    material_conflict: bool

    def excerpt_identity(self, selection):
        b=selection.block
        return digest(dict(url=self.url_receipt,utc=self.fetched_utc,document=self.document_sha256,
            response=self.response_sha256,index=b.index,text=b.text,
            table=b.table,row=b.row,col=b.col,dependencies=selection.dependencies,
            effective=[d.isoformat() for d in selection.effective] if selection.effective else None))


class Observer(original.Observer):
    """Reuse exact-URL authority binding and the same bounded fetch transport."""
    def observe_selected(self,result,policy,context):
        if self.fetch is None:
            raise Unavailable("source_observation_disabled")
        captures=[]
        seen=set()
        for hit in result.hits[:20]:
            try:
                mapped=canonicalize(hit.url,policy)
            except Unavailable:
                continue
            url=mapped["canonical_url"]
            if url in seen:
                continue
            seen.add(url)
            if policy[url]!=self.authorities.get(url):
                raise Unsafe("source_policy_mismatch")
            receipt=self.budget.reserve("observation",observations=1)
            try:
                mime,raw=self.fetch(url)
                extracts,conflict=selects(blocks_for(mime,raw),context)
                now=self.now()
                if now.tzinfo is None:
                    raise Unsafe("source_clock_missing_timezone")
                captured=Captured(mapped,policy[url],now.astimezone(timezone.utc).isoformat(),
                    sha256(raw).hexdigest(),result.response_id,result.response_sha256,tuple(extracts),conflict)
                captures.append(captured)
                receipt.update(status="observed",document_sha256=captured.document_sha256,url_mapping=mapped)
            except Unavailable:
                receipt.update(status="observation_unavailable",url_mapping=mapped)
            if len(seen)==2:
                break
        return tuple(captures)
