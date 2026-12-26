
import { ApiError } from '../../api/client'
import { isTripId } from '../trips/data'
import type { Schema } from '../catalog/model'

export const planningDeadline = 30_000
// The server stops a chat request after 75 s; waiting longer keeps the client from reporting a failure for a reply that still arrives.
export const chatDeadline = 85_000
export const proposalPath = '/trips/{trip_id}/planning/proposals/{proposal_id}' as const
export const approvalPath = '/trips/{trip_id}/planning/proposals/{proposal_id}/approve' as const
export const versionPath = '/trips/{trip_id}/itinerary/versions/{version_id}' as const

export type Plan = Schema['PlanningProposal']
export type PlanningRequest = Schema['PlanningRequest']
export type SavedVersion = Schema['SavedVersion']
export type Proposal = Schema['ProposalResponse']
export type Approval = Schema['ApproveProposal']
export type VersionSummary = Schema['VersionSummary']
export type AgentTurn = Pick<Schema['AgentResponse'], 'message' | 'outcome' | 'language' | 'code' | 'thread_id' | 'message_id' | 'knowledge_basis'>
  & Partial<Pick<Schema['AgentResponse'], 'replayed'>>
  & { evidence: unknown[]; action_state?: Schema['AgentResponse']['action_state']; knowledge?: Schema['KnowledgeAnswer'] }

export const object = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
export const uuid = (value: unknown): value is string => typeof value === 'string' && isTripId(value)
export const digest = (value: unknown): value is string => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)
export const timestamp = (value: unknown): value is string => typeof value === 'string' && Number.isFinite(Date.parse(value))
export const approvableOutcome = (value: unknown) => value === 'feasible' || value === 'feasible_under_assumptions' || value === 'provisional'
export const calendarDate = (value: unknown): value is string => {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false
  const date = new Date(value + 'T00:00:00Z')
  return Number.isFinite(date.valueOf()) && date.toISOString().slice(0, 10) === value
}
export const words = (value: string) => value.replaceAll('_', ' ')
const textList = (value: unknown) => Array.isArray(value) && value.every(item => typeof item === 'string')
const minute = (value: unknown): value is number => typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 1440
const span = (value: unknown) => object(value) && minute(value.start) && minute(value.end) && value.start <= value.end
export const checks = (value: unknown): value is Schema['ConstraintCheck'][] => Array.isArray(value) &&
  value.every(item => object(item) && typeof item.constraint === 'string'
    && ['violated', 'satisfied_under_estimates', 'verified', 'not_evaluable'].some(status => status === item.status))
const named = (value: unknown) => object(value) && typeof value.name === 'string' && typeof value.poi_id === 'string'
const schedule = (value: unknown) => object(value) && calendarDate(value.date) && minute(value.end_arrival) &&
  Array.isArray(value.visits) && value.visits.every(visit => object(visit) && typeof visit.poi_id === 'string'
    && minute(visit.arrival) && span(visit.visit) && typeof visit.opening_status === 'string' && typeof visit.duration_basis === 'string') &&
  Array.isArray(value.legs) && value.legs.every(leg => object(leg) && typeof leg.origin === 'string' && typeof leg.destination === 'string'
    && minute(leg.depart) && minute(leg.arrive) && leg.depart <= leg.arrive && typeof leg.basis === 'string') &&
  Array.isArray(value.breaks) && value.breaks.every(span) && Array.isArray(value.waiting) && value.waiting.every(span)

export function isPlan(value: unknown, trip: string): value is Plan {
  return object(value) && value.trip_id === trip && uuid(value.proposal_id) && digest(value.input_sha256)
    && typeof value.outcome === 'string' && Array.isArray(value.schedules) && value.schedules.every(schedule)
    && object(value.destination) && typeof value.destination.name === 'string' && typeof value.destination.timezone === 'string'
    && Array.isArray(value.selected) && value.selected.every(named) && checks(value.checks)
    && textList(value.warnings) && textList(value.assumptions) && textList(value.mandatory_poi_ids)
    && Array.isArray(value.omitted) && value.omitted.every(issue => object(issue) && typeof issue.code === 'string')
}

export function verifyProposal(value: Proposal, trip: string, proposalId?: string): Proposal {
  if (!object(value) || !isPlan(value.proposal, trip) || (proposalId && value.proposal.proposal_id !== proposalId)
    || typeof value.approvable !== 'boolean' || typeof value.acknowledgment_required !== 'boolean'
    || !timestamp(value.created_at) || !(value.expires_at === null || timestamp(value.expires_at))) throw new ApiError('invalid-response')
  return value
}
export function verifyVersion<T extends VersionSummary>(version: T, trip: string, versionId?: string): T {
  if (!object(version) || version.trip_id !== trip || !uuid(version.id) || (versionId && version.id !== versionId)
    || !['draft', 'active', 'superseded'].includes(version.status) || typeof version.is_current !== 'boolean'
    || (version.is_current && version.status !== 'active')) throw new ApiError('invalid-response')
  return version
}
export function verifySaved(value: SavedVersion, trip: string, id?: string) {
  verifyVersion(value, trip, id)
  if (!Array.isArray(value.items) || (value.plan_snapshot && !isPlan(value.plan_snapshot.proposal, trip)))
    throw new ApiError('invalid-response')
  return value
}
export function clock(minuteOfDay: number) {
  return String(Math.floor(minuteOfDay / 60)).padStart(2, '0') + ':' + String(minuteOfDay % 60).padStart(2, '0')
}
