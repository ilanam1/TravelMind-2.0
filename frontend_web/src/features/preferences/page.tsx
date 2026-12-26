
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { Landmark, Mountain, Moon, Palette, ShoppingBag, TreePine, Umbrella, Utensils } from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { Link, Navigate } from 'react-router'
import { describeError, isConflict, isUncertainWrite, requestResponse, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, LinkButton, Notice, PageHeading } from '../../components/controls'
import { catalogKeys, interests, rankingFilter } from '../catalog/model'
import { discoveryKeys } from '../catalog/discovery'
import type { Interest, Schema } from '../catalog/model'
import { useWorkspaceTrip } from '../trips/workspace'
import { tripPath } from '../trips/data'
import { preferenceRevision, savePreferencePatch } from './api'
import type { PreferenceRevision as Revision, PreferenceValues as Values } from './api'
import { useTripWork } from '../planning/session'

const keys = Object.keys(interests) as Interest[]
const interestIcons: Record<Interest, LucideIcon> = {
  nature: TreePine, beaches: Umbrella, history_culture: Landmark, museums_art: Palette,
  food: Utensils, nightlife: Moon, adventure: Mountain, shopping: ShoppingBag,
}

export function preferencePatch(saved: Values, draft: Values): Schema['PreferencePatch'] {
  const updated: Values = {}
  const removed: Interest[] = []
  for (const interest of keys) {
    if (draft[interest] === saved[interest]) continue
    if (draft[interest] === undefined) removed.push(interest)
    else updated[interest] = draft[interest]
  }
  return { interests: updated, unset_interests: removed }
}

function Preferences({ trip, readOnly = false, onboarding = false }: {
  trip?: string; readOnly?: boolean; onboarding?: boolean
}) {
  const session = useSession()
  const cache = useQueryClient()
  const { account, epoch } = useAccount()
  const queryKey = catalogKeys(account.id, epoch).preferences(trip)
  const query = useQuery({
    queryKey, staleTime: 30_000, retry: retryRead,
    queryFn: ({ signal }) => session.owned(async (token, active) => preferenceRevision(trip
      ? await requestResponse('/trips/{trip_id}/preferences', 'GET', { token, signal: active }, { tripId: trip })
      : await requestResponse('/preferences', 'GET', { token, signal: active })), signal),
  })
  const [edit, setEdit] = useState<{ base: Revision; values: Values }>()
  const [message, setMessage] = useState<'saved' | 'review'>()
  const locked = useRef(false)
  const { lockAccount } = useTripWork(trip ?? 'global')
  const release = useRef<(() => void) | undefined>(undefined)
  const write = useMutation({
    mutationFn: ({ base, values }: NonNullable<typeof edit>) => session.owned((token, signal) =>
      savePreferencePatch(trip, token, signal, base.etag, {
        ...preferencePatch(base.values, values), ...(onboarding ? { onboarding_complete: true } : {}),
      }), undefined, 'write'),
    onSuccess: async data => {
      await cache.cancelQueries({ queryKey, exact: true })
      cache.setQueryData(queryKey, data)
      setEdit(undefined)
      setMessage('saved')
      void cache.invalidateQueries(rankingFilter(account.id, epoch, trip))
      void cache.invalidateQueries({ queryKey: discoveryKeys(account.id, epoch, trip) })
    },
    onSettled: () => { locked.current = false; release.current?.(); release.current = undefined },
  })
  const conflict = write.isError && (isConflict(write.error) || isUncertainWrite(write.error))
  const base = edit?.base ?? query.data
  const values = edit?.values ?? query.data?.values
  const changed = !!base && !!values && keys.some(key => base.values[key] !== values[key])

  async function refreshForReview() {
    const latest = await query.refetch()
    if (latest.isError || !latest.data) return
    if (edit) {
      const changedFromOriginal = preferencePatch(edit.base.values, edit.values)
      const next = { ...latest.data.values, ...changedFromOriginal.interests }
      for (const interest of changedFromOriginal.unset_interests ?? []) delete next[interest]
      setEdit({ base: latest.data, values: next })
    }
    write.reset()
    setMessage('review')
  }

  function save(skip = false) {
    if (!base || !values || (!onboarding && !changed) || locked.current || readOnly || conflict) return
    release.current = lockAccount('preference:' + (trip ?? 'global'))
    if (!release.current) { setMessage('review'); return }
    locked.current = true
    setMessage(undefined)
    write.mutate({ base, values: skip ? base.values : values })
  }

  if (onboarding && trip && (readOnly || query.data?.onboardingComplete)) return <Navigate to={tripPath(trip)} replace />

  return <section className={'surface feature-panel' + (onboarding ? ' onboarding-panel' : '')}>
    {onboarding && <p className="overline">Step 2 of 2 · Optional</p>}
    <h2>{onboarding ? 'What interests you on this trip?' : trip ? 'Trip interests' : 'Saved interests'}</h2>
    <p>{onboarding ? 'This step is optional. Set the interests you want to prioritize for this trip.'
      : trip ? 'A trip interest overrides the global value for that interest. Leave it unspecified to use your global preference.'
      : 'Global interests apply across trips unless a trip overrides them. An unspecified interest may use learned evidence when available.'}</p>
    <p className="subtle">0 is an explicit zero weight. Choose 1–5 to give an interest increasing priority. These weights guide ranking.</p>
    {readOnly && <Notice kind="info">Trip preferences are read-only after the trip leaves draft status.</Notice>}
    {query.isPending && <p role="status"><Busy>Loading preferences</Busy></p>}
    {query.isError && <Notice>{describeError(query.error)} <Button tone="secondary" onClick={() => void query.refetch()}>Retry read</Button></Notice>}
    {base && values && <form onSubmit={event => {
      event.preventDefault()
      save()
    }}>
      <fieldset className="interest-grid" disabled={readOnly || write.isPending || conflict}>
        <legend className="sr-only">Interest weights</legend>
        {keys.map(key => { const Icon = interestIcons[key]; return <label className="interest-field" data-set={values[key] !== undefined} key={key}>
          <span className="interest-icon"><Icon size={22} aria-hidden /></span><span className="interest-name">{interests[key]}</span>
          <select className="input" aria-label={interests[key]} value={values[key] ?? ''} onChange={event => {
            const raw = event.target.value
            const next = { ...values }
            if (raw === '') delete next[key]
            else next[key] = Number(raw)
            setEdit({ base, values: next })
            setMessage(undefined)
            write.reset()
          }}>
            <option value="">Unspecified</option>
            {[0, 1, 2, 3, 4, 5].map(weight => <option key={weight} value={weight}>{weight}{weight === 0 ? ' · Zero weight' : weight === 5 ? ' · Highest priority' : ''}</option>)}
          </select>
        </label> })}
      </fieldset>
      <div className="feature-actions">
        <Button type="submit" disabled={(!onboarding && !changed) || readOnly || write.isPending || conflict}>
          {write.isPending ? <Busy>Saving preferences</Busy> : onboarding ? 'Continue' : 'Save preferences'}
        </Button>
        {onboarding ? <Button tone="secondary" disabled={write.isPending || conflict} onClick={() => save(true)}>Skip</Button>
          : <Button tone="secondary" disabled={!edit || write.isPending || conflict} onClick={() => {
          setEdit(undefined); setMessage(undefined); write.reset()
        }}>Cancel changes</Button>}
        {changed && <span role="status">Unsaved changes</span>}
      </div>
    </form>}
    {trip && !onboarding && <p className="subtle">Attraction ratings you give while planning improve suggestions over time.{' '}
      <Link to={tripPath(trip) + '/memory'}>Review or reset saved ratings</Link></p>}
    {message === 'saved' && <Notice kind="success">Preferences saved.</Notice>}
    {message === 'review' && <Notice kind="info">Latest values loaded. Review your remaining changes before saving.</Notice>}
    {write.isError && <Notice>{conflict ? <>
      {isConflict(write.error) ? 'Saved preferences changed before your update.' : 'The save could not be confirmed.'}{' '}
      <Button tone="secondary" disabled={query.isFetching} onClick={() => void refreshForReview()}>Load latest and review</Button>
    </> : describeError(write.error)}</Notice>}
  </section>
}

export function GlobalPreferences() {
  return <div className="narrow-page"><PageHeading title="Global preferences" />
    <Preferences /><div className="feature-actions"><LinkButton to="/account" tone="quiet">Back to account</LinkButton></div>
  </div>
}

export function TripPreferences() {
  const trip = useWorkspaceTrip()
  return <Preferences key={trip.id} trip={trip.id} readOnly={trip.status !== 'draft'} />
}

export function TripOnboarding() {
  const trip = useWorkspaceTrip()
  if (!trip.destination) return <Navigate to={tripPath(trip.id)} replace />
  return <Preferences key={trip.id} trip={trip.id} readOnly={trip.status !== 'draft'} onboarding />
}
