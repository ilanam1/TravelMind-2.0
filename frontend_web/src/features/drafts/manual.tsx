import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, MapPin, PenLine, Plus } from 'lucide-react'
import { useRef, useState } from 'react'
import { ApiError, describeError, request, retryRead } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, LinkButton, Notice } from '../../components/controls'
import { useCatalog, useTripDestination } from '../catalog/context'
import { AttractionEvidence, DiscoveryRefresh, useDiscovery } from '../catalog/discovery'
import { AttractionDetails } from '../catalog/attraction-details'
import { Thumbnail } from '../catalog/thumbnail'
import { catalogKeys, categories, categoryName, distance, localDate } from '../catalog/model'
import type { Category, DestinationCenter, Schema } from '../catalog/model'
import { calendarDays } from '../planning/inputs'
import { PlaceRating } from '../memory/rating'
import { useTripWork } from '../planning/session'
import { versionKeys } from '../planning/versions-data'
import { tripPath } from '../trips/data'
import { maxTripDays, PlanningDates, tripDayCount } from '../trips/planning-dates'
import { useWorkspaceTrip } from '../trips/workspace'
import { draftPath, useDraftLayout } from './layout'
import { useDraftWrite } from './write'

export function Component() {
  const trip = useWorkspaceTrip()
  const destination = useTripDestination(trip)
  const count = tripDayCount(trip)
  if (trip.status !== 'draft') return <Notice kind="info">Open the saved itinerary to review this trip.</Notice>
  if (!count) return <PlanningDates trip={trip} />
  if (count > maxTripDays) return <Notice kind="info">Manual planning supports trips of up to {maxTripDays} days.</Notice>
  if (!destination) return <Notice kind="info">Choose a destination in <LinkButton to="../discover">Discover</LinkButton> to plan this trip.</Notice>
  return <Manual key={trip.id} trip={trip} destination={destination}
    days={calendarDays(trip.start_date!, count, trip)} />
}

function Manual({ trip, destination, days }: { trip: Trip; destination: DestinationCenter; days: string[] }) {
  const session = useSession()
  const { account, epoch } = useAccount()
  const cache = useQueryClient()
  const { forgetSelection } = useCatalog()
  const { lock } = useTripWork(trip.id)
  const { state, submit, retry, dismiss } = useDraftWrite(trip)
  const layout = useDraftLayout(trip.id)
  const discovery = useDiscovery(trip.id)
  const [day, setDay] = useState(days[0]!)
  const [filter, setFilter] = useState<{ name: string; category: Category | '' }>({ name: '', category: '' })
  const mutating = useRef(false)
  const params = { tripId: trip.id }
  const keys = catalogKeys(account.id, epoch)
  const searched = filter.name !== ''
  const recommended: Schema['RecommendationRequest'] = {
    geonameid: destination.geonameid, limit: 40, radius_km: 15, method: 'personalized',
    excluded_categories: filter.category
      ? (Object.keys(categories) as Category[]).filter(category => category !== filter.category) : [],
  }
  const nearby = useQuery({
    queryKey: [...keys.discovery(trip.id, 'manual'), destination.geonameid, filter],
    enabled: searched && destination.latitude != null && destination.longitude != null,
    retry: retryRead, staleTime: 60_000,
    queryFn: ({ signal }) => session.owned((token, active) => {
      const query = new URLSearchParams({ latitude: String(destination.latitude), longitude: String(destination.longitude),
        radius_km: '25', limit: '24', q: filter.name })
      if (filter.category) query.set('category', filter.category)
      return request('/pois/search', 'GET', { token, signal: active, query })
    }, signal),
  })
  const ranking = useQuery({
    queryKey: keys.recommendation(trip.id, recommended), enabled: !searched, retry: retryRead, staleTime: 30_000,
    queryFn: ({ signal }) => session.owned(async (token, active) => {
      const result = await request('/trips/{trip_id}/recommendations', 'POST', { body: recommended, token, signal: active }, params)
      if (result.trip_id !== trip.id || result.destination.geonameid !== destination.geonameid) throw new ApiError('invalid-response')
      return result
    }, signal),
  })
  const edit = useMutation({
    mutationFn: (body: Schema['DraftEdit']) => session.owned((token, signal) =>
      request(draftPath, 'PATCH', { token, signal, body }, params), undefined, 'write'),
    onSuccess: (_, body) => forgetSelection(trip.id, body.item_id),
    onSettled: async (_, _error, body) => {
      void cache.invalidateQueries({ queryKey: keys.items(trip.id), exact: true })
      void cache.invalidateQueries({ queryKey: [...versionKeys(account.id, epoch, trip.id), 'detail', body.version_id], exact: true })
      await layout.refetch()
    },
  })
  const applying = edit.isPending || state?.kind === 'pending' || state?.kind === 'uncertain'
  const listings = searched ? nearby : ranking
  const items = layout.data?.items ?? []
  const offers = discovery.status.data?.offers ?? []
  const evidence = { ...Object.fromEntries(offers.map(offer => [offer.catalog_id, offer.evidence])),
    ...ranking.data?.discovery_evidence }
  const cachedExternal = searched ? offers.flatMap(({ external_place: place, catalog_id: id }) =>
    place && (!filter.category || filter.category === place.category)
      && place.name.toLowerCase().includes(filter.name.toLowerCase())
      ? [{ poi_id: id, name: place.name, category: place.category, distance_km: null }] : []) : []
  const places = [...(listings.data?.results ?? []), ...cachedExternal]

  async function change(item: Schema['DraftLayoutItem'], action: Schema['DraftEdit']['action'], to_date?: string) {
    if (applying || mutating.current) return
    const release = lock('draft-write')
    if (!release) return
    mutating.current = true
    try {
      await edit.mutateAsync({ action, to_date, item_id: item.id, version_id: item.version_id,
        day_id: item.day_id, position: item.position })
    } catch {
      // Refetching reconciles unconfirmed writes before another edit can run.
    } finally {
      mutating.current = false
      release()
    }
  }

  return <div className="feature-stack">
    <section className="mode-header">
      <div>
        <p className="overline"><PenLine size={14} aria-hidden /> Planning mode · Manual</p>
        <h2>Plan it myself</h2>
        <p>{trip.travelers_count} {trip.travelers_count === 1 ? 'traveler' : 'travelers'} · {localDate(days[0]!)} – {localDate(days.at(-1)!)}</p>
      </div>
      <div className="feature-actions">
        <LinkButton to={tripPath(trip.id) + '/smart'} tone="secondary">Smart AI Planning</LinkButton>
        <a href="#manual-draft">Review saved days</a>
      </div>
    </section>
    <div className="manual-workspace">
    <section className="surface feature-panel stack manual-discovery">
      <h2>{searched ? 'Matching attractions' : 'Recommended attractions'}</h2>
      {!searched && <p>{ranking.data?.personalization_applied ? 'Suggestions based on your interests and nearby catalog attractions.'
        : places.some(place => evidence[place.poi_id])
          ? 'Source-supported highlights and nearby attractions.'
          : 'Nearby attractions from the local catalog.'}</p>}
      <DiscoveryRefresh discovery={discovery} />
      <form className="manual-toolbar" onSubmit={event => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        setFilter({ name: String(form.get('name') ?? '').trim(), category: String(form.get('category') ?? '') as Category | '' })
      }}>
        <Field id="manual-search" label="Attraction name"><input id="manual-search" name="name" className="input" maxLength={100} /></Field>
        <Field id="manual-category" label="Category"><select id="manual-category" name="category" className="input">
          <option value="">All categories</option>
          {Object.entries(categories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></Field>
        <Button type="submit" tone="secondary">Search attractions</Button>
      </form>
      <Field id="manual-day" label="Add attractions to">
        <select id="manual-day" className="input" value={day} onChange={event => setDay(event.target.value)}>
          {days.map(date => <option key={date} value={date}>{localDate(date)}</option>)}
        </select>
      </Field>
      {listings.isFetching && <p role="status"><Busy>Finding attractions</Busy></p>}
      {listings.isError && <Notice>{describeError(listings.error)} <Button tone="secondary" onClick={() => void listings.refetch()}>Try again</Button></Notice>}
      {listings.isSuccess && places.length === 0 && <p>No attractions match this selection.</p>}
      <ul className="manual-results">{places.map(place => {
        const selected = items.some(item => item.catalog_id === place.poi_id && item.trip_date === day)
        const source = evidence[place.poi_id]
        return <li className="place-card" key={place.poi_id}>
          <div className="place-main">
            <Thumbnail trip={trip.id} poi={place.poi_id} name={place.name} category={place.category} />
            <div className="place-text"><h3 dir="auto">{place.name}</h3>
              {'local_name' in place && place.local_name && <p className="subtle local-name" dir="auto">{place.local_name}</p>}
              <p className="place-meta"><span className="chip">{categoryName(place.category)}</span>
                {place.distance_km != null && <span className="place-distance"><MapPin size={14} aria-hidden /> {distance(place.distance_km)}</span>}</p></div>
            <Button tone={selected ? 'quiet' : 'secondary'} className="place-add" disabled={applying || selected || !layout.isSuccess}
              aria-label={selected ? 'Added: ' + place.name : 'Add ' + place.name}
              onClick={() => void submit({ poi: place.poi_id, name: place.name, date: day, destinationId: destination.geonameid })}>
              {selected ? <><Check size={16} aria-hidden /> Added</> : <><Plus size={16} aria-hidden /> Add to day</>}
            </Button>
          </div>
          {source && <AttractionEvidence evidence={source} />}
          <AttractionDetails trip={trip.id} poi={place.poi_id} date={day} />
          <PlaceRating trip={trip.id} poi={place.poi_id} name={place.name} />
        </li>
      })}</ul>
    </section>
    <section className="surface feature-panel stack" id="manual-draft">
      <h2>Your itinerary draft</h2>
      <p>Selections save as you add or edit them.</p>
      {layout.isFetching && <p role="status"><Busy>Loading saved selections</Busy></p>}
      {layout.isError && <Notice>{describeError(layout.error)} <Button tone="secondary" onClick={() => void layout.refetch()}>Reload draft</Button></Notice>}
      {edit.isError && <Notice>{describeError(edit.error)} Check the refreshed draft before editing again.</Notice>}
      {state?.kind === 'failed' && <Notice>{describeError(state.error)}</Notice>}
      {state?.kind === 'uncertain' && <Notice>The addition could not be confirmed. Review the saved draft.
        <Button tone="secondary" disabled={layout.isFetching} onClick={retry}>Retry same selection</Button>
        <Button tone="quiet" disabled={layout.isFetching} onClick={dismiss}>Continue</Button>
      </Notice>}
      {days.map((date, index) => {
        const selected = items.filter(item => item.trip_date === date)
        return <section className="saved-day" key={date}>
          <h3>Day {index + 1} · {localDate(date)}</h3>
          {selected.length === 0 ? <p>No attractions saved.</p> : <ol>{selected.map((item, position) =>
            <li key={item.id} className="stack draft-item">
              <div className="with-thumb">
                {item.catalog_id && <Thumbnail trip={trip.id} poi={item.catalog_id} name={item.poi_name ?? 'Saved attraction'} category={null} />}
                <strong dir="auto">{item.poi_name ?? 'Saved attraction'}</strong></div>
              {item.catalog_id && <AttractionDetails trip={trip.id} poi={item.catalog_id} date={date} />}
              {item.catalog_id && <PlaceRating trip={trip.id} poi={item.catalog_id} name={item.poi_name ?? 'Saved attraction'} />}
              <div className="feature-actions draft-actions">
                <Button tone="secondary" disabled={applying || item.is_locked || position === 0}
                  onClick={() => void change(item, 'up')}>Move up</Button>
                <Button tone="secondary" disabled={applying || item.is_locked || position === selected.length - 1}
                  onClick={() => void change(item, 'down')}>Move down</Button>
                <select aria-label={'Move ' + (item.poi_name ?? 'attraction') + ' to another day'} className="input"
                  value="" disabled={applying || item.is_locked || days.length === 1}
                  onChange={event => { if (event.target.value) void change(item, 'move', event.target.value) }}>
                  <option value="">Move to day…</option>
                  {days.filter(target => target !== date).map(target => <option key={target} value={target}>{localDate(target)}</option>)}
                </select>
                <Button tone="quiet" disabled={applying || item.is_locked}
                  onClick={() => void change(item, 'remove')}>Remove</Button>
              </div>
            </li>)}</ol>}
        </section>
      })}
    </section>
    </div>
  </div>
}
