"""Extract supported operational facts from independently fetched official pages."""

import json
import re
from calendar import month_name
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from .discovery_store import public_https_url
from .planning.operational_data import Admission, OpeningHours, OpeningInterval, WeeklyInterval, _clock_minute
from .pois import normalized_poi_name
from .recommendations.near_duplicates import DESCRIPTORS, STOPWORDS

WEEKDAYS = {name: index for index, name in enumerate(
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"), 1)}
WEEKDAYS.update({name[:2]: index for name, index in tuple(WEEKDAYS.items())})
MONTHS = {name.casefold(): index for index, name in enumerate(month_name) if index}
MONTH_DAY = r"(\d{1,2}) (" + "|".join(MONTHS) + r")"
CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)"


class OfficialPage(HTMLParser):
    blocks = {"address", "article", "br", "dd", "div", "dt", "footer", "h1", "h2", "h3",
              "header", "li", "main", "p", "section", "td", "th", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.entities: list[dict] = []
        self.headings: list[str] = []
        self.hidden: str | None = None
        self.json_ld = False
        self.heading = False
        self.pending: list[str] = []
        self.links: list[tuple[str, str]] = []  # (href, visible text) of anchors, for visitor-page discovery
        self.meta: dict[str, str] = {}
        self._anchor: list[str] | None = None
        self._href: str | None = None

    def finish_text(self):
        content = " ".join("".join(self.pending).split())
        self.pending.clear()
        if content:
            self.text.append(content)
            if self.heading:
                self.headings.append(content)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "html" and values.get("lang"):
            self.meta["lang"] = values["lang"][:12]
        elif tag == "meta" and values.get("content"):
            key = values.get("property") or values.get("name")
            if key in {"og:title", "og:site_name", "og:url", "twitter:title"}:
                self.meta[key] = " ".join(values["content"].split())[:200]
        elif tag == "link" and values.get("rel") == "canonical" and values.get("href"):
            self.meta["canonical"] = values["href"][:300]
        elif tag == "a" and values.get("href") and not self.hidden:
            self._anchor, self._href = [], values["href"][:500]
        if tag in self.blocks and not self.hidden:
            self.finish_text()
        if tag in {"style", "script", "noscript", "template"} and not self.hidden:
            self.hidden = tag
            self.json_ld = tag == "script" and dict(attrs).get("type") == "application/ld+json"
        if tag in {"title", "h1"}:
            self.heading = True

    def handle_endtag(self, tag):
        if tag == "a" and self._anchor is not None:
            self.links.append((self._href or "", " ".join("".join(self._anchor).split())[:120]))
            if len(self.links) > 400:
                self.links = self.links[:400]
            self._anchor = self._href = None
        if tag in self.blocks and not self.hidden:
            self.finish_text()
        if tag == self.hidden:
            self.hidden, self.json_ld = None, False
        if tag in {"title", "h1"}:
            self.heading = False

    def handle_data(self, data):
        if self.json_ld:
            try:
                root = json.loads(data)
                for node in objects(root):
                    self.entities.extend(objects(node.get("@graph")) or [node])
            except (ValueError, RecursionError):
                pass
        elif not self.hidden:
            self.pending.append(data)
            if self._anchor is not None:
                self._anchor.append(data)


def objects(value) -> list[dict]:
    return [item for item in (value if isinstance(value, list) else [value]) if isinstance(item, dict)]


def interval(opens: str, closes: str) -> OpeningInterval | None:
    start = _clock_minute(opens)
    end = _clock_minute(closes, allow_midnight_end=True)
    if start == end == 0:
        return None
    return OpeningInterval(start=start, end=end + (1440 if end < start else 0))


def structured_hours(entity: dict, zone: str) -> OpeningHours | None:
    regular = objects(entity.get("openingHoursSpecification"))
    special = objects(entity.get("specialOpeningHoursSpecification"))
    weekly, closed, exceptions, seasonal = [], set(), {}, {}
    if len(regular) + len(special) > 56:
        return None
    for spec in regular + special:
        span = interval(spec["opens"], spec["closes"])
        dated = spec in special or "validFrom" in spec or "validThrough" in spec
        if dated:
            first, last = date.fromisoformat(spec["validFrom"]), date.fromisoformat(spec["validThrough"])
            days = (last - first).days
            if not 0 <= days < 366:
                raise ValueError("Unsupported exception range")
            calendar = exceptions if spec in special else seasonal
            applies = None if spec in special else spec["dayOfWeek"]
            if isinstance(applies, str):
                applies = [applies]
            weekdays = {WEEKDAYS[value.rsplit("/", 1)[-1].casefold()] for value in applies} if applies else None
            for offset in range(days + 1):
                day = first + timedelta(days=offset)
                if weekdays is not None and day.isoweekday() not in weekdays:
                    continue
                previous = calendar.get(day, ())
                if day in calendar and bool(previous) != (span is not None):
                    raise ValueError("Conflicting date exception")
                calendar[day] = (*previous, span) if span else ()
        else:
            weekdays = spec["dayOfWeek"]
            for value in weekdays if isinstance(weekdays, list) else [weekdays]:
                weekday = WEEKDAYS[value.rsplit("/", 1)[-1].casefold()]
                if span:
                    weekly.append(WeeklyInterval(weekday=weekday, start=span.start, end=span.end))
                else:
                    closed.add(weekday)
    exceptions = {**seasonal, **exceptions}
    if weekly or closed or exceptions:
        return OpeningHours(
            timezone=zone, weekly=sorted(weekly, key=lambda value: (value.weekday, value.start, value.end)),
            closed_weekdays=closed,
            exceptions={day: sorted(values, key=lambda value: (value.start, value.end))
                        for day, values in sorted(exceptions.items())},
        )
    return None


def structured_price(entity: dict) -> Admission | None:
    if entity.get("isAccessibleForFree") is True:
        return Admission(status="free")
    offers = objects(entity.get("offers"))
    if len(offers) == 1:
        price = Decimal(str(offers[0].get("price")))
        if price == 0:
            return Admission(status="free")
        return Admission(status="paid", amount=price, currency=offers[0].get("priceCurrency"))
    return None


HOURS_LABELS = frozenset({"opening hours", "opening times", "visiting hours", "hours"})
DAILY_HOURS = re.compile(
    r"(?:open )?(?:daily|every day|monday (?:to|-|–) sunday)[:,]?\s*(?:from\s+)?"
    r"(\d{1,2})(?:[:.](\d{2}))?\s*(AM|PM)?\s*(?:-|–|to|until)\s*(\d{1,2})(?:[:.](\d{2}))?\s*(AM|PM)?\.?", re.I)


def clock_minutes(hour: str, minute: str | None, period: str | None) -> int | None:
    hour, minute = int(hour), int(minute or 0)
    if minute > 59:
        return None
    if period:
        if not 1 <= hour <= 12:
            return None
        return (hour % 12 + (12 if period.upper() == "PM" else 0)) * 60 + minute
    return hour * 60 + minute if hour <= 23 else None



def published_daily_hours(lines: list[str], zone: str) -> tuple[OpeningHours, str] | None:
    """Explicit 'Daily <from> - <to>' lines under an hours label. 24-hour clocks need minutes (08:30) to avoid
    reading prices or ranges as times, and a 12-hour range needs both meridiem markers."""
    for label, line in zip(lines, lines[1:]):
        if label.casefold().rstrip(":") not in HOURS_LABELS:
            continue
        match = DAILY_HOURS.fullmatch(line.strip())
        if not match:
            continue
        h1, m1, p1, h2, m2, p2 = match.groups()
        if bool(p1) != bool(p2) or (not p1 and not (m1 and m2)):
            continue
        start, end = clock_minutes(h1, m1, p1), clock_minutes(h2, m2, p2)
        if start is None or end is None or not start < end:
            continue
        weekly = tuple(WeeklyInterval(weekday=day, start=start, end=end) for day in range(1, 8))
        return OpeningHours(timezone=zone, weekly=weekly), line
    return None


def published_seasonal_hours(lines: list[str], zone: str, local_today: date) -> tuple[OpeningHours, str] | None:
    """Use an explicit complete annual schedule and named holidays over a finite horizon."""
    for position, label in enumerate(lines):
        if label.casefold() not in {"opening times", "opening hours"}:
            continue
        seasons = []
        evidence = []
        closed = set()
        for line in lines[position + 1:position + 8]:
            clean = line.casefold()
            if clean in {"prices", "admission", "admission fees", "ticket office"}:
                break
            row = re.fullmatch(MONTH_DAY + r" to " + MONTH_DAY + r":\s*" + CLOCK + r"\s*[-–]\s*" + CLOCK, clean)
            if row:
                sd, sm, ed, em, oh, om, op, ch, cm, cp = row.groups()
                try:
                    first = date(2000, MONTHS[sm], int(sd)).timetuple().tm_yday
                    last = date(2000, MONTHS[em], int(ed)).timetuple().tm_yday
                    if not 1 <= int(oh) <= 12 or not 1 <= int(ch) <= 12:
                        return None
                    start = (int(oh) % 12 + (12 if op == "pm" else 0)) * 60 + int(om or 0)
                    end = (int(ch) % 12 + (12 if cp == "pm" else 0)) * 60 + int(cm or 0)
                    if not (start < end and max(int(om or 0), int(cm or 0)) < 60):
                        return None
                    seasons.append((first, last, OpeningInterval(start=start, end=end)))
                    evidence.append(line)
                except ValueError:
                    return None
            elif clean.startswith("closed on "):
                holidays = re.split(r",\s*|\s+and\s+", clean.removeprefix("closed on ").rstrip("."))
                for holiday in holidays:
                    parsed = re.fullmatch(MONTH_DAY, holiday)
                    if not parsed:
                        return None
                    try:
                        closed.add(date(2000, MONTHS[parsed[2]], int(parsed[1])).timetuple().tm_yday)
                    except ValueError:
                        return None
                evidence.append(line)
        if len(seasons) < 2:
            continue
        exceptions = {}
        for offset in range(365):
            day = local_today + timedelta(days=offset)
            ordinal = day.replace(year=2000).timetuple().tm_yday
            matching = [period for first, last, period in seasons if
                        (first <= ordinal <= last if first <= last else ordinal >= first or ordinal <= last)]
            if ordinal not in closed and len(matching) != 1:
                return None
            exceptions[day] = () if ordinal in closed else tuple(matching)
        return OpeningHours(timezone=zone, exceptions=exceptions), " / ".join(evidence)[:600]
    return None


def published_scoped_tickets(lines: list[str], local_today: date) -> list[tuple[str, Admission, str]]:
    audiences = {
        "neither nationals nor residents of a european economic area country": "Visitors outside EEA nationality and residency categories",
        "nationals and regular residents (over 4 months) of a european economic area country": "EEA nationals and regular residents (over 4 months)",
    }
    records = []
    for index, line in enumerate(lines):
        audience = audiences.get(line.casefold())
        if not audience or index + 1 >= len(lines):
            continue
        price = re.fullmatch(r"Individual ticket:\s*€\s*(\d+(?:\.\d{1,2})?)", lines[index + 1], re.I)
        starts = next((match for nearby in lines[max(0, index - 5):index]
                       if (match := re.fullmatch("from " + MONTH_DAY + r" (\d{4}), prices will change:", nearby.casefold()))), None)
        if not price or not starts:
            continue
        try:
            effective = date(int(starts[3]), MONTHS[starts[2]], int(starts[1]))
            amount = Decimal(price[1])
            if effective <= local_today and amount > 0:
                records.append(("price", Admission(status="paid", amount=amount, currency="EUR", audience=audience),
                                line + " · " + lines[index + 1]))
        except ValueError:
            continue
    return records


def _distinctive(label: str) -> list[str]:
    tokens = [token for token in label.split() if token not in STOPWORDS and token not in DESCRIPTORS]
    return tokens or label.split()


def _token_match(wanted: str, tokens: set[str]) -> bool:
    if wanted in tokens:
        return True
    return len(wanted) >= 5 and any(len(token) >= 5 and SequenceMatcher(None, wanted, token).ratio() >= .84
                                    for token in tokens)


def _covers(text: str, names: set[str]) -> bool:
    """Every distinctive word of some known name appears (allowing close spellings) in the text."""
    tokens = set(normalized_poi_name(text).split())
    return any(wanted and all(_token_match(word, tokens) for word in wanted)
               for wanted in (_distinctive(name) for name in names))


def page_names_attraction(page: "OfficialPage", url: str, names: set[str]) -> bool:
    """Multilingual identity: the attraction's distinctive words occur in a title-like element of the page."""
    slug = unquote(urlsplit(page.meta.get("canonical") or url).path).replace("-", " ").replace("_", " ")
    candidates = [*page.headings, *(page.meta.get(key, "") for key in ("og:title", "og:site_name", "twitter:title")),
                  *(node["name"] for node in page.entities if isinstance(node.get("name"), str)), slug]
    return any(_covers(text, names) for text in candidates if text)


def page_mentions(page: "OfficialPage", names: set[str]) -> bool:
    return any(_covers(line, names) for line in page.text[:400])


def extract_facts(html: str, url: str, name: str, zone: str, excerpts: list[str], *,
                  authority_city: str | None = None, local_today: date | None = None,
                  note: dict | None = None, aliases: tuple[str, ...] = (),
                  own_site: bool = False) -> list[tuple[str, object, str]]:
    page = OfficialPage()
    page.feed(html)
    page.finish_text()
    name_key = normalized_poi_name(name)
    legacy_aliases = {
        "eiffel tower": ("tour eiffel",), "louvre museum": ("louvre",),
        "musee d orsay": ("orsay museum", "musée d’orsay"),
    }
    names = {name_key, *(normalized_poi_name(alias) for alias in legacy_aliases.get(name_key, ())),
             *(normalized_poi_name(alias) for alias in aliases)}
    names.discard("")
    entities = [node for node in page.entities if isinstance(node.get("name"), str)
                and normalized_poi_name(node["name"]) in names]
    identified = any(f" {key} " in f" {normalized_poi_name(heading)} " for heading in page.headings for key in names) \
        or bool(entities) or page_names_attraction(page, url, names) or (own_site and page_mentions(page, names))
    if not identified:
        if note is not None:
            note["reason"] = "identity_mismatch"
        return []
    if authority_city and not any(f" {normalized_poi_name(authority_city)} " in f" {normalized_poi_name(line)} "
                                  for line in page.text):
        if note is not None:
            note["reason"] = "identity_mismatch"
        return []
    facts = []
    for entity in entities:
        for field, name, parsed in (
            ("opening_hours", "openingHoursSpecification", structured_hours),
            ("price", "offers / isAccessibleForFree", structured_price),
        ):
            try:
                value = parsed(entity, zone) if field == "opening_hours" else parsed(entity)
            except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
                continue
            if value is not None:
                facts.append((field, value, f"Official structured data · {name}"))
        homepage = entity.get("url")
        if isinstance(homepage, str) and urlsplit(homepage).hostname == urlsplit(url).hostname:
            try:
                facts.append(("official_website", public_https_url(homepage), "Official structured data · url"))
            except ValueError:
                pass

    today = local_today or datetime.now(ZoneInfo(zone)).date()
    # Parse explicit labels from the operator's own page, independent of the model's excerpts.
    if not any(field == "opening_hours" for field, _, _ in facts):
        published = (published_daily_hours(page.text, zone)
                     or published_seasonal_hours(page.text, zone, today))
        if published:
            facts.append(("opening_hours", published[0], published[1]))
    if not any(field == "price" for field, _, _ in facts):
        facts.extend(published_scoped_tickets(page.text, today))
        for line in page.text:
            if match := re.match(r"^(\d+(?:\.\d{1,2})?) baht for foreigners\.(?:\s|$)", line, flags=re.I):
                if Decimal(match[1]) > 0:
                    facts.append(("price", Admission(status="paid", amount=match[1], currency="THB",
                                                     audience="International visitors"), match[0].strip()))
    for index, line in enumerate(page.text):
        if match := re.fullmatch(r"The tour of (.+?) is accessible to people with reduced mobility\.?", line, re.I):
            if normalized_poi_name(match[1]).removeprefix("the ") in names:
                facts.append(("accessibility", "mobility_access", line))
        if line.casefold() == "for your safety, the following are prohibited":
            if any(item.casefold() == "bulky luggage/bags" for item in page.text[index + 1:index + 9]):
                facts.append(("restrictions", "Bulky luggage and bags are prohibited", line + " · Bulky luggage/bags"))

    # Accept only grounded excerpts whose meaning can be mapped without interpreting model prose.
    visible = {line.casefold() for line in page.text}
    closed = set()
    hours_quotes = []
    for excerpt in excerpts:
        quote = " ".join(excerpt.split()).strip()
        if quote.casefold() not in visible:
            continue
        clean = quote.casefold().rstrip(".")
        if re.fullmatch(r"(?:general |standard )?(?:admission|entry) (?:is )?free|free (?:general )?(?:admission|entry)", clean):
            facts.append(("price", Admission(status="free"), quote))
        elif match := re.fullmatch(r"(?:adult |general |standard )?(?:admission|entry|ticket)(?: price)?\s*(?::|is)\s*(?:([A-Z]{3})\s*(\d+(?:\.\d{1,2})?)|([€£])\s*(\d+(?:\.\d{1,2})?))", quote.rstrip("."), flags=re.I):
            code, amount, symbol, symbol_amount = match.groups()
            value = Decimal(amount or symbol_amount)
            if value > 0:
                facts.append(("price", Admission(status="paid", amount=value,
                                                currency=code.upper() if code else {"€": "EUR", "£": "GBP"}[symbol]), quote))
        elif re.fullmatch(r"(?:the (?:museum|attraction) is )?(?:fully )?wheelchair accessible|wheelchair access is available", clean):
            facts.append(("accessibility", "yes", quote))
        elif re.fullmatch(r"(?:the (?:museum|attraction) is )?not wheelchair accessible|no wheelchair access", clean):
            facts.append(("accessibility", "no", quote))
        elif re.fullmatch(r"(?:the (?:museum|attraction) is )?partially wheelchair accessible", clean):
            facts.append(("accessibility", "partial", quote))
        elif match := re.fullmatch(r"(?:advance|online|timed)\s+(?:booking|reservations?)\s+(?:is |are )?(required|recommended|optional|not required)", clean):
            facts.append(("booking", match[1], quote))
        elif re.fullmatch(r"no (?:large )?bags (?:allowed|permitted)|(?:large bags|outside food|photography) (?:is |are )?(?:prohibited|not allowed|not permitted)", clean):
            facts.append(("restrictions", quote, quote))
        elif match := re.fullmatch(r"(?:closed (?:on |every )?)(monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?", clean):
            closed.add(WEEKDAYS[match[1]])
            hours_quotes.append(quote)
    if hours_quotes and not any(field == "opening_hours" for field, _, _ in facts):
        try:
            hours = OpeningHours(timezone=zone, closed_weekdays=closed)
            facts.append(("opening_hours", hours, " / ".join(hours_quotes)[:600]))
        except ValueError:
            pass
    if not any(field == "official_website" for field, _, _ in facts):
        facts.append(("official_website", f"https://{urlsplit(url).hostname}/", "Verified official operator website"))
    if authority_city:
        return [item for item in facts if item[0] != "official_website"]
    return facts
