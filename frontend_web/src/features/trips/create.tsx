import { useQueryClient } from '@tanstack/react-query'
import { ArrowLeft, ArrowRight } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useNavigate } from 'react-router'
import { ApiError, describeError, request } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, LinkButton, Notice, PageHeading } from '../../components/controls'
import { DateInput } from '../../components/date-input'
import type { Destination } from '../catalog/model'
import { CreateDestination } from './create-destination'
import { requireOwnedTrip, tripKeys, tripPath } from './data'

type FieldName = 'title' | 'destination' | 'start_date' | 'end_date' | 'travelers_count'
type Errors = Partial<Record<FieldName, string>>

function outcomeUncertain(error: unknown): boolean {
  return !(error instanceof ApiError) || error.kind === 'network' || error.kind === 'timeout'
    || error.kind === 'invalid-response' || (error.status !== undefined && error.status >= 500)
}

export function Component() {
  const { account, epoch } = useAccount()
  const session = useSession()
  const query = useQueryClient()
  const navigate = useNavigate()
  const [errors, setErrors] = useState<Errors>({})
  const [destination, setDestination] = useState<Destination | null>(null)
  const [pending, setPending] = useState(false)
  const [uncertain, setUncertain] = useState(false)
  const [failure, setFailure] = useState('')
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => { active.current?.abort() }, [])
  const keys = tripKeys(account.id, epoch)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (active.current || uncertain) return
    const form = event.currentTarget
    const fields = new FormData(form)
    const title = String(fields.get('title') ?? '').trim()
    const start_date = String(fields.get('start_date') ?? '')
    const end_date = String(fields.get('end_date') ?? '')
    const travelers_count = Number(fields.get('travelers_count'))
    const next: Errors = {}
    if (!title || title.length > 200) next.title = 'Enter a trip name of up to 200 characters.'
    if (!destination) next.destination = 'Choose a destination from the search results.'
    for (const field of ['start_date', 'end_date'] as const)
      if (form.querySelector('#' + field + '[data-date-invalid]')) next[field] = 'Enter a date as DD/MM/YYYY.'
    if (!next.end_date && start_date && end_date && start_date > end_date) next.end_date = 'Choose an end date on or after the start date.'
    if (!Number.isInteger(travelers_count) || travelers_count < 1 || travelers_count > 2_147_483_647) {
      next.travelers_count = 'Enter a whole number between 1 and 2,147,483,647.'
    }
    setErrors(next)
    setFailure('')
    const first = Object.keys(next)[0]
    if (first || !destination) {
      if (first) form.querySelector<HTMLInputElement>('#' + first)?.focus()
      return
    }
    const controller = new AbortController()
    active.current = controller
    setPending(true)
    try {
      const trip = await session.owned(async (token, signal) => {
        const body = { title, start_date: start_date || null, end_date: end_date || null, travelers_count,
          destination_geonameid: destination.geonameid }
        const result = requireOwnedTrip(await request('/trips', 'POST', { body, token, signal }), account.id)
        if (result.destination?.geonameid !== destination.geonameid) throw new ApiError('invalid-response')
        return result
      }, controller.signal, 'write')
      query.setQueryData(keys.detail(trip.id), trip)
      void query.invalidateQueries({ queryKey: keys.list, exact: true })
      void navigate(tripPath(trip.id) + '/onboarding', { replace: true })
    } catch (error) {
      if (controller.signal.aborted || outcomeUncertain(error)) {
        void query.invalidateQueries({ queryKey: keys.list, exact: true })
        if (!controller.signal.aborted) setUncertain(true)
      } else setFailure(describeError(error))
    } finally {
      active.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  const input = (id: FieldName) => ({
    id, name: id, className: 'input', 'aria-invalid': Boolean(errors[id]),
    'aria-describedby': errors[id] ? id + '-description' : undefined,
  })

  return <div className="narrow-page">
    <Link className="back-link" to="/trips"><ArrowLeft size={16} aria-hidden className="directional" /> My trips</Link>
    <PageHeading title="Create a trip" />
    <form className="surface stack trip-form" noValidate onSubmit={event => void submit(event)} aria-busy={pending}>
      {uncertain && <Notice kind="info">
        <strong>The server did not confirm creation.</strong>
        <p>Check My trips before submitting again. The trip may already be saved.</p>
        <LinkButton to="/trips" tone="secondary">Review My trips</LinkButton>
      </Notice>}
      {failure && <Notice>{failure}</Notice>}
      <Field id="title" label="Trip name" error={errors.title}>
        <input {...input('title')} required maxLength={200} dir="auto" placeholder="e.g. A weekend away" />
      </Field>
      <CreateDestination value={destination} disabled={pending || uncertain} error={errors.destination}
        onChange={place => {
          setDestination(place)
          setErrors(previous => ({ ...previous, destination: undefined }))
          setFailure('')
        }} />
      <div className="form-columns">
        <Field id="start_date" label="Start date (optional)">
          <DateInput {...input('start_date')} />
        </Field>
        <Field id="end_date" label="End date (optional)" error={errors.end_date}>
          <DateInput {...input('end_date')} />
        </Field>
      </div>
      <Field id="travelers_count" label="Travelers" error={errors.travelers_count}>
        <input {...input('travelers_count')} type="number" min={1} max={2_147_483_647} step={1} defaultValue={1} required />
      </Field>
      <div className="form-actions">
        <LinkButton to="/trips" tone="quiet">Cancel</LinkButton>
        <Button type="submit" disabled={pending || uncertain}>
          {pending ? <Busy>Creating trip</Busy> : <>Create trip <ArrowRight size={17} aria-hidden className="directional" /></>}
        </Button>
      </div>
    </form>
  </div>
}
