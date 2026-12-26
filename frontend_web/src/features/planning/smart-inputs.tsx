import { useState } from 'react'
import type { Trip } from '../../api/contracts'
import { Busy, Button, Field, Notice } from '../../components/controls'
import type { Schema } from '../catalog/model'
import { DiscoveryRefresh, useDiscovery } from '../catalog/discovery'
import { useDraftLayout } from '../drafts/layout'
import { maxTripDays, PlanningDates, tripDayCount } from '../trips/planning-dates'
import { calendarDays } from './inputs'
import type { PlanningRequest } from './contracts'

export function SmartInputs({ trip, pending, blocked, previous, generate, edit }: {
  trip: Trip; pending: boolean; blocked: boolean; previous?: Schema['ProposalResponse']
  generate: (body: PlanningRequest) => void; edit: () => void
}) {
  const draft = useDraftLayout(trip.id)
  const discovery = useDiscovery(trip.id)
  const [error, setError] = useState('')
  const count = tripDayCount(trip)
  if (!count) return <PlanningDates trip={trip} />
  if (count > maxTripDays) return <Notice kind="info">Smart AI Planning supports trips of up to {maxTripDays} days. This trip is {count} days.</Notice>
  if (!trip.destination) return <Notice kind="info">Smart AI Planning requires a saved destination.</Notice>
  if (!trip.destination.timezone) return <Notice kind="info">Daily scheduling requires a verified destination timezone.</Notice>
  const destination = trip.destination
  const saved = draft.data?.items.filter(row => !!row.catalog_id) ?? []
  const usable = saved.map(row => row.catalog_id!)
  const missing = (draft.data?.items.length ?? 0) - usable.length
  return <form className="surface feature-panel stack" onChange={edit} onSubmit={event => {
    event.preventDefault()
    if (pending || blocked || draft.isPending) return
    const form = new FormData(event.currentTarget)
    const start = String(form.get('start') ?? '')
    const end = String(form.get('end') ?? '')
    if (!start || !end || start >= end) {
      setError('Daily activities must end after they start.')
      return
    }
    const mandatory = new Set(usable.filter(id => form.has('keep:' + id)))
    const excluded = []
    for (const place of previous?.proposal.selected ?? []) {
      const action = form.get('stop:' + place.poi_id)
      if (action === 'require') mandatory.add(place.poi_id)
      if (action === 'exclude') { mandatory.delete(place.poi_id); excluded.push(place.poi_id) }
    }
    if (mandatory.size > 60) {
      setError('This draft has more than 60 required attractions. Remove some selections or generate without retaining them.')
      return
    }
    const days = calendarDays(trip.start_date!, count, trip).map(date => ({ date, start, end, max_visits: 6, breaks: [] }))
    const pace = form.get('pace')
    const transport = form.get('transport')
    if (pace !== 'relaxed' && pace !== 'moderate' && pace !== 'intensive') return
    if (transport !== 'walking' && transport !== 'car') return
    setError('')
    generate({
      geonameid: destination.geonameid, days, pace, transport, mode: 'new_proposal',
      radius_km: 15, candidate_limit: Math.min(60, Math.max(36, mandatory.size, count * 6)),
      mandatory_poi_ids: [...mandatory], excluded_poi_ids: excluded, excluded_categories: [],
      visit_durations: {}, opening_policy: 'allow_unknown',
    })
  }}>
    <h2>Generate your itinerary</h2>
    <p>Plan all {count} {count === 1 ? 'day' : 'days'}. Review the schedule and estimates before approval.</p>
    <DiscoveryRefresh discovery={discovery} />
    <details className="reason"><summary>Daily hours, pace and transport</summary>
      <div className="form-columns">
        <Field label="Daily start" id="smart-start"><input name="start" id="smart-start" className="input" type="time" defaultValue="09:00" required /></Field>
        <Field label="Daily end" id="smart-end"><input name="end" id="smart-end" className="input" type="time" defaultValue="17:00" required /></Field>
        <Field label="Pace" id="smart-pace"><select name="pace" id="smart-pace" className="input" defaultValue="moderate">
          <option value="relaxed">Relaxed</option><option value="moderate">Moderate</option><option value="intensive">Intensive</option>
        </select></Field>
        <Field label="Transport" id="smart-transport"><select name="transport" id="smart-transport" className="input" defaultValue="walking">
          <option value="walking">Walking</option><option value="car">Car</option>
        </select></Field>
      </div>
    </details>
    {draft.isError && <Notice>Saved draft selections could not be checked.{' '}
      <Button tone="secondary" onClick={() => void draft.refetch()}>Reload saved draft</Button></Notice>}
    {!!saved.length && <fieldset className="stack saved-stops">
      <legend>Your saved selections</legend>
      <p className="subtle">These come from Manual planning. The planner may use them as suggestions; tick a place only if it must appear in the itinerary.</p>
      <ul className="evidence-list">{saved.map(row => <li key={row.id}>
        <label><input type="checkbox" name={'keep:' + row.catalog_id} /> Must visit: <bdi>{row.poi_name ?? 'Saved attraction'}</bdi></label>
      </li>)}</ul>
    </fieldset>}
    {missing > 0 && <p>{missing} saved {missing === 1 ? 'attraction lacks' : 'attractions lack'} a verified catalog reference for automatic planning.</p>}
    {previous && previous.proposal.selected.length > 0 && <details className="reason">
      <summary>Adjust attractions in this proposal</summary>
      <div className="form-columns">{previous.proposal.selected.map(place =>
        <Field key={place.poi_id} label={place.name} id={'smart-stop-' + place.poi_id}>
          <select name={'stop:' + place.poi_id} id={'smart-stop-' + place.poi_id} className="input" defaultValue="recommend">
            <option value="recommend">Let the planner choose</option>
            <option value="require">Must visit</option>
            <option value="exclude">Leave out</option>
          </select>
        </Field>
      )}</div>
    </details>}
    {error && <Notice>{error}</Notice>}
    <div><Button type="submit" disabled={pending || blocked || draft.isPending || draft.isError}>
      {pending ? <Busy>Generating itinerary</Busy> : previous ? 'Generate revised proposal' : 'Generate itinerary'}
    </Button></div>
  </form>
}
