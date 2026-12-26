"""Conservative MediaWiki rendering for the isolated English pilot."""
import re
from collections import Counter
from hashlib import sha256

import mwparserfromhell as mw
from mwparserfromhell import nodes as N

KINDS = {"see","do","eat","drink","sleep","buy","listing","go","marker","event"}
META = {"geo","ispartof","pagebanner","mapframe","mapshape","mapmask","mapgroup","maplink","regionlist",
        "related","relatedlist","mapcode","disamb","disambiguation","partoftopic","defaultsort"}
STATUS = re.compile(r"(?:outline|usable|guide|star)(?:country|region|district|(?:huge|small|big)?city|park|airport|itinerary|(?:travel)?topic|phrasebook|diveguide)")
MEDIA = re.compile(r"(?:thumb(?:nail)?|right|left|center|none|frame(?:less)?|border|upright(?:=[\d.]+)?|\d*(?:x\d+)?px|(?:alt|link|class|lang|page|start|end|thumbtime)=.*)",re.I)
RESIDUE = re.compile(r"\{\{|\}\}|\[\[|\]\]|(?i:(?:thumb|thumbnail|upright)\|)|</?[a-zA-Z][\w:-]*(?:\s[^<>\n]*)?>|�")
SENSITIVE = {
    "hours_schedule": r"\b(open(?:ing)?|hours?|timetables?|schedules?|departs?)\b",
    "price_fare": r"[$€£¥]|\b(prices?|fares?|costs?|tickets?)\b",
    "closure_availability": r"\b(closed|closures?|available|availability|reservations?)\b",
    "entry_rules": r"\b(visa|entry requirements?|permits?|border)\b",
    "safety_health": r"\b(safe|safety|health|emergenc\w*|police|ambulance|advisory)\b",
    "contacts": r"\b(phone|tel|hotline|dial|call)\b",
}

NUMBER = re.compile(r"[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
SOURCE_UNITS = {"m","km","cm","mm","mi","ft","in","yd","nmi","m2","m²","km2","km²","sqft",
                "kg","g","lb","l","L","°C","°F","C","F","ha","acre"}


def template_projection(name, params):
    """Return literal source fragments for supported forms, or abstain."""
    keys = set(params)
    if name == "dead link" and keys <= {"1","date","bot"} and all(
        not value.filter_templates() and not value.filter_wikilinks() for value in params.values()
    ):
        return "metadata", ()
    if name == "lang" and keys == {"1","2"} and re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*",str(params["1"]).strip()):
        return "literal", (params["2"],)
    if keys == {"1"}:
        arg = str(params["1"]).strip()
        if name in {"ipa","center"} and arg:
            return "literal", (params["1"],)
        if name == "iata" and re.fullmatch(r"[A-Z]{3}",arg):
            return "literal", (params["1"],)
        if name == "flag" and arg and all(c.isalpha() or c in " .-'’()" for c in arg):
            return "flag", (params["1"],)
    if name == "convert" and {"1","2"} <= keys <= {"1","2","3","4","abbr"}:
        number, unit = (str(params[k]).strip() for k in ("1","2"))
        tail = [str(params[k]).strip() for k in ("3","4") if k in params]
        abbr = str(params.get("abbr","on")).strip()
        if NUMBER.fullmatch(number) and unit in SOURCE_UNITS and abbr in {"on","off"} and (
            not tail or (len(tail)==1 and re.fullmatch(r"-?\d",tail[0])) or
            (tail[0] in SOURCE_UNITS and (len(tail)==1 or re.fullmatch(r"-?\d",tail[1])))
        ):
            return "source_quantity", (params["1"],params["2"])
    return None


def template_params(node):
    return {str(param.name).strip().casefold():param.value for param in node.params}


def freshness(text, fields):
    tags = {k for k,v in SENSITIVE.items() if re.search(v,text,re.I)}
    for k,v in {"hours":"hours_schedule","price":"price_fare","phone":"contacts","tollfree":"contacts",
                "date":"hours_schedule","frequency":"hours_schedule"}.items():
        if fields.get(k):
            tags.add(v)
    return sorted(tags)


def clean(code, *, narrative=False):
    events = Counter()
    issues = set()
    labels = []
    prefix = "\ue000"
    while prefix in str(code):
        prefix += "\ue001"
    token = re.compile(re.escape(prefix)+r"([0-9]+)\ue002")

    def label_token(kind, value):
        labels.append((kind,value))
        return f"{prefix}{len(labels)-1}\ue002"

    def render(tree):
        parts = []
        for n in tree.nodes:
            if isinstance(n,N.Text):
                parts.append(str(n))
            elif isinstance(n,N.HTMLEntity):
                parts.append(n.normalize())
            elif isinstance(n,N.Wikilink):
                title = str(n.title).strip()
                if title.casefold().startswith(("file:","image:")):
                    events["media"] += 1
                    caption = render(n.text).split("|") if n.text else []
                    if caption and not MEDIA.fullmatch(caption[-1].strip()):
                        parts.append(caption[-1].strip())
                elif title.casefold().startswith("category:"):
                    events["category metadata"] += 1
                else:
                    parts.append(render(n.text) if n.text else title)
            elif isinstance(n,N.ExternalLink):
                if n.title:
                    parts.append(render(n.title))
                else:
                    events["bare URL"] += 1
            elif isinstance(n,N.Template):
                name = str(n.name).strip().casefold()
                if name in KINDS:
                    disposition = "listing"
                    if narrative:
                        params = template_params(n)
                        label = params.get("name") if len(params)==len(n.params) else None
                        parts.append(label_token("listing",label))
                elif name in META or STATUS.fullmatch(name):
                    disposition = "metadata"
                    if name=="regionlist":
                        issues.add("structured_region_list")
                else:
                    params = template_params(n)
                    projection = template_projection(name,params) if len(params)==len(n.params) else None
                    if projection is None:
                        disposition = "unsupported"
                        issues.add("unsupported_template")
                    else:
                        disposition, fragments = projection
                        if disposition=="flag":
                            parts.append(label_token("flag",fragments[0]))
                        else:
                            parts.append(" ".join(render(fragment).strip() for fragment in fragments))
                events[f"{disposition}:{name}"] += 1
            elif isinstance(n,N.Tag):
                tag = str(n.tag).casefold()
                if tag in {"ref","references","gallery","mapframe","maplink"}:
                    events["removed tag:"+tag] += 1
                    if tag=="ref":
                        issues.add("reference_removed")
                elif tag in {"br","hr"}:
                    parts.append("\n")
                elif tag in {"li","dd","dt"}:
                    parts.append((n.wiki_markup or "*") + " " + (render(n.contents) if n.contents else ""))
                elif tag in {"b","i","strong","em","span","small","div","p","sup","sub","u","nowiki"}:
                    parts.append(("\n" if tag in {"p","div"} else "") + (render(n.contents) if n.contents else ""))
                else:
                    issues.add("unsupported_tag")
                    if n.contents:
                        parts.append(render(n.contents))
            elif isinstance(n,N.Comment):
                events["comment"] += 1
            else:
                issues.add("unsupported_node")
                parts.append(str(n))
        return "".join(parts)

    def restore_labels(line):
        has_prose = any(c.isalnum() for c in token.sub("",line))
        def replace(match):
            kind,value = labels[int(match[1])]
            if kind=="listing":
                if not has_prose:
                    return ""
                if value is None or not str(value).strip():
                    issues.add("inline_listing_missing_name")
                    return ""
                label, nested_events, nested_issues = clean(value)
                events.update(nested_events)
                issues.update(nested_issues)
                if not label:
                    issues.add("inline_listing_missing_name")
                else:
                    events["inline_listing_label"] += 1
                return label
            # A flag next to a same-named standalone listing is decorative.
            flag = str(value).strip()
            for other in token.finditer(line):
                other_kind,other_value = labels[int(other[1])]
                if other_kind=="listing" and other_value is not None and str(other_value).strip().casefold()==flag.casefold():
                    return ""
            return flag
        return token.sub(replace,line)

    text = "\n".join(restore_labels(line) for line in render(code).splitlines())
    lines = [re.sub(r"[^\S\n]+"," ",line).strip() for line in text.splitlines()]
    text = re.sub(r"\n{3,}","\n\n","\n".join(line if line.strip("*#:; ") else "" for line in lines)).strip()
    if RESIDUE.search(text):
        issues.add("markup_or_unicode_residue")
    return text,dict(events),sorted(issues)


def disposition(raw, text, events, issues, listed):
    if issues:
        return "quarantine", ",".join(sorted(issues))
    if text:
        return "ready", "prepared"
    if not raw.strip():
        return "excluded","empty_source"
    if listed:
        return "excluded","listings_extracted"
    if events:
        return "excluded","boilerplate"
    return "quarantine","unexplained_loss"


def identifier(page, section, occurrence=None):
    key = f"wvprep1/{page['site']}/{page['page_id']}/{page['revision']}/{section}"
    return key if occurrence is None else f"{key}/listing/{occurrence}"


def fingerprints(text):
    return (sha256(text.encode()).hexdigest(),
            sha256("".join(c for c in text.casefold() if c.isalnum()).encode()).hexdigest())


def parse(raw):
    if len(raw)>100000:
        return "",{},["oversize_manual_review"],[]
    try:
        code = mw.parse(raw)
        text,events,issues = clean(code,narrative=True)
        listings = []
        for template in code.filter_templates():
            kind = str(template.name).strip().casefold()
            if kind in KINDS:
                fields = {str(p.name).strip().casefold():str(p.value).strip() for p in template.params}
                name,ne,ni = clean(mw.parse(fields.get("name","")))
                desc,de,di = clean(mw.parse(fields.get("content","")))
                concerns = set(ni+di)
                if len(fields)!=len(template.params):
                    concerns.add("repeated_parameter")
                if not name:
                    concerns.add("missing_name")
                listings.append((kind,fields,name,desc,dict(Counter(ne)+Counter(de)),sorted(concerns)))
        return text,events,issues,listings
    except (ValueError,RuntimeError,OverflowError) as error:
        return "",{},["parser_failure:"+type(error).__name__],[]

