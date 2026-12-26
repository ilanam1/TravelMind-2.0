
import { ApiError } from '../../api/client'
import { interests } from '../catalog/model'
import type { Schema } from '../catalog/model'
import { calendarDate, checks, digest, isPlan, object, timestamp, uuid } from '../planning/contracts'
import type { AgentTurn } from '../planning/contracts'
import { isPreferenceTag } from '../preferences/api'

type Evidence = NonNullable<Schema['AgentResponse']['evidence']>[number]
const number = (value: unknown) => typeof value === 'number' && Number.isFinite(value)
const optionalString = (value: unknown) => value == null || typeof value === 'string'
const textArray = (value: unknown) => Array.isArray(value) && value.every(item => typeof item === 'string')
const oneOf = (value: unknown, list: string[]) => typeof value === 'string' && list.includes(value)
const rows = (value: unknown, predicate: (row: Record<string, unknown>) => boolean): boolean =>
  Array.isArray(value) && value.every(item => object(item) && predicate(item))
const knownInterest = (value: unknown) => typeof value === 'string' && Object.hasOwn(interests, value)
const knownOrigin = (value: unknown) => oneOf(value, ['temporary', 'trip', 'global', 'learned', 'unspecified'])
const weights = (value: unknown): value is Record<string, number> => object(value) && Object.entries(value).every(([key, entry]) =>
  knownInterest(key) && typeof entry === 'number' && Number.isInteger(entry) && entry >= 0 && entry <= 5)
const place = (item: Record<string, unknown>) => typeof item.poi_id === 'string' && item.poi_id.length > 0
  && typeof item.name === 'string' && number(item.distance_km) && optionalString(item.category)

// Stage 6.23D: sources are metadata resolved by the server; they are still treated as untrusted display data here.
// A link is kept only when it is an https Wikivoyage URL without credentials; anything else is shown as plain text.
export function safeSourceUrl(value: unknown): string | null {
  if (typeof value !== 'string' || value.length > 600) return null
  try {
    const url = new URL(value)
    const host = url.hostname.toLowerCase()
    const trusted = host === 'wikivoyage.org' || host.endsWith('.wikivoyage.org')
    return url.protocol === 'https:' && !url.username && !url.password && trusted ? url.href : null
  } catch { return null }
}
const clip = (value: string, limit: number) => value.length > limit ? value.slice(0, limit) : value
const knowledgeStatuses = ['supported', 'partial', 'insufficient', 'unverified', 'scope_unresolved', 'unavailable']
export function verifiedKnowledge(value: unknown): Schema['KnowledgeAnswer'] | undefined {
  if (!object(value) || !oneOf(value.evidence_status, knowledgeStatuses) || !Array.isArray(value.sources)) return
  const sources: Schema['CitedSource'][] = []
  for (const item of value.sources.slice(0, 12)) {
    if (!object(item) || typeof item.title !== 'string' || !item.title.trim() || typeof item.ref !== 'string'
      || typeof item.revision !== 'string' || typeof item.license !== 'string' || typeof item.attribution !== 'string'
      || !optionalString(item.section)) return
    sources.push({
      ref: clip(item.ref, 20), refs: textArray(item.refs) ? (item.refs as string[]).slice(0, 6) : [],
      title: clip(item.title, 200), section: typeof item.section === 'string' ? clip(item.section, 300) : null,
      url: safeSourceUrl(item.url), revision: clip(item.revision, 80), license: clip(item.license, 120),
      attribution: clip(item.attribution, 300), kind: 'wikivoyage_snapshot',
      time_sensitivity: oneOf(item.time_sensitivity, ['possibly_time_sensitive', 'no_signal_detected', 'unknown'])
        ? item.time_sensitivity as Schema['CitedSource']['time_sensitivity'] : 'unknown',
    })
  }
  // Sources can accompany only a supported or partial answer; nothing else may present them as the basis.
  const usable = value.evidence_status === 'supported' || value.evidence_status === 'partial'
  return {
    evidence_status: value.evidence_status as Schema['KnowledgeAnswer']['evidence_status'],
    retrieval_strategy: oneOf(value.retrieval_strategy, ['dense', 'hybrid', 'lexical'])
      ? value.retrieval_strategy as Schema['KnowledgeAnswer']['retrieval_strategy'] : null,
    retrieval_mode: oneOf(value.retrieval_mode, ['dense', 'hybrid', 'lexical_only', 'none'])
      ? value.retrieval_mode as Schema['KnowledgeAnswer']['retrieval_mode'] : 'none',
    degraded: value.degraded === true, sources: usable ? sources : [], snapshot_notice: true,
    currency: oneOf(value.currency, ['snapshot_only', 'verified_current_available']) ? value.currency as Schema['KnowledgeAnswer']['currency'] : 'not_applicable',
  }
}

export function verifiedTurn(value: unknown): AgentTurn {
  if (!object(value) || !oneOf(value.language, ['en', 'he', 'ru'])
    || !oneOf(value.outcome, ['answered', 'preview', 'clarification', 'unsupported', 'failed'])
    || typeof value.message !== 'string' || !value.message.trim()) throw new ApiError('invalid-response')
  return {
    message: value.message, language: value.language as AgentTurn['language'], outcome: value.outcome as AgentTurn['outcome'],
    evidence: Array.isArray(value.evidence) ? value.evidence.slice(0, 12) : [],
    thread_id: typeof value.thread_id === 'string' ? value.thread_id : null,
    message_id: typeof value.message_id === 'string' ? value.message_id : null,
    knowledge_basis: oneOf(value.knowledge_basis, ['evidence', 'general', 'mixed', 'none'])
      ? value.knowledge_basis as AgentTurn['knowledge_basis'] : null,
    action_state: oneOf(value.action_state, ['none', 'clarification_required', 'proposal_ready', 'proposal_failed'])
      ? value.action_state as AgentTurn['action_state'] : undefined,
    knowledge: verifiedKnowledge(value.knowledge),
    ...(value.replayed === true ? { replayed: true } : {}),
  }
}

function itinerary(value: Record<string, unknown>) {
  return value.status === 'no_active_itinerary' || (value.status === 'ok' && uuid(value.version_id)
    && number(value.version_number) && typeof value.truncated === 'boolean'
    && rows(value.items, item => typeof item.name === 'string' && calendarDate(item.date)
      && optionalString(item.planned_start) && optionalString(item.planned_end)))
}
function recommendation(value: Record<string, unknown>) {
  if (!oneOf(value.status, ['ok', 'no_matches', 'destination_required']) || !optionalString(value.destination)
    || !textArray(value.unavailable_facts)) return false
  const r = value.ranking
  return r == null ? value.status !== 'ok' : object(r) && number(r.candidate_count) && number(r.result_count)
    && oneOf(r.applied_method, ['distance', 'unweighted', 'personalized']) && textArray(r.unsupported_interests)
    && rows(r.results, item => place(item) && number(item.final_score) && number(item.distance_score)
      && Array.isArray(item.unestablished_interests) && item.unestablished_interests.every(knownInterest)
      && rows(item.matched_interests, match => knownInterest(match.interest)
        && (match.preference_origin == null || knownOrigin(match.preference_origin))
        && object(match.evidence) && typeof match.evidence.provider === 'string'))
}
function preference(value: Record<string, unknown>) {
  if (!oneOf(value.status, ['review_required', 'temporary', 'unchanged', 'trip_not_draft'])
    || !oneOf(value.scope, ['global', 'trip', 'temporary'])
    || !rows(value.interpreted, item => knownInterest(item.interest) && oneOf(item.level, ['like', 'strong_like', 'dislike', 'clear']))) return false
  if (value.status !== 'review_required') return true
  const p = value.proposal
  if (!object(p) || !oneOf(p.scope, ['global', 'trip']) || p.scope !== value.scope || !isPreferenceTag(p.revision)
    || !weights(p.before) || !weights(p.after) || !object(p.patch)
    || Object.keys(p.patch).some(key => !['interests', 'unset_interests'].includes(key))) return false
  const patch = p.patch
  if ((patch.interests !== undefined && !weights(patch.interests))
    || (patch.unset_interests !== undefined && !(Array.isArray(patch.unset_interests) && patch.unset_interests.every(knownInterest)))) return false
  const expected = { ...p.before, ...(object(patch.interests) ? patch.interests : {}) }
  for (const interest of (patch.unset_interests as string[] | undefined) ?? []) {
    if (object(patch.interests) && Object.hasOwn(patch.interests, interest)) return false
    delete expected[interest]
  }
  const after = p.after as Record<string, unknown>
  return Object.keys(expected).length === Object.keys(after).length
    && Object.entries(expected).every(([interest, weight]) => after[interest] === weight)
}
const visitTiming = (value: unknown) => value === null || (object(value) && calendarDate(value.date) && number(value.order)
  && typeof value.start === 'string' && typeof value.end === 'string' && typeof value.arrival === 'string')
const visitChange = (row: Record<string, unknown>) => uuid(row.canonical_poi_id) && visitTiming(row.before) && visitTiming(row.after)
const dayTiming = (row: unknown) => object(row) && typeof row.window_start === 'string' && typeof row.window_end === 'string'
const resolvedPlace = (value: unknown) => object(value) && uuid(value.canonical_poi_id)
  && typeof value.catalog_id === 'string' && typeof value.name === 'string'
const changeValue = (value: Record<string, unknown>): boolean => {
  switch (value.operation) {
    case 'shorten_day': return calendarDate(value.date) && number(value.day_number) && typeof value.end_time === 'string'
    case 'change_day_start':
    case 'extend_day': return calendarDate(value.date) && number(value.day_number) && typeof value.time === 'string'
    case 'change_pace': return oneOf(value.pace, ['relaxed', 'moderate', 'intensive']) && oneOf(value.previous, ['relaxed', 'moderate', 'intensive'])
    case 'add_poi':
    case 'remove_poi': return resolvedPlace(value.poi)
    case 'replace_poi': return resolvedPlace(value.removed) && resolvedPlace(value.added)
    default: return false
  }
}

function replan(value: Record<string, unknown>, trip: string) {
  if (!oneOf(value.status, ['preview_ready', 'no_active_itinerary', 'unsupported_snapshot', 'clarification_required', 'invalid_change',
    'infeasible_constraints', 'stale_itinerary', 'planning_unavailable', 'unsupported_change'])) return false
  if (value.status !== 'preview_ready') return true
  const preview = value.preview
  if (!object(preview) || !object(preview.baseline) || !uuid(preview.baseline.version_id) || !digest(preview.baseline.input_sha256)
    || !number(preview.baseline.version_number) || !isPlan(preview.candidate, trip) || !checks(preview.validation)
    || !object(preview.change) || !(preview.change.operation === 'group'
      ? rows(preview.change.changes, changeValue) : changeValue(preview.change)) || !object(preview.diff)
    || preview.approval_required !== true || preview.optimization_scope !== 'full_trip') return false
  const diff = preview.diff
  if (!rows(diff.days, row => calendarDate(row.date) && dayTiming(row.before) && dayTiming(row.after)
    && typeof row.schedule_changed === 'boolean') || !rows(diff.added, visitChange) || !rows(diff.removed, visitChange)
    || !rows(diff.retained, visitChange) || typeof diff.mandatory_preserved !== 'boolean' || !textArray(diff.other_changed_dates)) return false
  const a = preview.approval
  return a == null || (object(a) && digest(a.review_sha256) && digest(a.candidate_sha256)
    && timestamp(a.expires_at) && typeof a.acknowledgment_required === 'boolean')
}

function weather(value: Record<string, unknown>) {
  return typeof value.status === 'string' && value.source === 'Open-Meteo' && optionalString(value.destination)
    && optionalString(value.timezone) && (value.units == null || (object(value.units)
      && value.units.temperature === '°C' && value.units.precipitation_probability === '%' && value.units.precipitation === 'mm'
      && value.units.wind_speed === 'km/h'))
    && rows(value.days, day => calendarDate(day.date) && optionalString(day.condition)
      && ['temperature_min', 'temperature_max', 'precipitation_probability_max', 'precipitation_sum', 'wind_speed_max']
        .every(field => day[field] === null || number(day[field])) && textArray(day.suggestions) && textArray(day.missing_fields))
    && rows(value.unavailable_periods, period => calendarDate(period.start) && calendarDate(period.end) && typeof period.reason === 'string')
}
function knowledge(value: Record<string, unknown>) {
  const entity = value.entity
  return typeof value.status === 'string' && textArray(value.missing_properties) && textArray(value.unverified_properties)
    && rows(value.choices, choice => typeof choice.name === 'string' && number(choice.distance_km))
    && (value.status !== 'grounded' || (object(entity) && typeof entity.name === 'string' && optionalString(entity.country_code)
      && optionalString(entity.timezone) && optionalString(entity.category) && object(entity.source)
      && oneOf(entity.source.kind, ['geonames', 'saved_trip_destination', 'integrated_poi_catalog'])
      && optionalString(entity.source.reference)))
}

function attraction(value: Record<string, unknown>) {
  return oneOf(value.status, ['ok', 'destination_required', 'ambiguous_destination', 'attraction_not_found',
    'ambiguous_attraction', 'source_unverified', 'unavailable']) && optionalString(value.name)
    && rows(value.facts, fact => typeof fact.field === 'string' && oneOf(fact.status, ['verified', 'unknown', 'stale', 'conflicting'])
      && optionalString(fact.summary) && textArray(fact.source_urls) && (fact.valid_until == null || timestamp(fact.valid_until)))
}

// Stage 6.23F-R1: tool results the server may store with a message and show again as a read-only snapshot. Everything else (search,
// recommendations, proposals) needs its live context and is never restored, even if a payload claims to be one.
export const restorableTools = ['get_attraction_details', 'get_trip_weather', 'get_current_itinerary'] as const

/** Server-verified saved cards of a stored message, validated again with the same validators as a live reply. At most 3. */
export function restoredCards(value: unknown, trip: string): Evidence[] {
  if (!Array.isArray(value)) return []
  const cards: Evidence[] = []
  for (const item of value.slice(0, 3)) {
    const card = evidenceFor(item, trip)
    const displayable = card?.tool === 'get_trip_weather' ? card.status === 'forecast' || card.status === 'partial_forecast' : card?.status === 'ok'
    if (card && (restorableTools as readonly string[]).includes(card.tool) && displayable) cards.push(card)
  }
  return cards
}

export function evidenceFor(value: unknown, trip: string): Evidence | undefined {
  if (!object(value)) return
  let valid = false
  switch (value.tool) {
    case 'get_current_itinerary': valid = itinerary(value); break
    case 'search_trip_pois':
      valid = oneOf(value.status, ['ok', 'no_matches', 'destination_required']) && optionalString(value.destination)
        && (value.items == null ? value.status !== 'ok' : rows(value.items, place)); break
    case 'recommend_trip_pois': valid = recommendation(value); break
    case 'propose_preference_changes': valid = preference(value); break
    case 'preview_trip_changes': valid = replan(value, trip); break
    case 'get_trip_weather': valid = weather(value); break
    case 'get_trip_knowledge': valid = knowledge(value); break
    case 'get_attraction_details': valid = attraction(value); break
  }
  if (valid) return value as unknown as Evidence
}
