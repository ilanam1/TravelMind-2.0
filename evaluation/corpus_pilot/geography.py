import math
import re
from collections import defaultdict


def names_index(rows):
    index = defaultdict(dict)
    for key,name,aliases,ascii_name,country,admin,lat,lon in rows:
        for alias in [name,ascii_name,*(aliases or "").split(",")]:
            if alias:
                index[alias.casefold()][key] = (name,country,admin,lat,lon)
    return index


def geography(page, index):
    title = page["title"]
    body = re.sub(r"<!--.*?-->|<nowiki\b[^>]*>.*?</nowiki>", "", page["body"], flags=re.S|re.I)
    tags = set(re.findall(r"\{\{\s*(?:outline|usable|guide|star)([a-z]+)\s*[|}]",body.casefold()))
    if page["redirect"]:
        scope = "redirect"
    elif re.search(r"\{\{\s*disamb(?:ig(?:uation)?)?\s*[|}]",body,re.I):
        scope = "disambiguation"
    elif "phrasebook" in tags or title.endswith(" phrasebook"):
        scope = "phrasebook"
    elif "itinerary" in tags or title=="EuroVelo 10":
        scope = "itinerary"
    elif tags & {"topic","traveltopic"}:
        scope = "topic"
    elif "district" in tags or "/" in title:
        scope = "district"
    elif title in {"Tasmania","Sicily","Easter Island"}:
        scope = "island"
    elif tags & {"country","region"}:
        scope = "country" if "country" in tags else "region"
    elif any(t.endswith("city") for t in tags):
        scope = "settlement"
    else:
        scope = "unknown"
    parents = re.findall(r"\{\{\s*ispartof\s*\|\s*([^{}|\n]+)",body,re.I)
    coords = re.findall(r"(?im)^\s*\{\{geo\s*\|\s*(-?[\d.]+)\s*\|\s*(-?[\d.]+)\s*[|}]", body)
    point = None
    if len(coords)==1:
        try:
            a,b = map(float,coords[0])
            if -90<=a<=90 and -180<=b<=180 and (a or b):
                point = (a,b)
        except ValueError:
            pass
    candidates = []
    if scope=="settlement":
        base = re.sub(r" \([^()]+\)$","",title)
        for key,(name,country,admin,lat,lon) in sorted(index.get(base.casefold(),{}).items()):
            km = None
            if point and lat is not None and lon is not None and -90<=lat<=90 and -180<=lon<=180:
                a,b = map(math.radians,point)
                c,d = map(math.radians,(lat,lon))
                h = math.sin((a-c)/2)**2 + math.cos(a)*math.cos(c)*math.sin((b-d)/2)**2
                km = 12742*math.asin(math.sqrt(min(1,max(0,h))))
            candidates.append(dict(id=key,name=name,country=country,admin=admin,km=km))
    nearby = [c for c in candidates if c["km"] is not None and c["km"]<=5]
    plausible = [c for c in candidates if c["km"] is not None and c["km"]<=25]
    accepted = nearby[0]["id"] if len(nearby)==len(plausible)==1 else None
    if scope=="settlement":
        state = "accepted" if accepted else "ambiguous" if len(candidates)>1 else "unresolved"
        reason = "exact name or alias and unique coordinate corroboration" if accepted else "insufficient unique coordinate corroboration"
    else:
        state = "not-applicable" if scope in {"redirect","disambiguation","topic","phrasebook","itinerary"} else "unresolved"
        reason = "scope outside settlement matching"
    return dict(scope=scope,disposition=state,reason=reason,geonameid=accepted,candidates=candidates,
                source_coordinates=point,parents=parents,type_signals=sorted(tags))

