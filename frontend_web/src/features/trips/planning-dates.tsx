import { useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { describeError, request } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, Notice } from '../../components/controls'
import { DateInput } from '../../components/date-input'
import { requireOwnedTrip, tripKeys } from './data'

export const maxTripDays = 14

export function tripDayCount(trip: Trip) {
  if (!trip.start_date || !trip.end_date) return 0
  return 1 + (Date.parse(trip.end_date) - Date.parse(trip.start_date)) / 86_400_000
}

export function PlanningDates({ trip }: { trip: Trip }) {
  const session = useSession()
  const { account, epoch } = useAccount()
  const cache = useQueryClient()
  const locked = useRef(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  if (trip.status !== 'draft') return <Notice kind="info">Trip dates are unavailable.</Notice>
  return <form className="surface feature-panel stack" onSubmit={event => {
    event.preventDefault()
    if (locked.current) return
    const fields = new FormData(event.currentTarget)
    const start_date = String(fields.get('start') ?? '')
    const end_date = String(fields.get('end') ?? '')
    if (!start_date || !end_date || start_date > end_date) {
      setError('Enter a start date and an end date on or after it.')
      return
    }
    locked.current = true
    setPending(true)
    setError('')
    void session.owned((token, signal) => request('/trips/{trip_id}/dates', 'PATCH', {
      token, signal, body: { start_date, end_date },
    }, { tripId: trip.id }), undefined, 'write').then(result => {
      const keys = tripKeys(account.id, epoch)
      cache.setQueryData(keys.detail(trip.id), requireOwnedTrip(result, account.id, trip.id))
      void cache.invalidateQueries({ queryKey: keys.list, exact: true })
    }).catch(cause => setError(describeError(cause))).finally(() => {
      locked.current = false
      setPending(false)
    })
  }}>
    <h2>Add trip dates</h2>
    {error && <Notice>{error}</Notice>}
    <div className="form-columns">
      <Field id="plan-trip-start" label="Start date">
        <DateInput id="plan-trip-start" name="start" defaultValue={trip.start_date ?? ''} required />
      </Field>
      <Field id="plan-trip-end" label="End date">
        <DateInput id="plan-trip-end" name="end" defaultValue={trip.end_date ?? ''} required />
      </Field>
    </div>
    <div><Button type="submit" disabled={pending}>{pending ? <Busy>Saving dates</Busy> : 'Save dates'}</Button></div>
  </form>
}
