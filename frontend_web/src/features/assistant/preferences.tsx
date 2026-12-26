
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router'
import { describeError, isConflict, isUncertainWrite } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { Dialog } from '../../components/dialog'
import { catalogKeys, interests, rankingFilter } from '../catalog/model'
import type { Interest, Schema } from '../catalog/model'
import { useTripWork } from '../planning/session'
import type { PreferenceAttempt } from '../planning/session'
import { savePreferencePatch } from '../preferences/api'
import { tripPath } from '../trips/data'

const levels: Record<Schema['InterestChoice']['level'], string> = {
  dislike: 'Lower priority', like: 'More priority', strong_like: 'High priority', clear: 'Clear explicit preference',
}

export function PreferenceEvidence({ evidence, trip, allowActions }: {
  evidence: Schema['PreferenceResult']; trip: Trip; allowActions: boolean
}) {
  const p = evidence.status === 'review_required' ? evidence.proposal : undefined
  return <section className="evidence-section">
    <h3>Preference changes</h3>
    <p>{evidence.scope === 'global' ? 'Global preferences' : evidence.scope === 'trip' ? 'This trip’s preferences' : 'For this request only'}</p>
    {!!evidence.interpreted.length && <ul className="evidence-list">{evidence.interpreted.map(row => <li key={row.interest}>
      <strong>{interests[row.interest]}</strong><span>{levels[row.level]}</span>
    </li>)}</ul>}
    {evidence.status === 'temporary' && <p>These preferences apply to the request.</p>}
    {evidence.status === 'unchanged' && <p>Your stored preferences already match.</p>}
    {evidence.status === 'trip_not_draft' && <p>Only draft trips allow trip preference changes.</p>}
    {p && <PreferenceReview proposal={p} trip={trip} allowActions={allowActions} />}
  </section>
}

function PreferenceReview({ proposal, trip, allowActions }: { proposal: Schema['PreferenceProposal']; trip: Trip; allowActions: boolean }) {
  const [open, setOpen] = useState(false)
  const { account, epoch } = useAccount()
  const session = useSession()
  const cache = useQueryClient()
  const { work, update, lockAccount } = useTripWork(trip.id)
  const tripScope = proposal.scope === 'trip' ? trip.id : undefined
  const key = JSON.stringify([proposal.scope, proposal.revision, proposal.patch])
  const state = work.preferences?.[key]
  const value = (input: number | undefined) => input === undefined ? 'Unspecified' : input + '/5'
  const entries = [...new Set([...Object.keys(proposal.patch.interests ?? {}), ...proposal.patch.unset_interests ?? []])] as Interest[]
  const editor = tripScope ? tripPath(trip.id) + '/preferences' : '/account/preferences'
  async function confirm() {
    if (!open || state || !allowActions || (tripScope && trip.status !== 'draft')) return
    const unlock = lockAccount('preference:' + (tripScope ?? 'global'))
    if (!unlock) return
    setOpen(false)
    const store = (next: PreferenceAttempt) =>
      update(previous => ({ ...previous, preferences: { ...previous.preferences, [key]: next } }))
    store({ status: 'pending' })
    const queryKey = catalogKeys(account.id, epoch).preferences(tripScope)
    try {
      const saved = await session.owned((token, signal) => savePreferencePatch(
        tripScope, token, signal, proposal.revision, proposal.patch,
      ), undefined, 'write')
      await cache.cancelQueries({ queryKey, exact: true })
      cache.setQueryData(queryKey, saved)
      void cache.invalidateQueries(rankingFilter(account.id, epoch, tripScope))
      store({ status: 'saved' })
    } catch (error) {
      store({ status: 'failed', error })
      void cache.invalidateQueries({ queryKey, exact: true })
      if (isUncertainWrite(error)) void cache.invalidateQueries(rankingFilter(account.id, epoch, tripScope))
    } finally { unlock() }
  }

  return <>
    <table className="compare-table"><thead><tr><th scope="col">Interest</th><th scope="col">Stored</th><th scope="col">Proposed</th></tr></thead>
      <tbody>{entries.map(interest => <tr key={interest}><th scope="row">{interests[interest]}</th>
        <td>{value(proposal.before[interest])}</td><td>{value(proposal.after[interest])}</td></tr>)}</tbody></table>
    <details className="reason"><summary>Reviewed revision</summary><p><bdi>{proposal.revision}</bdi></p></details>
    {state?.status === 'saved' && <Notice kind="success">Preferences saved.</Notice>}
    {state?.status === 'pending' && <p role="status"><Busy>Saving preferences</Busy></p>}
    {state?.status === 'failed' && <Notice>
      {isConflict(state.error) || isUncertainWrite(state.error)
        ? 'The write could not be confirmed against this revision. Check the saved preferences and ask for a fresh proposal.'
        : describeError(state.error)}{' '}<Link to={editor}>Review saved preferences</Link>
    </Notice>}
    {!state && allowActions && entries.length > 0 && (!tripScope || trip.status === 'draft') &&
      <Button tone="secondary" onClick={() => setOpen(true)}>Review preference changes</Button>}
    <Dialog title="Save these preference changes?" closeLabel="Close preference review" open={open} onClose={() => setOpen(false)}>
      <p>{proposal.scope === 'global' ? 'These changes apply across your trips unless overridden.' : 'These changes apply to this draft trip.'}</p>
      <div className="feature-actions"><Button tone="secondary" onClick={() => setOpen(false)}>Keep reviewing</Button>
        <Button onClick={() => void confirm()}>Confirm preference changes</Button></div>
    </Dialog>
  </>
}
