
import { Link } from 'react-router'
import { useState } from 'react'
import { ApiError, describeError, isUncertainWrite, request } from '../../api/client'
import { useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { useTripDestination } from '../catalog/context'
import { DestinationPicker } from '../catalog/destination'
import { tripPath } from '../trips/data'
import { useWorkspaceTrip } from '../trips/workspace'
import { ApprovalReview } from './approval'
import { planningDeadline, proposalPath, verifyProposal } from './contracts'
import type { PlanningRequest } from './contracts'
import { Inputs } from './inputs'
import { SmartInputs } from './smart-inputs'
import { useTripWork } from './session'
import { PlanReview } from './timeline'
import { useVersions } from './versions-data'

export function Component() {
  return <Planner />
}

export function SmartPlanner() {
  return <Planner smart />
}

function Planner({ smart = false }: { smart?: boolean }) {
  const trip = useWorkspaceTrip()
  const destination = useTripDestination(trip)
  const session = useSession()
  const { work, update, lock } = useTripWork(trip.id)
  const versions = useVersions(trip.id)
  const listedCurrent = versions.data?.pages.flat().find(version => version.is_current)
  const latestReceipt = Object.values(work.approvals ?? {}).findLast(attempt => attempt.status === 'saved' && attempt.version?.is_current)?.version
  const current = latestReceipt && versions.isStale && (!listedCurrent || latestReceipt.version_number > listedCurrent.version_number)
    ? latestReceipt : listedCurrent
  const base = tripPath(trip.id)
  const result = work.proposal
  const [edited, setEdited] = useState(false)
  const attempt = result && work.approvals?.[result.proposal.proposal_id]
  const approvalUnconfirmed = attempt?.status === 'uncertain' || attempt?.status === 'pending'
  const readyDestination = destination?.latitude != null && destination.longitude != null && !!destination.timezone

  async function generate(body: PlanningRequest) {
    if (approvalUnconfirmed) return
    const unlock = lock('planning')
    if (!unlock) return
    update(previous => ({ ...previous, planning: true, planningError: undefined }))
    try {
      const response = await session.owned((token, signal) => request('/trips/{trip_id}/planning/proposals', 'POST', {
        token, signal, body, timeoutMs: planningDeadline + 20_000,
      }, { tripId: trip.id }), undefined, 'write')
      const proposal = verifyProposal(response, trip.id)
      if (proposal.proposal.destination.geonameid !== body.geonameid) throw new ApiError('invalid-response')
      update(previous => ({ ...previous, proposal }))
      setEdited(false)
    } catch (error) {
      update(previous => ({ ...previous, planningError: error }))
    } finally {
      update(previous => ({ ...previous, planning: false }))
      unlock()
    }
  }

  async function refresh() {
    if (!result || attempt || work.planning) return
    const unlock = lock('planning')
    if (!unlock) return
    const id = result.proposal.proposal_id
    update(previous => ({ ...previous, planning: true, planningError: undefined }))
    try {
      const next = await session.owned((token, signal) => request(proposalPath, 'GET', {
        token, signal,
      }, { tripId: trip.id, proposalId: id }))
      const proposal = verifyProposal(next, trip.id, id)
      update(previous => ({ ...previous, proposal }))
    } catch (error) {
      update(previous => ({ ...previous, planningError: error,
        proposal: previous.proposal ? { ...previous.proposal, approvable: false } : undefined,
      }))
    } finally { update(previous => ({ ...previous, planning: false })); unlock() }
  }

  return <div className="feature-stack">
    <section className="feature-intro"><h2>{smart ? 'Smart AI Planning' : 'Itinerary planner'}</h2>
      <p>Generate a proposed daily schedule and review it before approving.</p>
      <Link to={base + '/itinerary'}>{current ? 'View current itinerary · Version ' + current.version_number : 'View saved itineraries'}</Link>
    </section>
    {smart ? <SmartInputs trip={trip} previous={result} pending={!!work.planning}
      blocked={approvalUnconfirmed || (trip.status !== 'draft' && trip.status !== 'planning')}
      generate={body => void generate(body)} edit={() => setEdited(true)} /> : <>
    <DestinationPicker key={trip.id} trip={trip} />
    {readyDestination && <Inputs key={trip.id + ':' + destination.geonameid} trip={trip} destination={destination}
      pending={!!work.planning} blocked={approvalUnconfirmed} onGenerate={body => void generate(body)} />}
    {destination && !readyDestination && <Notice kind="info">Choose a destination with coordinates and a local timezone.</Notice>}
    </>}
    {work.planning && <p role="status"><Busy>Preparing the itinerary. You can continue browsing.</Busy></p>}
    {work.planningError !== undefined && <Notice>{isUncertainWrite(work.planningError)
      ? 'The planner did not return a confirmed proposal. You can inspect saved itineraries or explicitly request a new proposal.'
      : describeError(work.planningError)}</Notice>}
    {result && <section className="surface feature-panel">
      <div className="feature-actions split"><h2>{attempt?.status === 'saved' ? 'Approved itinerary proposal' : 'Itinerary proposal'}</h2>
        {result.approvable && !attempt && <Button tone="secondary" disabled={work.planning} onClick={() => void refresh()}>Check proposal status</Button>}
      </div>
      <PlanReview key={result.proposal.proposal_id + ':timeline'} plan={result.proposal} />
      {smart && edited && <Notice kind="info">Generate a revised proposal to review your changes before approval.</Notice>}
      {versions.isError ? <Notice>Saved versions could not be checked.{' '}
        <Button tone="secondary" onClick={() => void versions.refetch()}>Check saved versions</Button></Notice>
        : versions.isSuccess ? <ApprovalReview key={result.proposal.proposal_id + ':approval'} trip={trip.id}
          review={{ plan: result.proposal, expires: result.expires_at, eligible: result.approvable && !work.planning && !edited,
            acknowledgment: result.acknowledgment_required }} />
          : <p role="status"><Busy>Checking saved versions before approval</Busy></p>}
    </section>}
  </div>
}
