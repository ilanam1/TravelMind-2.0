
import { useEffect, useState } from 'react'
import { Link } from 'react-router'
import { ApiError, describeError, isUncertainWrite, request } from '../../api/client'
import { useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { Dialog } from '../../components/dialog'
import { tripPath } from '../trips/data'
import { approvalPath, approvableOutcome, digest, planningDeadline, timestamp, verifySaved } from './contracts'
import type { Plan } from './contracts'
import type { ApprovalAttempt } from './session'
import { useTripWork } from './session'
import { useAfterApproval } from './versions-data'

type Review = {
  plan: Plan; expires: string | null; acknowledgment: boolean
  eligible: boolean; reviewDigest?: string
}

function failure(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 404) return 'This proposal expired or is unavailable. Review the saved itinerary and request a fresh proposal.'
    if (error.code === 'planning_acknowledgment_required') return 'The server requires acknowledgment. Request and review a fresh proposal.'
    if (error.code === 'planning_review_mismatch') return 'The review no longer matches the proposal. Request a fresh preview.'
    if (error.status === 409) return 'The proposal, baseline, or saved trip changed. Review the current itinerary and request a fresh proposal.'
  }
  return describeError(error)
}

export function ApprovalReview({ trip, review }: { trip: string; review: Review }) {
  const id = review.plan.proposal_id
  const session = useSession()
  const { work, update, lock } = useTripWork(trip)
  const afterApproval = useAfterApproval(trip)
  const attempt = work.approvals?.[id]
  const otherUnconfirmed = Object.entries(work.approvals ?? {}).some(([key, value]) => key !== id
    && (value.status === 'pending' || value.status === 'uncertain'))
  const [open, setOpen] = useState(false)
  const [acknowledged, setAcknowledged] = useState(false)
  const expiresAt = timestamp(review.expires) ? Date.parse(review.expires) : 0
  const [expired, setExpired] = useState(() => expiresAt <= Date.now())
  useEffect(() => {
    const delay = expiresAt - Date.now()
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, delay))
    const refresh = window.setTimeout(() => setExpired(expiresAt <= Date.now()), 0)
    return () => { window.clearTimeout(timer); window.clearTimeout(refresh) }
  }, [expiresAt])

  function store(next: ApprovalAttempt) {
    update(previous => ({ ...previous, approvals: { ...previous.approvals, [id]: next } }))
  }
  async function submit(retry?: ApprovalAttempt) {
    if (!retry && (!open || attempt || otherUnconfirmed || expiresAt <= Date.now() || !review.eligible
      || (review.acknowledgment && !acknowledged))) return
    const unlock = lock('approval-write')
    if (!unlock) return
    const body = retry?.body ?? Object.freeze({
      input_sha256: review.plan.input_sha256,
      idempotency_key: crypto.randomUUID(),
      acknowledge_assumptions: acknowledged,
      ...(review.reviewDigest ? { review_sha256: review.reviewDigest } : {}),
    })
    setOpen(false)
    store({ body, status: 'pending' })
    try {
      const receipt = await session.owned((token, signal) => request(approvalPath, 'POST', {
        token, signal, body, timeoutMs: planningDeadline,
      }, { tripId: trip, proposalId: id }), undefined, 'write')
      const version = verifySaved(receipt.version, trip)
      if (version.status === 'draft' || version.plan_snapshot?.proposal.proposal_id !== id
        || version.plan_snapshot.proposal.input_sha256 !== body.input_sha256 || typeof receipt.replayed !== 'boolean')
        throw new ApiError('invalid-response')
      store({ body, status: 'saved', version, replayed: receipt.replayed })
      void afterApproval(version)
    } catch (error) {
      const uncertain = isUncertainWrite(error) || (error instanceof ApiError && error.code === 'auth_retry_required')
      store({ body, status: uncertain ? 'uncertain' : 'failed', error })
    } finally { unlock() }
  }

  const eligible = review.eligible && !expired && !otherUnconfirmed && digest(review.plan.input_sha256)
    && approvableOutcome(review.plan.outcome) && review.plan.schedules.length > 0
    && review.plan.checks.every(check => check.status !== 'violated')
  if (attempt?.status === 'saved' && attempt.version) return <Notice kind="success">
    Version {attempt.version.version_number} saved. {attempt.replayed && 'The original approval was confirmed.'}{' '}
    <Link to={tripPath(trip) + '/itinerary/' + attempt.version.id}>View saved itinerary</Link>
  </Notice>

  return <div className="review-actions">
    {review.expires && timestamp(review.expires) && <p>Review expires {new Intl.DateTimeFormat('en', {
      dateStyle: 'medium', timeStyle: 'short',
    }).format(new Date(review.expires))} (your local time).</p>}
    {attempt?.status === 'pending' && <p role="status"><Busy>Confirming and saving itinerary</Busy></p>}
    {attempt?.status === 'uncertain' && <Notice>
      Approval could not be confirmed. Check saved versions, or explicitly retry this exact approval.
      <div className="feature-actions"><Link to={tripPath(trip) + '/itinerary'}>Check saved versions</Link>
        <Button tone="secondary" onClick={() => void submit(attempt)}>Retry same approval</Button></div>
    </Notice>}
    {attempt?.status === 'failed' && <Notice>{failure(attempt.error)}</Notice>}
    {!attempt && (eligible ? <Button onClick={() => { setAcknowledged(false); setOpen(true) }}>Review approval</Button>
      : <p>{otherUnconfirmed ? 'Review the earlier approval and saved versions before approving another proposal.'
        : expired && review.expires ? 'This proposal has expired.' : 'This proposal is unavailable for approval.'}</p>)}
    <Dialog title="Approve this itinerary?" closeLabel="Close approval review" open={open} onClose={() => setOpen(false)}>
      <p>Approval saves a new version for this trip and makes it current.</p>
      {review.acknowledgment && <label className="approval-checkbox"><input type="checkbox" checked={acknowledged}
        onChange={event => setAcknowledged(event.target.checked)} />
        I accept the estimates and assumptions shown in this review.</label>}
      <div className="feature-actions"><Button tone="secondary" onClick={() => setOpen(false)}>Keep reviewing</Button>
        <Button disabled={!eligible || (review.acknowledgment && !acknowledged)}
          onClick={() => void submit()}>Approve and save</Button></div>
    </Dialog>
  </div>
}
