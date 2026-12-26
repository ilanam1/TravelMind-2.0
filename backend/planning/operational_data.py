from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
import re
from typing import Annotated, Literal, Protocol, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, StringConstraints, field_validator, model_validator

from .models import CatalogID, Contract, Coordinates, MinuteWindow, Reference, destination_zone


class Fact(StrEnum):
    HOURS = "opening_hours"
    ACCESSIBILITY = "accessibility"
    PRICE = "price"
    DURATION = "visit_duration"
    SETTING = "setting"
    EFFORT = "effort"
    WEBSITE = "official_website"


class OpeningInterval(Contract):
    start: int = Field(strict=True, ge=0, lt=1440)
    end: int = Field(strict=True, ge=1, le=2880)

    @model_validator(mode="after")
    def validate_span(self) -> Self:
        if not self.start < self.end <= self.start + 1440:
            raise ValueError("An opening interval must last more than zero and at most 24 hours.")
        return self


class WeeklyInterval(OpeningInterval):
    weekday: int = Field(strict=True, ge=1, le=7)


class OpeningHours(Contract):
    timezone: str
    weekly: tuple[WeeklyInterval, ...] = Field(default=(), max_length=56)
    closed_weekdays: frozenset[Annotated[int, Field(strict=True, ge=1, le=7)]] = frozenset()
    exceptions: dict[date, Annotated[tuple[OpeningInterval, ...], Field(max_length=8)]] = Field(
        default_factory=dict, max_length=366,
    )
    closed: bool = False

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        destination_zone(value)
        return value

    @model_validator(mode="after")
    def validate_schedule(self) -> Self:
        if self.closed and (self.weekly or self.closed_weekdays or self.exceptions):
            raise ValueError("A closure cannot include a schedule.")
        if self.closed_weekdays & {interval.weekday for interval in self.weekly}:
            raise ValueError("An explicitly closed weekday cannot start a weekly interval.")
        return self


class DurationRange(Contract):
    min_minutes: int = Field(strict=True, ge=1, le=2147483647)
    max_minutes: int = Field(strict=True, ge=1, le=2147483647)

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        if self.max_minutes < self.min_minutes:
            raise ValueError("Duration bounds are reversed.")
        return self


class Admission(Contract):
    status: Literal["free", "paid"]
    amount: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")] | None = None
    audience: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] | None = None

    @model_validator(mode="after")
    def validate_price(self) -> Self:
        if self.status == "free" and (self.amount is not None or self.currency is not None):
            raise ValueError("Free admission must not include a paid amount or currency.")
        if self.status == "paid" and (self.amount is None or self.currency is None):
            raise ValueError("A paid admission requires a positive amount and currency.")
        return self


class Accessibility(Contract):
    status: Literal["yes", "no", "partial"]


class Setting(Contract):
    setting: Literal["indoor", "outdoor", "mixed"]


class Effort(Contract):
    level: Literal["low", "moderate", "high"]


class Website(Contract):
    url: str = Field(min_length=1, max_length=2048)
    is_official: bool = Field(strict=True)

    @field_validator("url")
    @classmethod
    def http_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or any(char.isspace() for char in value)):
            raise ValueError("Use an HTTP(S) reference without credentials.")
        return value


FactValue = OpeningHours | DurationRange | Admission | Accessibility | Setting | Effort | Website
VALUE_MODELS = {
    Fact.HOURS: OpeningHours, Fact.DURATION: DurationRange, Fact.PRICE: Admission, Fact.ACCESSIBILITY: Accessibility,
    Fact.SETTING: Setting, Fact.EFFORT: Effort, Fact.WEBSITE: Website,
}


class Observation(Contract):
    fact: Fact
    value: FactValue | None
    source_type: Literal["local_catalog", "official_site", "map_provider", "other"]
    source_ref: Reference
    observation_ref: Reference
    scope_key: Reference
    observed_at: AwareDatetime
    source_updated_at: AwareDatetime | None = None
    valid_from: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None
    refresh_after: AwareDatetime | None = None
    verification_status: Literal["unverified", "verified", "rejected"] = "unverified"
    verified_at: AwareDatetime | None = None
    verification_ref: Reference | None = None

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.value is not None and not isinstance(self.value, VALUE_MODELS[self.fact]):
            raise ValueError("The evidence value must match its fact.")
        if self.valid_from and self.valid_until and self.valid_from >= self.valid_until:
            raise ValueError("Evidence validity must have positive length.")
        if self.verification_status == "unverified":
            if self.verified_at is not None or self.verification_ref is not None:
                raise ValueError("Unverified evidence cannot claim verification.")
        elif not self.verified_at or self.verified_at < self.observed_at or not self.verification_ref:
            raise ValueError("Reviewed evidence requires a valid verification timestamp and reference.")
        if self.verification_status == "verified" and self.value is None:
            raise ValueError("Verification requires a structured value.")
        return self


def _clock_minute(value: str, *, allow_midnight_end: bool = False) -> int:
    if value == "24:00" and allow_midnight_end:
        return 1440
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Use a minute-precision clock string.")
    return int(value[:2]) * 60 + int(value[3:])


def normalize_observation(row: dict, *, source_type: str, destination_timezone: str) -> Observation:
    """Adapt a fetched migration-006 row. The caller filters by trusted POI and semantic scope."""
    fact = Fact(row["fact_key"])
    payload = row["value"]
    if payload is not None and (row.get("value_schema_version") != 1 or not isinstance(payload, dict)):
        raise ValueError("Expected a structured version-1 operational value.")
    if fact == Fact.HOURS and payload is not None:
        if payload == {"status": "closed"}:
            payload = {"timezone": destination_timezone, "closed": True}
        elif (set(payload) == {"status", "timezone", "intervals"} and payload["status"] == "open"
              and 1 <= len(payload["intervals"]) <= 56):
            intervals = []
            for interval in payload["intervals"]:
                if set(interval) != {"day", "opens", "closes"}:
                    raise ValueError("Unexpected opening interval fields.")
                start = _clock_minute(interval["opens"])
                end = _clock_minute(interval["closes"], allow_midnight_end=True)
                if start == end:
                    raise ValueError("Equal opening and closing times are ambiguous.")
                intervals.append({"weekday": interval["day"], "start": start, "end": end + (1440 if end < start else 0)})
            payload = {"timezone": payload["timezone"], "weekly": intervals}
        else:
            raise ValueError("Unsupported opening hours payload.")
    return Observation(
        fact=fact, value=VALUE_MODELS[fact].model_validate(payload) if payload is not None else None,
        source_type=source_type,
        **{key: row[key] for key in Observation.model_fields if key not in {"fact", "value", "source_type"} and key in row},
    )


class EvidenceReference(Contract):
    source_ref: Reference
    observation_ref: Reference


class EvidenceDecision(Contract):
    state: Literal["verified", "source_reported", "unknown", "conflicting", "stale"]
    observation: Observation | None = None
    references: tuple[EvidenceReference, ...] = ()

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        expected = {"verified": "verified", "source_reported": "unverified"}.get(self.state)
        if expected is None:
            if self.observation is not None:
                raise ValueError("Unresolved evidence cannot select an observation.")
        elif self.observation is None or self.observation.verification_status != expected or self.observation.value is None:
            raise ValueError("Resolved evidence requires a matching structured observation.")
        return self

    @property
    def suitable_for_hard_constraints(self) -> bool:
        return self.state == "verified"


def reconcile(
    facts: tuple[Observation, ...], fact: Fact, *, scope_key: str, as_of: datetime, start: datetime, end: datetime,
    fallback_max_age: timedelta = timedelta(days=30),
) -> EvidenceDecision:
    if any(clock.utcoffset() is None for clock in (as_of, start, end)) or start >= end or fallback_max_age <= timedelta(0):
        raise ValueError("Use aware timestamps, an ordered applicability interval and a positive freshness limit.")
    usable, stale = [], []
    for item in facts:
        if (item.fact != fact or item.scope_key != scope_key or item.verification_status == "rejected"
                or item.value is None or item.observed_at > as_of or (item.verified_at and item.verified_at > as_of)
                or (item.valid_from and item.valid_from > start) or (item.valid_until and item.valid_until < end)):
            continue
        deadline = item.refresh_after or item.observed_at + fallback_max_age
        (stale if deadline <= as_of else usable).append(item)
    references = tuple(EvidenceReference(source_ref=source, observation_ref=observation)
                       for source, observation in sorted({(item.source_ref, item.observation_ref) for item in usable or stale}))
    if not usable:
        return EvidenceDecision(state="stale" if stale else "unknown", references=references)
    if any(item.value != usable[0].value for item in usable[1:]):
        return EvidenceDecision(state="conflicting", references=references)
    chosen = max(usable, key=lambda item: (
        item.verification_status == "verified", item.observed_at, item.source_ref, item.observation_ref,
    ))
    return EvidenceDecision(state="verified" if chosen.verification_status == "verified" else "source_reported",
                            observation=chosen, references=references)


def local_day_bounds(day: date, timezone: str) -> tuple[datetime, datetime]:
    zone = destination_zone(timezone)

    def local_midnight(value: date) -> datetime:
        midnight = datetime.combine(value, time.min, tzinfo=zone)
        if (midnight.utcoffset() != midnight.replace(fold=1).utcoffset()
                or midnight.astimezone(UTC).astimezone(zone).date() != value):
            raise ValueError("The solver MVP requires an unambiguous destination-local day.")
        return midnight.astimezone(UTC)

    if day in {date.min, date.max}:
        raise ValueError("The destination day must have representable UTC bounds.")
    start, end = local_midnight(day), local_midnight(day + timedelta(days=1))
    if end - start != timedelta(days=1):
        raise ValueError("The solver MVP supports only destination-local 24-hour days.")
    return start, end


def opening_windows(
    hours: OpeningHours, day: date, *, destination_timezone: str,
) -> tuple[MinuteWindow, ...] | None:
    """Use destination-local minutes. None is unknown and an empty tuple means closed."""
    if hours.timezone != destination_timezone:
        raise ValueError("Opening evidence timezone differs from the verified destination.")
    local_day_bounds(day, destination_timezone)
    if hours.closed:
        return ()
    if day in hours.exceptions:
        spans = [(slot.start, min(slot.end, 1440)) for slot in hours.exceptions[day]]
    elif day.isoweekday() in hours.closed_weekdays:
        return ()
    else:
        today = [slot for slot in hours.weekly if slot.weekday == day.isoweekday()]
        previous = day - timedelta(days=1) if day > date.min else None
        previous_slots = hours.exceptions.get(previous)
        if previous_slots is None:
            weekday = (day.isoweekday() - 2) % 7 + 1
            previous_slots = tuple(slot for slot in hours.weekly if slot.weekday == weekday)
        spans = [(slot.start, min(slot.end, 1440)) for slot in today]
        spans += [(0, slot.end - 1440) for slot in previous_slots if slot.end > 1440]
        if not spans:
            return None
    merged: list[MinuteWindow] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1].end:
            start, end = merged[-1].start, max(end, merged[-1].end)
            merged.pop()
        merged.append(MinuteWindow(start=start, end=end))
    return tuple(merged)


class OpeningDecision(Contract):
    eligible: bool
    windows: tuple[MinuteWindow, ...] | None
    status: Literal["verified", "source_reported", "unknown", "stale", "conflicting"]
    reason: Literal["hours_closed", "hours_unverified", "hours_unknown", "hours_outside_day"] | None = None


def assess_opening(
    evidence: EvidenceDecision, day: date, day_window: MinuteWindow, *, destination_timezone: str,
    require_verified: bool,
) -> OpeningDecision:
    """Strictness filters days. Permissive unknowns carry no fabricated opening interval."""
    local_day_bounds(day, destination_timezone)
    hours = evidence.observation.value if evidence.observation else None
    if hours is not None and not isinstance(hours, OpeningHours):
        raise ValueError("Opening eligibility requires opening-hours evidence.")
    windows = opening_windows(hours, day, destination_timezone=destination_timezone) if hours else None
    if windows is None:
        return OpeningDecision(eligible=not require_verified, windows=None,
                               status=evidence.state if hours is None else "unknown", reason="hours_unknown")
    if not windows:
        return OpeningDecision(eligible=False, windows=(), status=evidence.state, reason="hours_closed")
    if require_verified and not evidence.suitable_for_hard_constraints:
        return OpeningDecision(eligible=False, windows=windows, status=evidence.state, reason="hours_unverified")
    clipped = tuple(MinuteWindow(start=max(slot.start, day_window.start), end=min(slot.end, day_window.end))
                    for slot in windows if max(slot.start, day_window.start) < min(slot.end, day_window.end))
    return OpeningDecision(eligible=bool(clipped), windows=clipped, status=evidence.state,
                           reason=None if clipped else "hours_outside_day")


class EnrichmentTarget(Contract):
    poi_id: CatalogID
    name: Reference
    coordinates: Coordinates
    fields: frozenset[Fact] = Field(min_length=1, max_length=7)


class EnrichmentRequest(Contract):
    targets: tuple[EnrichmentTarget, ...] = Field(min_length=1, max_length=30)
    dates: tuple[date, ...] = Field(min_length=1, max_length=14)
    quality: Literal["source_reported", "verified"]
    tool_call_limit: int = Field(strict=True, ge=1, le=100)
    timeout_seconds: int = Field(strict=True, ge=1, le=120)
    concurrency: int = Field(strict=True, ge=1, le=5)
    budget_usd_cents: int = Field(strict=True, ge=0, le=500)

    @model_validator(mode="after")
    def distinct_scope(self) -> Self:
        if len(set(self.dates)) != len(self.dates) or len({target.poi_id for target in self.targets}) != len(self.targets):
            raise ValueError("Enrichment dates and POI targets must be unique.")
        return self


class EnrichmentResult(Contract):
    poi_id: CatalogID
    observations: tuple[Observation, ...] = Field(max_length=100)
    unresolved: frozenset[Fact] = frozenset()
    conflicting: frozenset[Fact] = frozenset()
    warnings: tuple[Reference, ...] = ()


class EnrichmentProvider(Protocol):
    async def enrich(self, request: EnrichmentRequest) -> tuple[EnrichmentResult, ...]: ...
