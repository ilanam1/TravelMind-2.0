
import { createContext, useContext, useId } from 'react'
import type { ReactNode } from 'react'
import { Link } from 'react-router'
import { describeError } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { Busy, Button, Field, Notice } from '../../components/controls'
import { DateInput } from '../../components/date-input'
import { useCatalog, useTripDestination } from '../catalog/context'
import { localDate } from '../catalog/model'
import { tripPath } from '../trips/data'
import { useDraftWrite, validDraftDate } from './write'

export { validDraftDate } from './write'

const Selection = createContext<{
  date: string; pending: string | undefined; uncertain: boolean
  add: (poi: string, name: string) => void; trip: Trip
} | null>(null)

export function SelectionPanel({ trip, children, trustSelectedDestination = true }: {
  trip: Trip; children: ReactNode; trustSelectedDestination?: boolean
}) {
  const destination = useTripDestination(trip)
  const { date, state, submit, selectDate } = useDraftWrite(trip)
  const dateId = useId()
  const pending = state?.kind === 'pending' ? state.command.poi : undefined
  const uncertain = state?.kind === 'uncertain'
  const draftLink = tripPath(trip.id) + '/draft'
  return <Selection.Provider value={{
    date, pending, uncertain, trip,
    add: (poi, name) => void submit({ poi, name, date,
      destinationId: trustSelectedDestination ? destination?.geonameid : undefined }),
  }}>
    <section className="surface feature-panel">
      <div className="feature-actions split"><h3>Add to a draft day</h3><Link to={draftLink}>Review draft selections</Link></div>
      {trip.status === 'draft' && trip.start_date && trip.end_date ? <div className="date-field">
        <Field label="Draft day" id={dateId}>
          <DateInput id={dateId} min={trip.start_date} max={trip.end_date}
            value={date} disabled={!!pending || uncertain} onChange={iso => { if (iso) selectDate(iso) }} />
        </Field>
      </div> : <p>A draft trip with a start and end date is required to save a selection.</p>}
      {state?.kind === 'saved' && state.command.date === date && <Notice kind="success">Selection saved for {localDate(date)}.</Notice>}
      {(state?.kind === 'failed' || uncertain) && <Notice>{uncertain ? <>
        The selection could not be confirmed. Review your saved draft before submitting again.{' '}
        <Link to={draftLink}>Review the draft</Link>
      </> : describeError(state?.error)}</Notice>}
    </section>
    {children}
  </Selection.Provider>
}

export function AddToDraft({ poi, name }: { poi: string; name: string }) {
  const selection = useContext(Selection)
  const { selections } = useCatalog()
  if (!selection || !validDraftDate(selection.trip, selection.date) || !poi) return null
  const saved = selections[selection.trip.id]?.some(row => row.catalogId === poi && row.draft.trip_date === selection.date)
  return <Button tone="secondary" disabled={saved || !!selection.pending || selection.uncertain}
    aria-label={(saved ? 'Saved to draft: ' : 'Add to draft: ') + name} onClick={() => selection.add(poi, name)}>
    {selection.pending === poi ? <Busy>Adding</Busy> : saved ? 'Saved to draft' : 'Add to draft'}
  </Button>
}
