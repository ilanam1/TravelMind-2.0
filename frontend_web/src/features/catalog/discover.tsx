
import { useQuery } from '@tanstack/react-query'
import { MapPin } from 'lucide-react'
import { useState } from 'react'
import { describeError, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { EmptyState } from '../../components/states'
import { AddToDraft, SelectionPanel } from '../drafts/selection'
import { Thumbnail } from './thumbnail'
import { useWorkspaceTrip } from '../trips/workspace'
import { useTripDestination } from './context'
import { DestinationPicker } from './destination'
import { defaultFilters, Filters } from './filters'
import { catalogKeys, categoryName, countryName, distance } from './model'

export function Component() {
  const trip = useWorkspaceTrip()
  return <Discovery key={trip.id} />
}

function Discovery() {
  const trip = useWorkspaceTrip()
  const { account, epoch } = useAccount()
  const session = useSession()
  const destination = useTripDestination(trip)
  const [filters, setFilters] = useState(defaultFilters)
  const coordinates = destination?.latitude != null && destination.longitude != null
  const params = new URLSearchParams({
    latitude: String(destination?.latitude ?? ''), longitude: String(destination?.longitude ?? ''),
    radius_km: String(filters.radius), limit: String(filters.limit),
  })
  filters.categories.forEach(category => params.append('category', category))
  const query = useQuery({
    queryKey: catalogKeys(account.id, epoch).discovery(trip.id, (destination?.geonameid ?? '') + ':' + params.toString()),
    enabled: coordinates, retry: retryRead, staleTime: 60_000,
    queryFn: ({ signal }) => session.owned((token, active) => request('/pois/search', 'GET', {
      token, signal: active, query: params,
    }), signal),
  })

  return <div className="feature-stack">
    <section className="feature-intro"><h2>Discover attractions</h2>
      <p>Explore catalog places near your destination. Distances are straight-line estimates from the destination center.</p></section>
    <DestinationPicker trip={trip} />
    {destination && !coordinates && <Notice kind="info">This destination has no coordinates. Choose another destination to search nearby.</Notice>}
    {coordinates && <>
      <Filters mode="discover" initial={filters} apply={next => setFilters(next)} />
      {query.isFetching && <p role="status"><Busy>{query.data ? 'Refreshing attractions' : 'Finding attractions'}</Busy></p>}
      {query.isError && <Notice>{describeError(query.error)} <Button tone="secondary" onClick={() => void query.refetch()}>Retry search</Button></Notice>}
      {query.isSuccess && query.data.results.length === 0 && <EmptyState symbol="compass" title="No nearby attractions"
        description="Try a wider search radius or fewer category filters." />}
      {!!query.data?.results.length && <SelectionPanel trip={trip}>
        <div className="catalog-grid">{query.data.results.map(poi => <article className="surface catalog-card" key={poi.poi_id}>
          <header className="with-thumb"><Thumbnail trip={trip.id} poi={poi.poi_id} name={poi.name} category={poi.category} />
            <div><span className="overline">{categoryName(poi.category)}</span><h3 dir="auto">{poi.name}</h3>
              {poi.local_name && <p className="subtle local-name" dir="auto">{poi.local_name}</p>}</div></header>
          <p className="catalog-distance"><MapPin size={16} aria-hidden />{distance(poi.distance_km)}{poi.country_code && ' · ' + countryName(poi.country_code)}</p>
          {(poi.source_type || poi.osm_source_id || poi.wv_source_id) && <p className="subtle">
            Source: {poi.source_type?.replaceAll('_', ' ') ?? (poi.osm_source_id ? 'OpenStreetMap' : 'Wikivoyage')}</p>}
          <AddToDraft poi={poi.poi_id} name={poi.name} />
        </article>)}</div>
      </SelectionPanel>}
    </>}
  </div>
}
