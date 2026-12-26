
import { useQuery } from '@tanstack/react-query'
import { MapPin } from 'lucide-react'
import { useEffect, useState } from 'react'
import { describeError, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, Notice } from '../../components/controls'
import type { Trip } from '../../api/contracts'
import { useCatalog, useTripDestination } from './context'
import { catalogKeys, countryName } from './model'
import type { DestinationCenter } from './model'

export function placeDetails(place: DestinationCenter) {
  return [countryName(place.country_code), place.admin1_code && 'Region ' + place.admin1_code,
    place.admin2_code && 'District ' + place.admin2_code, place.timezone].filter(Boolean).join(' · ')
}

export function useDestinationSearch(scope: string, search: string, code: string, open: boolean) {
  const { account, epoch } = useAccount()
  const session = useSession()
  const [debounced, setDebounced] = useState({ input: '', code: '' })
  const input = search.trim()
  const validCountry = !code || /^[A-Z]{2}$/.test(code)
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced({ input, code }), 350)
    return () => window.clearTimeout(timer)
  }, [input, code])
  const waiting = debounced.input !== input || debounced.code !== code
  const enabled = open && input.length >= 2 && validCountry && !waiting
  const query = useQuery({
    queryKey: catalogKeys(account.id, epoch).destinations(scope, input, code),
    enabled, staleTime: 120_000, retry: retryRead,
    queryFn: ({ signal }) => session.owned((token, active) => {
      const params = new URLSearchParams({ q: input, limit: '8' })
      if (code) params.set('country_code', code)
      return request('/destinations/search', 'GET', { token, signal: active, query: params })
    }, signal),
  })
  return { query, enabled, searching: open && input.length >= 2 && validCountry && (waiting || query.isFetching) }
}

export function DestinationPicker({ trip }: { trip: Trip }) {
  const { selectDestination } = useCatalog()
  const destination = useTripDestination(trip)
  const [search, setSearch] = useState('')
  const [country, setCountry] = useState('')
  const [open, setOpen] = useState(!destination)
  const code = country.trim().toUpperCase()
  const validCountry = !code || /^[A-Z]{2}$/.test(code)
  const { query, enabled, searching } = useDestinationSearch(trip.id, search, code, open && !trip.destination)
  return <section className="surface feature-panel destination-panel" aria-label="Destination">
    {destination && <div className="destination-summary">
      <span className="icon-tile"><MapPin size={21} aria-hidden /></span>
      <div><h2 dir="auto">{destination.name}</h2><p>{placeDetails(destination)}</p></div>
      {!trip.destination && <Button tone="secondary" onClick={() => setOpen(value => !value)} aria-expanded={open}>
        {open ? 'Close search' : 'Change destination'}
      </Button>}
    </div>}
    {!destination && <h2>Choose a destination</h2>}
    {!trip.destination && <p className="subtle">This trip has no saved destination. Choose a search center for this session.</p>}
    {open && !trip.destination && <>
      <div className="feature-fields destination-fields">
        <Field label="Destination name" id="destination-name">
          <input className="input" id="destination-name" value={search} maxLength={100}
            placeholder="Search by city or region" onChange={event => setSearch(event.target.value)} />
        </Field>
        <Field label="Country code (optional)" id="destination-country" error={validCountry ? undefined : 'Use a two-letter code.'}>
          <input className="input" id="destination-country" value={country} maxLength={2} placeholder="FR"
            aria-invalid={!validCountry} aria-describedby={!validCountry ? 'destination-country-description' : undefined}
            onChange={event => setCountry(event.target.value)} />
        </Field>
      </div>
      {searching && <p role="status"><Busy>Searching destinations</Busy></p>}
      {enabled && query.isError && <Notice>{describeError(query.error)} <Button tone="secondary" onClick={() => void query.refetch()}>Retry search</Button></Notice>}
      {enabled && !query.isFetching && !query.isError && query.data?.results.length === 0 && <p>No destinations match this search.</p>}
      {enabled && !!query.data?.results.length && <ul className="destination-results">
        {query.data.results.map(place => <li key={place.geonameid}>
          <div><strong dir="auto">{place.name}</strong><p>{placeDetails(place)} · GeoNames {place.geonameid}</p>
            {(place.latitude == null || place.longitude == null) && <p>Coordinates unavailable</p>}
          </div>
          <Button tone="secondary" aria-label={'Select ' + place.name + ', ' + placeDetails(place) + ', GeoNames ' + place.geonameid}
            onClick={() => { selectDestination(trip.id, place); setOpen(false) }}
          >Select</Button>
        </li>)}
      </ul>}
    </>}
  </section>
}
