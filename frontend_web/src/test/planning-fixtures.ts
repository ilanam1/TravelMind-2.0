
import type { Schema } from '../features/catalog/model'
import type { Account, Trip } from '../api/contracts'

export const alice: Account = { id: '02ef7796-6791-4817-ad7c-c6fe06dd3659', email: 'planner@example.test', display_name: 'Planner QA', preferred_language: 'en' }
export const draft: Trip = { id: 'f99249c9-a191-413b-97ab-9cfbfa58d5ee', user_id: alice.id, title: 'Paris gallery weekend',
  status: 'draft', start_date: '2026-12-19', end_date: '2026-12-23', travelers_count: 2,
  created_at: '2026-12-17T11:00:00Z', updated_at: '2026-12-17T11:00:00Z' }
export const tripId = draft.id
export const baselineId = '95d3bbc7-05d9-4b8e-8a2d-79406786e2ec'
export const savedId = '436c7d43-e2ef-4509-aff3-b6dbdcd7886f'
export const proposalId = '671843ee-0d8d-4f58-9923-2324cf3a61a4'
export const originalId = 'c7775420-70a7-41fb-8db0-b267ef4c5e30'
export const canonicalId = 'ef66d787-f522-4512-8ac7-8aee93578da6'
export const inputDigest = 'a'.repeat(64)
export const oldDigest = 'b'.repeat(64)
export const reviewDigest = 'c'.repeat(64)
const candidateDigest = 'd'.repeat(64)
export const expiration = () => new Date(Date.now() + 15 * 60_000).toISOString()
const date = '2026-12-19'
const poiId = 'osm:FR:node:1123'
const position = { latitude: 48.86, longitude: 2.35 }
export const paris: Schema['Destination'] = {
  geonameid: '2988507', name: 'Paris', country_code: 'FR', latitude: position.latitude, longitude: position.longitude,
  admin1_code: '11', admin2_code: '75', timezone: 'Europe/Paris', population: null, destination_type: 'city',
}
export const place: Schema['CatalogPlace'] = { poi_id: poiId, name: 'Gallery by the Seine', category: 'sightseeing', distance_km: .4 }
export const originalRequest: Schema['PlanningRequest'] = {
  geonameid: '2988507', days: [{ date, start: '09:00', end: '17:00', max_visits: 4, breaks: [] }],
  mode: 'selected_visits', pace: 'moderate', transport: 'walking', radius_km: 10, candidate_limit: 8,
  mandatory_poi_ids: [poiId], excluded_poi_ids: [], excluded_categories: [], opening_policy: 'allow_unknown',
}
const schedule: Schema['DailySchedule'] = {
  date, start_location: position, end_location: position, elapsed: { start: 540, end: 620 },
  start_ref: 'day_start', end_ref: 'day_end', end_arrival: 620, unused_minutes: 400,
  visits: [{ poi_id: poiId, order: 1, arrival: 555, visit: { start: 555, end: 605 },
    duration_basis: 'estimated', opening_status: 'unknown' }],
  legs: [{ origin: 'day_start', destination: poiId, depart: 540, arrive: 555, basis: 'estimated' },
    { origin: poiId, destination: 'day_end', depart: 605, arrive: 620, basis: 'estimated' }], waiting: [], breaks: [],
}
export const plan: Schema['PlanningProposal'] = {
  proposal_id: proposalId, trip_id: tripId, trip_revision: '2026-12-17T12:00:00Z', input_sha256: inputDigest,
  destination: { geonameid: '2988507', name: 'Paris', timezone: 'Europe/Paris', coordinates: position },
  algorithm_version: 'fixture', outcome: 'feasible_under_assumptions', solver_outcome: 'optimal',
  utility_points: 1, travel_minutes: 30, visit_minutes: 50, waiting_minutes: 0, break_minutes: 0,
  schedules: [schedule], selected: [{ poi_id: poiId, name: place.name, category: place.category,
    recommendation_score: null, matched_interests: ['museums_art'], coordinates: position }],
  assumptions: ['Opening hours are unknown.'], warnings: [], omitted: [], mandatory_poi_ids: [poiId],
  mandatory_satisfied: [poiId], checks: [{ constraint: 'mandatory_visits', status: 'verified' }],
  base_reward: 1, interest_bonus: 1, travel_penalty: 1, objective: 1, selected_visit_count: 1,
}
export const proposal = (override: Partial<Schema['ProposalResponse']> = {}): Schema['ProposalResponse'] => ({
  proposal: plan, approvable: true, acknowledgment_required: true,
  created_at: '2026-12-17T12:00:00Z', expires_at: expiration(), ...override,
})
const item: Schema['VersionItem'] = {
  id: '3e5c3827-dc54-43d0-bcc1-6655a0ce58cf', day_id: 'f9cec00d-ccb9-40fc-82aa-7b5e337035a1',
  version_id: savedId, poi_id: canonicalId, position: 1, planned_start: '09:15', planned_end: '10:05',
  estimated_duration_minutes: 50, estimated_travel_minutes: 15,
  day: { trip_date: date, day_number: 1 }, poi: { name: place.name, ...position },
}
export const saved = (baseline = false): Schema['SavedVersion'] => ({
  id: baseline ? baselineId : savedId, trip_id: tripId, version_number: baseline ? 1 : 2,
  status: 'active', is_current: true, created_at: '2026-12-17T12:00:00Z', activated_at: '2026-12-17T12:00:00Z',
  plan_snapshot: { schema_version: 1, request: originalRequest, acknowledged_assumptions: true,
    proposal: baseline ? { ...plan, proposal_id: originalId, input_sha256: oldDigest } : plan },
  items: [{ ...item, version_id: baseline ? baselineId : savedId }],
})

type Evidence = NonNullable<Schema['AgentResponse']['evidence']>[number]
const baseline = { version_id: baselineId, version_number: 1, input_sha256: oldDigest }
const timing = { window_start: '09:00', window_end: '17:00', final_visit_end: '10:05',
  return_arrival: '10:20', timeline_end: '10:20', visit_count: 1 }
const knownSpan = { date, order: 1, arrival: '09:15', start: '09:15', end: '10:05' }
export const replanEvidence = (): Schema['ReplanResult'] => {
  const change = { operation: 'shorten_day' as const, day_number: 1, date, end_time: '16:00' }
  return {
    tool: 'preview_trip_changes', status: 'preview_ready', baseline, change, choices: [], issues: [], validation: plan.checks,
    preview: { baseline, change, original_request: originalRequest,
      revised_request: { ...originalRequest, days: [{ ...originalRequest.days[0]!, end: '16:00' }] },
      candidate: plan, validation: plan.checks, optimization_scope: 'full_trip', approval_required: true,
      approval: { expires_at: expiration(), review_sha256: reviewDigest, candidate_sha256: candidateDigest, acknowledgment_required: true },
      diff: { days: [{ date, before: timing, after: { ...timing, window_end: '16:00' }, schedule_changed: false }],
        other_changed_dates: [], retained: [{ canonical_poi_id: canonicalId, before: knownSpan, after: knownSpan }],
        removed: [], added: [], mandatory_preserved: true, mandatory_added: [] },
    },
  }
}
export const preferenceEvidence: Schema['PreferenceResult'] = {
  tool: 'propose_preference_changes', status: 'review_required', scope: 'trip',
  interpreted: [{ interest: 'museums_art', level: 'like' }],
  proposal: { scope: 'trip', revision: '"2026-12-17T12:00:00Z"', before: { museums_art: 0 }, after: { museums_art: 3 },
    patch: { interests: { museums_art: 3 }, unset_interests: [] } },
}
export const evidenceFixtures: Evidence[] = [
  { tool: 'get_current_itinerary', status: 'ok', truncated: true, overview_complete: true, version_id: baselineId, version_number: 1,
    items: [{ id: item.id, poi_id: item.poi_id, name: place.name, date, position: 1, planned_start: '09:15', planned_end: '10:05' }] },
  { tool: 'search_trip_pois', status: 'ok', destination: 'Paris', items: [place] },
  { tool: 'recommend_trip_pois', status: 'ok', destination: 'Paris',
    constraints: { limit: 1, radius_km: 10, included_categories: [], excluded_categories: [], temporary_interests: [] },
    unavailable_facts: ['opening_hours'], ranking: {
      radius_km: 10, requested_limit: 1, candidate_count: 5, result_count: 1, preferences: { interests: [] },
      requested_method: 'personalized', applied_method: 'personalized', applied_weights: { interest: .85, distance: .15 },
      mapping_version: 'catalog-interest-v2', scoring_version: 'interest-cosine-distance-v1', enrichment_status: 'matched',
      enrichment_available: true, interest_coverage: { museums_art: 3 }, unsupported_interests: [],
      personalization_available: true, personalization_applied: true, learned_personalization_applied: false,
      learned_ranking_adjusted: false, warnings: [], retrieval: {
        candidate_limit: 5, within_radius: 5, eligible_within_radius: 5, excluded_category: 0,
        invalid: 0, duplicate_rows: 0, conflicting_ids: 0, reserved_count: 0,
      },
      results: [{ ...place, ...position, country_code: 'FR', final_score: 80, interest_score: .8, distance_score: .8,
        ranking_method: 'personalized', personalized: true, merged_poi_ids: [], aliases: [], matched_interests: [{
          interest: 'museums_art', user_weight: 4, feature_strength: .8, contribution: .8, preference_origin: 'trip',
          evidence: { provider: 'osm', field: 'primary_category', value: 'gallery' },
        }], feature_profile: { mapping_version: 'catalog-interest-v2', features: [], status: 'mapped',
          conflicting_sources: false, source_metadata_incomplete: false },
        unestablished_interests: [], interest_evidence_insufficient: false, scoring_version: 'interest-cosine-distance-v1' }],
    },
  },
  preferenceEvidence,
  replanEvidence(),
  { tool: 'get_trip_weather', status: 'partial_forecast', destination: 'Paris', timezone: 'Europe/Paris',
    source: 'Open-Meteo', source_url: 'https://open-meteo.com/', units: { temperature: '°C',
      precipitation_probability: '%', precipitation: 'mm', wind_speed: 'km/h', weather_code: 'wmo code' },
    days: [{ date, temperature_min: 8, temperature_max: 12, precipitation_probability_max: 30, precipitation_sum: null,
      wind_speed_max: 8, weather_code: 2, condition: 'Partly cloudy', missing_fields: ['precipitation_sum'], suggestions: [] }],
    unavailable_periods: [{ start: '2026-12-20', end: '2026-12-20', reason: 'outside_forecast' }],
  },
  { tool: 'get_trip_knowledge', status: 'grounded', entity: {
    kind: 'destination', name: 'Paris', country_code: 'FR', timezone: 'Europe/Paris', source: { kind: 'geonames', reference: '2988507' },
  }, choices: [], missing_properties: [], unverified_properties: ['history', 'opening_hours'], retrieval: null, passages: [] },
]
