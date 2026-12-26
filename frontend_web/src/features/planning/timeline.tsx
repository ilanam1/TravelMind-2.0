
import { useState } from 'react'
import { Clock3, Footprints, MapPin } from 'lucide-react'
import { Button } from '../../components/controls'
import { AttractionDetails } from '../catalog/attraction-details'
import { Thumbnail } from '../catalog/thumbnail'
import { PlaceRating } from '../memory/rating'
import { localDate } from '../catalog/model'
import type { Schema } from '../catalog/model'
import { clock, words } from './contracts'
import type { Plan, SavedVersion } from './contracts'

/** Internal method names are not shown to travellers; the meaning is. */
export function plainAssumption(text: string) {
  return /^Travel minutes are estimates from /.test(text) ? 'Travel times are straight-line estimates, not live routing.' : text
}

/** Detailed validation and unincluded-candidate records stay in the proposal data; only what the traveller must act on is shown. */
export function Attention({ plan }: { plan: Plan }) {
  const problems = plan.checks.filter(row => row.status === 'violated').length
  const required = new Set(plan.mandatory_poi_ids.map(id => plan.mandatory_aliases?.[id] ?? id))
  const missing = plan.omitted.filter(issue => issue.poi_id && required.has(issue.poi_id) && issue.code === 'not_selected').length
  if (!problems && !missing) return null
  return <div role="alert" className="notice">
    {problems > 0 && <p>This schedule has a constraint that could not be met, so it cannot be approved as it is. Generate a revised proposal.</p>}
    {missing > 0 && <p>{missing === 1 ? 'One required attraction' : missing + ' required attractions'} could not be scheduled. Adjust the days or the stops and generate again.</p>}
  </div>
}

export function Timeline({ plan, transport, saved }: { plan: Plan; transport?: Schema['TransportMode']; saved?: boolean }) {
  const [chosen, setChosen] = useState<string>()
  const day = plan.schedules.find(row => row.date === chosen) ?? plan.schedules[0]
  if (!day) return <p>No generated daily schedule is available.</p>
  const names = new Map(plan.selected.map(item => [item.poi_id, item.name]))
  const required = new Set(plan.mandatory_poi_ids.map(id => plan.mandatory_aliases?.[id] ?? id))
  const label = (id: string) => names.get(id) ?? (id === day.start_ref ? 'Day start' : id === day.end_ref ? 'Day end' : 'Schedule location')
  return <section className="timeline">
    <p><strong dir="auto">{plan.destination.name}</strong> · {plan.destination.timezone}{transport && ' · ' + words(transport)}</p>
    <nav className="day-picker" aria-label="Itinerary days">
      {plan.schedules.map((row, index) => <Button key={row.date} tone={row.date === day.date ? 'primary' : 'secondary'}
        aria-pressed={row.date === day.date} onClick={() => setChosen(row.date)}>Day {index + 1} · {localDate(row.date)}</Button>)}
    </nav>
    <h3>{localDate(day.date)}</h3>
    {day.visits.length === 0 && <p>No visits scheduled for this day.</p>}
    <ol className="visit-list">
      {day.visits.map((visit, index) => <li key={visit.poi_id + ':' + index}>
        <span className="visit-time">{clock(visit.visit.start)}<span>{clock(visit.visit.end)}</span></span>
        <div><div className="with-thumb"><Thumbnail trip={plan.trip_id} poi={visit.poi_id} name={names.get(visit.poi_id) ?? 'Attraction'} category={null} />
            <h4 dir="auto">{names.get(visit.poi_id) ?? 'Attraction name unavailable'}</h4></div>
          <p>{required.has(visit.poi_id) && 'Required visit · '}{visit.visit.end - visit.visit.start} min · {words(visit.duration_basis)} duration</p>
          <p>Arrival {clock(visit.arrival)} · Opening information {words(visit.opening_status)}</p>
          {visit.opening_evidence && <p className="subtle">Opening source reference <bdi>{visit.opening_evidence}</bdi></p>}
          <AttractionDetails trip={plan.trip_id} poi={visit.poi_id} date={day.date} saved={saved} />
          <PlaceRating trip={plan.trip_id} poi={visit.poi_id} name={names.get(visit.poi_id) ?? 'Attraction'} />
        </div>
      </li>)}
    </ol>
    {day.legs.length > 0 && <details className="reason"><summary><Footprints size={16} aria-hidden /> Travel legs and timing</summary>
      <ul>{day.legs.map((leg, index) => <li key={index}>
        <bdi>{label(leg.origin)}</bdi> to <bdi>{label(leg.destination)}</bdi> · {clock(leg.depart)}–{clock(leg.arrive)} · {leg.arrive - leg.depart} min ({words(leg.basis)})
      </li>)}</ul>
    </details>}
    {day.breaks.length > 0 && <p>Breaks {day.breaks.map(breakTime => clock(breakTime.start) + '–' + clock(breakTime.end)).join(', ')}</p>}
    {day.waiting.length > 0 && <p>Waiting {day.waiting.map(wait => clock(wait.start) + '–' + clock(wait.end)).join(', ')}</p>}
    <p className="schedule-end"><Clock3 size={16} aria-hidden /> Day ends at {clock(day.end_arrival)} local time.</p>
  </section>
}

export function PlanReview({ plan, transport, saved }: { plan: Plan; transport?: Schema['TransportMode']; saved?: boolean }) {
  return <>
    <p><strong>Planning result:</strong> {words(plan.outcome)}{plan.schedules.length > 0 &&
      ' · ' + plan.selected_visit_count + ' visits · ' + plan.travel_minutes + ' travel min'}</p>
    {plan.warnings.map((warning, index) => <p key={index} className="subtle">{warning}</p>)}
    {plan.assumptions.length > 0 && <details className="reason" open><summary>Assumptions</summary>
      <ul>{plan.assumptions.map((assumption, index) => <li key={index}>{plainAssumption(assumption)}</li>)}</ul></details>}
    <Attention plan={plan} />
    <Timeline plan={plan} transport={transport} saved={saved} />
  </>
}

export function SavedTimeline({ version }: { version: SavedVersion }) {
  if (version.plan_snapshot) return <PlanReview plan={version.plan_snapshot.proposal} transport={version.plan_snapshot.request.transport} saved />
  if (!version.items.length) return <p>No saved visits are available for this version.</p>
  const days = new Map<string, SavedVersion['items']>()
  for (const item of version.items) {
    const day = days.get(item.day.trip_date) ?? []
    day.push(item)
    days.set(item.day.trip_date, day)
  }
  return <div className="timeline">
    <p>{version.status === 'draft' ? 'Saved draft selections.' : 'This saved version has no detailed planning snapshot.'}</p>
    {[...days].map(([date, items]) => <section key={date}>
      <h3>{localDate(date)}</h3>
      <ul className="evidence-list">{items.map(item => <li key={item.id}>
        <strong dir="auto"><MapPin size={14} aria-hidden /> {item.poi.name}</strong>
        {item.planned_start && item.planned_end && <span>{item.planned_start} – {item.planned_end}</span>}
      </li>)}</ul>
    </section>)}
  </div>
}
