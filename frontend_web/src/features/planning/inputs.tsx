
import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { describeError, request, retryRead } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, Notice } from '../../components/controls'
import { DateInput } from '../../components/date-input'
import { useCatalog } from '../catalog/context'
import { categories, localDate } from '../catalog/model'
import type { Category, DestinationCenter } from '../catalog/model'
import type { PlanningRequest } from './contracts'

type Choice = { name: string; id: string }
type Rule = { usage: 'required' | 'excluded'; minutes: string }
const minutes = (clock: string) => {
  const parts = /^(\d\d):(\d\d)$/.exec(clock)
  if (!parts || Number(parts[1]) > 23 || Number(parts[2]) > 59) return NaN
  return Number(parts[1]) * 60 + Number(parts[2])
}

export function calendarDays(first: string, count: number, trip: Pick<Trip, 'start_date' | 'end_date'>): string[] {
  if (!trip.start_date || !trip.end_date || first < trip.start_date || first > trip.end_date ||
    !/^\d{4}-\d{2}-\d{2}$/.test(first) || !Number.isInteger(count) || count < 1 || count > 14) return []
  const start = new Date(first + 'T00:00:00Z')
  if (!Number.isFinite(start.valueOf()) || start.toISOString().slice(0, 10) !== first) return []
  const days = Array.from({ length: count }, (_, index) => new Date(start.valueOf() + index * 86_400_000).toISOString().slice(0, 10))
  return days[days.length - 1]! <= trip.end_date ? days : []
}

export function buildPlan(data: FormData, dates: string[], geoId: string, rules: Record<string, Rule>): PlanningRequest {
  const value = (name: string) => String(data.get(name) ?? '')
  const number = (name: string, min: number, max: number, integer = true) => {
    const raw = value(name)
    const result = Number(raw)
    if (!raw || !Number.isFinite(result) || result < min || result > max || (integer && !Number.isInteger(result)))
      throw new Error('Check the planning limits and daily visit counts.')
    return result
  }
  if (!/^\d{1,12}$/.test(geoId) || dates.length === 0) throw new Error('Choose a verified destination and valid consecutive trip days.')
  const mode = value('mode')
  const pace = value('pace')
  const transport = value('transport')
  const opening = value('opening')
  if (mode !== 'new_proposal' && mode !== 'selected_visits') throw new Error('Choose a supported planning mode.')
  if (pace !== 'relaxed' && pace !== 'moderate' && pace !== 'intensive') throw new Error('Choose a supported pace.')
  if (transport !== 'walking' && transport !== 'car') throw new Error('Choose walking or car.')
  if (opening !== 'allow_unknown' && opening !== 'require_verified') throw new Error('Choose an opening information policy.')
  const days = dates.map(date => {
    const start = value('start-' + date)
    const end = value('end-' + date)
    if (!(minutes(start) < minutes(end))) throw new Error('Each day needs an end time after its start time.')
    const breaks = [1, 2].flatMap(index => {
      const from = value('break-start-' + index + '-' + date)
      const to = value('break-end-' + index + '-' + date)
      if (!from && !to) return []
      const interval = { start: minutes(from), end: minutes(to) }
      if (!(interval.start >= minutes(start) && interval.end <= minutes(end) && interval.start < interval.end))
        throw new Error('Each fixed break needs a start and end within the day window.')
      return [interval]
    })
    if ((breaks.length === 2 && breaks[0]!.end > breaks[1]!.start)
      || breaks.reduce((sum, entry) => sum + entry.end - entry.start, 0) >= minutes(end) - minutes(start))
      throw new Error('Enter breaks in order and leave time for visits.')
    return { date, start, end, breaks, max_visits: number('max-' + date, 1, 12) }
  })
  const radius = number('radius', Number.MIN_VALUE, 200, false)
  const limit = number('candidates', 1, 60)
  const mandatory = Object.keys(rules).filter(id => rules[id]?.usage === 'required')
  const excluded = Object.keys(rules).filter(id => rules[id]?.usage === 'excluded')
  if (mandatory.length > limit || excluded.length > 100 || (mode === 'selected_visits' && mandatory.length === 0))
    throw new Error('Check required stops and the candidate limit. Selected-visits mode needs a required stop.')
  const durations: Record<string, number> = {}
  for (const id of mandatory) {
    const raw = rules[id]?.minutes
    if (!raw) continue
    const duration = Number(raw)
    if (!Number.isInteger(duration) || duration < 1 || duration > 720) throw new Error('Enter visit durations from 1 to 720 minutes.')
    durations[id] = duration
  }
  const excludedCategories = data.getAll('excluded_category').filter(
    (entry): entry is Category => typeof entry === 'string' && Object.hasOwn(categories, entry),
  )
  return {
    geonameid: geoId, days, mode, pace, transport, radius_km: radius, candidate_limit: limit,
    mandatory_poi_ids: mandatory, excluded_poi_ids: excluded, excluded_categories: excludedCategories,
    visit_durations: durations, opening_policy: opening,
  }
}

function TimeField({ id, label, defaultValue, optional = false }: { id: string; label: string; defaultValue?: string; optional?: boolean }) {
  return <Field label={label} id={id}><input className="input" type="time" id={id} name={id}
    defaultValue={defaultValue} required={!optional} /></Field>
}

export function Inputs({ trip, destination, pending, blocked = false, onGenerate }: {
  trip: Trip; destination: DestinationCenter; pending: boolean; blocked?: boolean; onGenerate: (body: PlanningRequest) => void
}) {
  const [first, setFirst] = useState(trip.start_date ?? '')
  const [count, setCount] = useState('1')
  const [find, setFind] = useState(false)
  const [error, setError] = useState('')
  const [rules, setRules] = useState<Record<string, Rule>>({})
  const { account, epoch } = useAccount()
  const session = useSession()
  const { selections } = useCatalog()
  const dates = calendarDays(first, Number(count), trip)
  const lookup = useQuery({
    queryKey: ['private', account.id, epoch, 'planner-places', trip.id, destination.geonameid],
    enabled: find && destination.latitude !== null && destination.longitude !== null, retry: retryRead, staleTime: 60_000,
    queryFn: ({ signal }) => session.owned((token, active) => request('/pois/search', 'GET', {
      token, signal: active, query: new URLSearchParams({
        latitude: String(destination.latitude), longitude: String(destination.longitude), radius_km: '10', limit: '30',
      }),
    }), signal),
  })
  const sessionSelections: Choice[] = (selections[trip.id] ?? [])
    .filter(entry => entry.destinationId === destination.geonameid)
    .map(entry => ({ id: entry.catalogId, name: entry.name }))
  const choices = [...new Map([
    ...(lookup.data?.results.map(poi => ({ id: poi.poi_id, name: poi.name })) ?? []), ...sessionSelections,
  ].map(place => [place.id, place])).values()]
  if (!trip.start_date || !trip.end_date) return <Notice kind="info">Planning requires a trip with both start and end dates.</Notice>
  return <form className="surface feature-panel" onSubmit={event => {
    event.preventDefault()
    if (pending || blocked) return
    try {
      const body = buildPlan(new FormData(event.currentTarget), dates, destination.geonameid, rules)
      setError('')
      onGenerate(body)
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Check the planner inputs.') }
  }}>
    <h2>Plan your days</h2>
    <p>Dates and times here use the destination calendar. Choose up to 14 consecutive days within your trip.</p>
    <div className="feature-fields">
      <Field label="First planning day" id="first-day"><DateInput id="first-day"
        min={trip.start_date} max={trip.end_date} value={first} onChange={iso => setFirst(iso)} required /></Field>
      <Field label="Number of days" id="plan-count"><input className="input" type="number" id="plan-count"
        min="1" max="14" value={count} onChange={event => setCount(event.target.value)} required /></Field>
      <Field label="Pace" id="pace"><select className="input" id="pace" name="pace" defaultValue="moderate">
        <option value="relaxed">Relaxed</option><option value="moderate">Moderate</option><option value="intensive">Intensive</option>
      </select></Field>
      <Field label="Transport" id="transport"><select className="input" id="transport" name="transport" defaultValue="walking">
        <option value="walking">Walking</option><option value="car">Car</option>
      </select></Field>
    </div>
    {dates.length === 0 && <p role="status">Choose consecutive dates within the trip.</p>}
    {dates.map((date, index) => <fieldset className="planner-day" key={date}>
      <legend>Day {index + 1} · {localDate(date)}</legend>
      <div className="feature-fields">
        <TimeField label="Start time" id={'start-' + date} defaultValue="09:00" />
        <TimeField label="End time" id={'end-' + date} defaultValue="17:00" />
        <Field label="Maximum visits" id={'max-' + date}><input className="input" type="number" id={'max-' + date}
          name={'max-' + date} min="1" max="12" defaultValue="6" required /></Field>
      </div>
      <details className="reason"><summary>Fixed breaks</summary>
        {[1, 2].map(number => <div className="feature-fields" key={number}>
          <TimeField label={'Break ' + number + ' starts'} id={'break-start-' + number + '-' + date} optional />
          <TimeField label={'Break ' + number + ' ends'} id={'break-end-' + number + '-' + date} optional />
        </div>)}
      </details>
    </fieldset>)}
    <details className="reason"><summary>Attractions and advanced settings</summary>
      <div className="feature-fields">
        <Field label="Planning mode" id="mode"><select className="input" id="mode" name="mode" defaultValue="new_proposal">
          <option value="new_proposal">Discover eligible stops</option><option value="selected_visits">Only required stops</option>
        </select></Field>
        <Field label="Planning radius (km)" id="plan-radius"><input className="input" name="radius" id="plan-radius"
          type="number" min=".01" max="200" step=".01" defaultValue="10" required /></Field>
        <Field label="Candidate limit" id="plan-candidates"><input className="input" name="candidates" id="plan-candidates"
          type="number" min="1" max="60" defaultValue="36" required /></Field>
        <Field label="Opening information" id="opening"><select className="input" name="opening" id="opening" defaultValue="allow_unknown">
          <option value="allow_unknown">Allow unknown opening hours</option><option value="require_verified">Require verified opening hours</option>
        </select></Field>
      </div>
      <fieldset className="category-filter"><legend>Exclude categories</legend>
        <div className="category-options">{Object.entries(categories).map(([key, name]) => <label key={key}>
          <input type="checkbox" name="excluded_category" value={key} />{name}
        </label>)}</div>
      </fieldset>
      <p>Choose individually which attractions to require or exclude. Draft saves made in this session can be selected when their catalog identity is known. For older drafts, find the place again in the catalog.</p>
      <Button tone="secondary" disabled={lookup.isFetching} onClick={() => find ? void lookup.refetch() : setFind(true)}>
        {lookup.isFetching ? <Busy>Finding catalog places</Busy> : 'Find nearby catalog places'}
      </Button>
      {lookup.isError && <Notice>{describeError(lookup.error)}</Notice>}
      {lookup.isSuccess && choices.length === 0 && <p>No catalog places were found near this destination.</p>}
      <div className="planning-choices">{choices.map(choice => <div key={choice.id} className="feature-fields">
        <label className="interest-field"><span dir="auto">{choice.name}</span>
          <select className="input" aria-label={choice.name} value={rules[choice.id]?.usage ?? ''} onChange={event => {
            const usage = event.target.value
            setRules(previous => {
              const next = { ...previous }
              if (usage === 'required' || usage === 'excluded') next[choice.id] = { usage, minutes: previous[choice.id]?.minutes ?? '' }
              else delete next[choice.id]
              return next
            })
          }}><option value="">Optional</option><option value="required">Required</option><option value="excluded">Excluded</option></select>
        </label>
        {rules[choice.id]?.usage === 'required' && <label className="interest-field"><span>Duration in minutes (optional)</span>
          <input className="input" type="number" min="1" max="720" value={rules[choice.id]?.minutes ?? ''} onChange={event => {
            const raw = event.target.value
            setRules(previous => ({ ...previous, [choice.id]: { usage: 'required', minutes: raw } }))
          }} /></label>}
      </div>)}</div>
    </details>
    {error && <Notice>{error}</Notice>}
    <div className="feature-actions">
      <Button type="submit" disabled={pending || blocked || !dates.length}>{pending ? <Busy>Generating proposal</Busy> : 'Generate itinerary proposal'}</Button>
    </div>
  </form>
}
