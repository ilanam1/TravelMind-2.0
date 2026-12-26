
import { Link } from 'react-router'
import { Busy, Button, Notice } from '../../components/controls'
import { localDate } from '../catalog/model'
import type { Schema } from '../catalog/model'
import { ApprovalReview } from '../planning/approval'
import { words } from '../planning/contracts'
import { PlanReview } from '../planning/timeline'
import { useSavedVersion } from '../planning/versions-data'
import { tripPath } from '../trips/data'

const timing = (visit: Schema['VisitTiming'] | null) => visit
  ? localDate(visit.date) + ', ' + visit.start.slice(0, 5) + '–' + visit.end.slice(0, 5) + ' · Stop ' + visit.order
  : '—'

// Plain-language labels for the planner's failure states (Stage 6.24): the card never shows an internal code as a sentence.
const outcomes: Record<string, string> = {
  no_active_itinerary: 'There is no saved itinerary to change', unsupported_snapshot: 'This itinerary cannot be changed here',
  clarification_required: 'More information is needed', invalid_change: 'The change could not be prepared',
  infeasible_constraints: 'The change does not fit the trip constraints', stale_itinerary: 'The itinerary changed meanwhile',
  planning_unavailable: 'Planning is temporarily unavailable', unsupported_change: 'This kind of change is not supported',
}
const causes: Record<string, string> = {
  mandatory_poi: 'The visit is mandatory, so it was not removed or replaced', request_downgraded: 'A smaller change than requested was not prepared',
  ambiguous_poi: 'Several places match', poi_not_found: 'The place was not found', name_replacement: 'A specific replacement place is needed',
  conflicting_changes: 'The requested changes conflict', day_or_time_needed: 'A day or a time is needed',
  conflicting_day_selectors: 'The requested days conflict', day_unavailable: 'That day is not available', not_shorter: 'The day would not be shorter',
  not_longer: 'The day would not be longer', unchanged: 'Nothing would change', candidate_capacity: 'There is no room for this change',
  planning_busy: 'Planning is busy, try again shortly', destination_changed: 'The trip destination changed',
}
export const replanLabel = (status: string, reason?: unknown) =>
  [outcomes[status] ?? words(status), typeof reason === 'string' ? causes[reason] ?? words(reason) : null].filter(Boolean).join(' · ')

export function ReplanEvidence({ evidence, trip, allowActions }: { evidence: Schema['ReplanResult']; trip: string; allowActions: boolean }) {
  return <section className="evidence-section">
    <h3>Itinerary changes</h3>
    {evidence.status === 'preview_ready' && evidence.preview
      ? <ReplanReview preview={evidence.preview} trip={trip} allowActions={allowActions} />
      : <><p>{replanLabel(evidence.status, evidence.reason)}</p>
        {Array.isArray(evidence.choices) && evidence.choices.length > 0 && <ul className="evidence-list">
          {evidence.choices.filter(choice => typeof choice?.name === 'string').map((choice, index) => <li key={index}><bdi>{choice.name}</bdi></li>)}</ul>}
      </>}
  </section>
}

function ReplanReview({ preview, trip, allowActions }: { preview: Schema['ReplanPreview']; trip: string; allowActions: boolean }) {
  const baseline = useSavedVersion(trip, preview.baseline.version_id)
  const same = baseline.data?.plan_snapshot?.proposal.input_sha256 === preview.baseline.input_sha256
    && baseline.data.version_number === preview.baseline.version_number
  const names = new Map((baseline.data?.items ?? []).map(item => [item.poi_id, item.poi.name]))
  const operations = preview.change.operation === 'group' ? preview.change.changes : [preview.change]
  for (const operation of operations) {
    if (operation.operation === 'add_poi' || operation.operation === 'remove_poi') {
      names.set(operation.poi.canonical_poi_id, operation.poi.name)
    } else if (operation.operation === 'replace_poi') {
      names.set(operation.removed.canonical_poi_id, operation.removed.name)
      names.set(operation.added.canonical_poi_id, operation.added.name)
    }
  }
  const rows = [
    ...preview.diff.added.map(row => ({ ...row, action: 'Added' })),
    ...preview.diff.removed.map(row => ({ ...row, action: 'Removed' })),
    ...preview.diff.retained.filter(row => row.before?.date !== row.after?.date || row.before?.order !== row.after?.order
      || row.before?.start !== row.after?.start || row.before?.end !== row.after?.end || row.before?.arrival !== row.after?.arrival)
      .map(row => ({ ...row, action: 'Changed' })),
  ]
  const approval = preview.approval
  const mode = preview.revised_request?.transport
  const versionLink = tripPath(trip) + '/itinerary/' + preview.baseline.version_id
  return <>
    <p>Baseline <Link to={versionLink}>version {preview.baseline.version_number}</Link> · {words(preview.change.operation)}</p>
    {baseline.isFetching && <p role="status"><Busy>Checking the saved baseline</Busy></p>}
    {baseline.isError && <Notice>Baseline could not be verified.{' '}
      <Button tone="secondary" onClick={() => void baseline.refetch()}>Retry baseline read</Button></Notice>}
    {baseline.isSuccess && (!same || !baseline.data.is_current) && <Notice kind="info">
      This baseline is no longer current or cannot be matched. Request a fresh preview before approving.
    </Notice>}
    <p>{preview.diff.mandatory_preserved ? 'Required visits preserved.' : 'The required-visit preservation check did not pass.'}</p>
    {!!preview.diff.days.length && <table className="compare-table">
      <thead><tr><th scope="col">Day</th><th scope="col">Prior window</th><th scope="col">Revised window</th></tr></thead>
      <tbody>{preview.diff.days.map(day => <tr key={day.date}><th scope="row">{localDate(day.date)}</th>
        <td>{day.before.window_start.slice(0, 5)}–{day.before.window_end.slice(0, 5)}</td>
        <td>{day.after.window_start.slice(0, 5)}–{day.after.window_end.slice(0, 5)}</td></tr>)}</tbody>
    </table>}
    {!rows.length && <p>The preview reports no added, removed or rescheduled visits.</p>}
    {rows.length > 0 && <table className="compare-table">
      <thead><tr><th scope="col">Visit change</th><th scope="col">Before</th><th scope="col">After</th></tr></thead>
      <tbody>{rows.map(row => <tr key={row.action + ':' + row.canonical_poi_id}><th scope="row">
        {row.action}{names.has(row.canonical_poi_id) && <> · <bdi>{names.get(row.canonical_poi_id)}</bdi></>}
      </th><td>{timing(row.before)}</td><td>{timing(row.after)}</td></tr>)}</tbody>
    </table>}
    {!!preview.diff.other_changed_dates.length && <p>Other changed days {preview.diff.other_changed_dates.join(', ')}.</p>}
    {preview.validation.some(row => row.status === 'violated') &&
      <p role="alert">This change has a constraint that could not be met, so it cannot be approved as it is.</p>}
    <PlanReview plan={preview.candidate} transport={mode === 'walking' || mode === 'car' ? mode : undefined} />
    {approval && allowActions
      ? <ApprovalReview trip={trip} review={{ plan: preview.candidate, expires: approval.expires_at,
        reviewDigest: approval.review_sha256, acknowledgment: approval.acknowledgment_required,
        eligible: same && !!baseline.data?.is_current && !baseline.isFetching && !baseline.isError
          && preview.diff.mandatory_preserved && preview.validation.every(row => row.status !== 'violated') }} />
      : <p>This preview has no available approval action.</p>}
  </>
}
