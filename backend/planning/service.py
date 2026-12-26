from dataclasses import dataclass
from datetime import UTC, datetime
import re
from uuid import UUID

import duckdb
import httpx
from starlette.concurrency import run_in_threadpool

from ..accommodation import lodging_sql
from ..catalog_identity import SelectionError, TrustedPOICatalog
from ..pois import _identity_columns
from ..config import Settings
from ..db import DatasetUnavailable, DuckDBQueryService
from ..destinations import DestinationSearchService
from ..discovery_store import DiscoveryOverlay
from ..models import Trip
from ..personalized_memory import PersonalizedMemoryAgent
from ..poi_registry import canonical_anchor
from ..preference_store import PreferenceStore
from ..recommendation_api import RecommendationRequest, generate_recommendations
from ..recommendations.catalog import INELIGIBLE_CATEGORIES, RecommendationCatalog, _catalog_digest
from ..recommendations.features import category_key
from ..recommendations.near_duplicates import Suggestion, near_duplicate
from ..recommendations.preferences import ResolvedPreferences, resolve_preferences
from ..supabase import SupabaseError, SupabaseSession, local_supabase_origin, require_matching_destination, supabase_request
from .candidates import PlanningCandidate, from_trusted_poi, select_candidates
from .models import Coordinates, PlanningIssue, PlanningRequest, VerifiedDestination
from .operational_data import Observation, normalize_observation
from .prepared import OPERATIONAL_SCOPE, PreparedPlan, prepare_assignments
from .travel_time import StraightLineTravelTime, TravelTimeProvider, _distance_km
from .visit_duration import resolve_duration


@dataclass(frozen=True)
class CatalogInputs:
    destination: VerifiedDestination
    candidates: tuple[PlanningCandidate, ...]
    exclusions: tuple[PlanningCandidate, ...]
    blockers: tuple[PlanningIssue, ...]
    snapshot: tuple[str, ...]


class PlanningService:
    def __init__(self, settings: Settings, *, travel: TravelTimeProvider | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, memory: PersonalizedMemoryAgent | None = None,
                 overlay: DiscoveryOverlay | None = None) -> None:
        self.settings = settings
        self.db = DuckDBQueryService()
        self.destinations = DestinationSearchService(self.db, settings.geonames_path)
        self.catalog = RecommendationCatalog(self.db, settings.pois_path, overlay=overlay)
        self.identity_catalog = TrustedPOICatalog(self.db, settings.pois_path, overlay=overlay)
        self.travel = travel or StraightLineTravelTime()
        self.transport = transport
        self.memory = memory

    async def preferences_for(self, session: SupabaseSession, trip: Trip, global_values, trip_values) -> ResolvedPreferences:
        learned = ()
        if trip.destination is not None and self.memory is not None:
            _, learned = await self.memory.recommendation_profile(session)
        return resolve_preferences(global_values, trip_values, learned_preferences=learned)

    def _snapshot(self) -> tuple[str, ...]:
        try:
            return tuple(_catalog_digest(path) if path.is_file() else "missing" for path in
                         (self.settings.pois_path, self.settings.geonames_path, self.catalog.features_path))
        except OSError:
            raise DatasetUnavailable from None

    def _collect(self, trip: Trip, request: PlanningRequest, preferences: ResolvedPreferences) -> CatalogInputs:
        request.validate_trip_dates(trip)
        require_matching_destination(trip.destination, request.geonameid)
        snapshot = self._snapshot()
        destination = trip.destination or self.destinations.lookup(request.geonameid)
        if destination is None:
            raise SupabaseError(404, "destination_not_found", "A usable GeoNames destination was not found.")
        try:
            center = VerifiedDestination(
                geonameid=destination.geonameid, name=destination.name, timezone=destination.timezone,
                coordinates=Coordinates(latitude=destination.latitude, longitude=destination.longitude),
            )
        except ValueError:
            raise SupabaseError(422, "timezone_unavailable", "Planning requires a usable destination timezone.") from None
        ranked = {}
        if request.mode == "new_proposal" and len(request.mandatory_poi_ids) < request.candidate_limit:
            response = generate_recommendations(
                self.destinations, self.catalog, self.settings.recommendation_candidate_limit, trip.id,
                RecommendationRequest(geonameid=request.geonameid, radius_km=request.radius_km,
                                      limit=request.candidate_limit, excluded_categories=sorted(request.excluded_categories)),
                preferences, resolved=destination,
                memory_status="enabled" if any(item.origin == "learned" for item in preferences.interests) else None,
            )
            ranked = {item.poi_id: item for item in response.results}
        ids = tuple(dict.fromkeys((*request.mandatory_poi_ids, *ranked, *request.excluded_poi_ids)))
        # The same accommodation rule as search and recommendations: lodging is labelled `accommodation` here, so candidate
        # selection and the independent validator exclude it through the existing ineligible-category checks.
        stamp = self.settings.pois_path.stat() if ids else None
        category_rows = self.db.query(self.settings.pois_path, f"""
            SELECT poi_id, CASE WHEN {lodging_sql(_identity_columns(self.settings.pois_path, stamp.st_mtime_ns, stamp.st_size))}
                                THEN 'accommodation' ELSE travel_category END AS travel_category
            FROM read_parquet(?) WHERE list_contains(?::VARCHAR[], poi_id)
        """, list(ids)) if ids else []
        categories = {row["poi_id"]: row["travel_category"] for row in category_rows}
        accepted, exclusions, blockers = [], [], []
        suggested: list[Suggestion] = []
        excluded_categories = set(INELIGIBLE_CATEGORIES) | request.excluded_categories
        for poi_id in ids:
            required = poi_id in request.mandatory_poi_ids
            excluded = poi_id in request.excluded_poi_ids
            if not excluded and not required and len(accepted) == request.candidate_limit:
                continue
            try:
                if poi_id.startswith("ext:"):
                    poi = self.identity_catalog.lookup(poi_id, destination_id=trip.destination.geonameid if trip.destination else None)
                else:
                    poi = self.identity_catalog.lookup(poi_id)
            except SelectionError as error:
                if required:
                    code = "identity_conflict" if error.status == 409 else "identity_unresolved"
                    blockers.append(PlanningIssue(code=code, poi_id=poi_id))
                continue
            if poi.snapshot_sha256 != snapshot[0]:
                raise DatasetUnavailable()
            category = poi.provenance.get("category") if poi_id.startswith("ext:") else categories[poi_id]
            location = (poi.name, category, poi.latitude, poi.longitude)
            coords = Coordinates(latitude=poi.latitude, longitude=poi.longitude)
            if not excluded:
                reason = None
                if _distance_km(center.coordinates, coords) > request.radius_km:
                    reason = "outside_scope"
                elif category_key(category) in excluded_categories:
                    reason = "mandatory_excluded"
                if reason:
                    if required:
                        blockers.append(PlanningIssue(code=reason, poi_id=poi_id))
                    continue
                if trip.destination and not required and near_duplicate(location, suggested, trip.destination.name):
                    continue
                suggested.append(location)
            candidate = from_trusted_poi(
                poi, category=category, duration=resolve_duration(pace=request.pace, category=category),
                recommendation=ranked.get(poi_id),
            )
            (exclusions if excluded else accepted).append(candidate)
        if snapshot != self._snapshot():
            raise DatasetUnavailable()
        return CatalogInputs(center, tuple(accepted), tuple(exclusions), tuple(blockers), snapshot)

    def _assemble(
        self, trip: Trip, request: PlanningRequest, preferences: ResolvedPreferences, source: CatalogInputs,
        as_of: datetime, identities: dict[str, UUID], observations: dict[UUID, tuple[Observation, ...]],
    ) -> PreparedPlan:
        ready = tuple(item.model_copy(update={
            "effective_poi_id": identities.get(item.poi_id),
            "observations": observations.get(identities.get(item.poi_id) or canonical_anchor(item.provider_key), ()),
        }) for item in source.candidates)
        blocked_identities = frozenset(
            identity for item in source.exclusions for identity in (item.provider_key, identities.get(item.poi_id))
            if identity is not None
        )
        blockers = list(source.blockers)
        provider_identities = {}
        for item in ready:
            if item.effective_poi_id:
                provider_identities.setdefault(item.provider_key, set()).add(item.effective_poi_id)
        conflicts = {key for key, values in provider_identities.items() if len(values) > 1}
        ready = tuple(item.model_copy(update={
            "effective_poi_id": next(iter(provider_identities[item.provider_key])),
            "observations": observations.get(next(iter(provider_identities[item.provider_key])), ()),
        }) if item.provider_key in provider_identities and item.provider_key not in conflicts else item for item in ready)
        representatives = {}
        aliases = {}
        for item in ready:
            if item.poi_id not in request.mandatory_poi_ids:
                continue
            if item.provider_key in conflicts:
                blockers.append(PlanningIssue(code="identity_conflict", poi_id=item.poi_id))
                continue
            if item.provider_key in blocked_identities or item.effective_poi_id in blocked_identities:
                blockers.append(PlanningIssue(code="mandatory_excluded", poi_id=item.poi_id))
                continue
            identity = item.effective_poi_id or item.provider_key
            aliases[item.poi_id] = representatives.setdefault(identity, item.poi_id)
        collapsed = tuple(item for item in ready
                          if item.provider_key not in conflicts and aliases.get(item.poi_id, item.poi_id) == item.poi_id)
        subset_request = request.model_copy(update={"mandatory_poi_ids": tuple(representatives.values())})
        selection = select_candidates(subset_request, collapsed, excluded_identities=blocked_identities)
        return prepare_assignments(
            trip, request, source.destination, selection.candidates, aliases, self.travel,
            as_of=as_of, blockers=tuple(blockers) + selection.conflicts,
            preferences=preferences.vector, snapshot=source.snapshot,
        )

    def prepare(self, trip: Trip, request: PlanningRequest, preferences: ResolvedPreferences, *,
                as_of: datetime | None = None) -> PreparedPlan:
        """Offline entry with trusted trip/preferences and no privileged reads."""
        source = self._collect(trip, request, preferences)
        return self._assemble(trip, request, preferences, source, as_of or datetime.now(UTC), {}, {})

    async def prepare_owned(self, session: SupabaseSession, trip_id: UUID, request: PlanningRequest) -> PreparedPlan:
        trip = await session.trip(trip_id)
        request.validate_trip_dates(trip)
        store = PreferenceStore(session)
        trip_pref = await store.trip_row(trip_id)
        global_pref = await store.global_row()
        if trip_pref.updated_at != trip.updated_at:
            raise SupabaseError(409, "preference_conflict", "The trip changed during planning preparation.")
        preferences = await self.preferences_for(session, trip, global_pref.preferences().interests,
                                                 trip_pref.preferences().interests)
        source = await run_in_threadpool(self._collect, trip, request, preferences)
        identities, observations = ({}, {}) if source.blockers else await self._operational(source)
        return await run_in_threadpool(
            self._assemble, trip, request, preferences, source, datetime.now(UTC), identities, observations,
        )

    async def propose_owned(self, session: SupabaseSession, trip_id: UUID, request: PlanningRequest):
        from .optimizer import optimize

        prepared = await self.prepare_owned(session, trip_id, request)
        return await run_in_threadpool(optimize, prepared)

    def _registered(self, candidates: tuple[PlanningCandidate, ...]) -> dict[str, UUID]:
        path = self.settings.poi_registry_path
        if not candidates or not path.is_file():
            return {}
        keys = {}
        for item in candidates:
            keys.setdefault((item.provider_key.namespace, item.provider_key.record_id), []).append(item.poi_id)
        try:
            with duckdb.connect(str(path), read_only=True, config={"autoload_known_extensions": "false",
                                                                 "autoinstall_known_extensions": "false"}) as db:
                accepted = {}
                for (name, record), catalog_ids in keys.items():
                    row = db.execute("""
                        SELECT last_effective_poi_id FROM accepted_poi_identity_v1
                        WHERE source_name=? AND source_record_id=? AND last_promoted_at IS NOT NULL
                          AND last_effective_poi_id IS NOT NULL
                    """, [name, record]).fetchone()
                    if row:
                        accepted.update(dict.fromkeys(catalog_ids, row[0]))
                return accepted
        except duckdb.Error:
            raise SupabaseError(503, "poi_registry_unavailable", "Known POI identities could not be read.") from None

    async def _operational(self, source: CatalogInputs) -> tuple[dict, dict]:
        known = await run_in_threadpool(self._registered, (*source.candidates, *source.exclusions))
        if not known:
            return {}, {}
        origin = local_supabase_origin(self.settings.supabase_url)
        secret = self.settings.supabase_server_secret
        if secret is None or not re.fullmatch(r"sb_secret_[A-Za-z0-9_-]{10,}", secret.get_secret_value()):
            raise SupabaseError(503, "operational_reader_not_configured", "Known POI evidence could not be read.")
        async with httpx.AsyncClient(base_url=origin, headers={"apikey": secret.get_secret_value()}, timeout=5,
                                     follow_redirects=False, trust_env=False, transport=self.transport) as client:
            return await _fetch_operational(client, known, source)


async def _fetch_operational(client: httpx.AsyncClient, known: dict[str, UUID], source: CatalogInputs) -> tuple[dict, dict]:
    async def rows(table: str, key: str, ids: set[UUID], **options) -> list[dict]:
        encoded = "in.(" + ",".join(sorted(map(str, ids))) + ")"
        reply = await supabase_request(client, "GET", f"/rest/v1/{table}", params={key: encoded, **options})
        if reply.status_code == 200:
            try:
                payload = reply.json()
                if isinstance(payload, list) and all(isinstance(row, dict) for row in payload):
                    return payload
            except ValueError:
                pass
        raise SupabaseError(503, "operational_reader_unavailable", "Known POI evidence could not be read.")

    try:
        for _ in range(16):
            current = set(known.values())
            redirects = await rows("poi_identity_redirects", "from_poi_id", current,
                                   select="from_poi_id,to_poi_id")
            targets = {UUID(row["from_poi_id"]): UUID(row["to_poi_id"]) for row in redirects}
            if len(targets) != len(redirects) or targets.keys() - current:
                raise ValueError("Invalid redirect origin.")
            if not targets:
                break
            known = {poi_id: targets.get(identity, identity) for poi_id, identity in known.items()}
        else:
            raise ValueError("Redirect chain exceeded the supported bound.")
        ids = {known[item.poi_id] for item in source.candidates if item.poi_id in known}
        observations = {}
        # Query each authorized POI separately, so a noisy venue cannot hide another POI's conflicts.
        for identity in sorted(ids):
            records = await rows(
                "poi_operational_observations", "poi_id", {identity}, scope_key=f"eq.{OPERATIONAL_SCOPE}",
                fact_key="in.(opening_hours,visit_duration)", limit=101,
                order="observed_at.desc,source_ref.asc,observation_ref.asc",
            )
            if len(records) > 100 or any(
                UUID(row["poi_id"]) != identity or row["scope_key"] != OPERATIONAL_SCOPE
                or row["fact_key"] not in {"opening_hours", "visit_duration"} for row in records
            ):
                raise ValueError("Observation bounds or scope invalid.")
            observations[identity] = tuple(
                normalize_observation(row, source_type="other", destination_timezone=source.destination.timezone)
                for row in records
            )
        return known, observations
    except (ValueError, TypeError, KeyError):
        raise SupabaseError(503, "operational_reader_unavailable", "Known POI evidence could not be read safely.") from None
