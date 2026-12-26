
import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { ApiError, describeError, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { EmptyState } from '../../components/states'
import { SelectionPanel } from '../drafts/selection'
import { useMemory } from '../memory/data'
import { useWorkspaceTrip } from '../trips/workspace'
import { useTripDestination } from './context'
import { DestinationPicker } from './destination'
import { defaultFilters, Filters } from './filters'
import { catalogKeys, distance, interests, originNames, rankingNames } from './model'
import { RecommendationCard } from './recommendation-card'
import type { Schema } from './model'

export function Component() {
  const { id } = useWorkspaceTrip()
  return <Recommendations key={id} />
}

function Recommendations() {
  const trip = useWorkspaceTrip()
  const destination = useTripDestination(trip)
  const { account, epoch } = useAccount()
  const session = useSession()
  const [filters, setFilters] = useState(defaultFilters)
  const body: Schema['RecommendationRequest'] = {
    geonameid: destination?.geonameid ?? '', radius_km: filters.radius, limit: filters.limit,
    excluded_categories: filters.categories, method: filters.method,
  }
  const enabled = destination?.latitude != null && destination.longitude != null
  const query = useQuery({
    queryKey: catalogKeys(account.id, epoch).recommendation(trip.id, body), enabled, retry: retryRead, staleTime: 30_000,
    queryFn: ({ signal }) => session.owned(async (token, active) => {
      const data = await request('/trips/{trip_id}/recommendations', 'POST', { token, signal: active, body }, { tripId: trip.id })
      if (data.trip_id !== trip.id || data.destination?.geonameid !== body.geonameid) throw new ApiError('invalid-response')
      return data
    }, signal),
  })
  const memory = useMemory(!!query.data?.results.length)
  const data = query.data
  return <div className="feature-stack">
    <section className="feature-intro"><h2>Recommendations</h2>
      <p>Personalized ranking uses trip and global interests, learned evidence when available, and proximity. Unweighted ranking gives catalog interests equal weight.</p></section>
    <DestinationPicker trip={trip} />
    {destination && !enabled && <Notice kind="info">Choose a destination with coordinates to see recommendations.</Notice>}
    {enabled && <>
      <Filters mode="recommendations" initial={filters} apply={next => setFilters(next)} />
      {query.isFetching && <p role="status"><Busy>{data ? 'Refreshing recommendations' : 'Ranking catalog attractions'}</Busy></p>}
      {query.isError && <Notice>{describeError(query.error)} <Button tone="secondary" onClick={() => void query.refetch()}>Retry recommendations</Button></Notice>}
      {data && <section className="surface feature-panel">
        <div className="feature-actions split"><h3>{rankingNames[data.applied_method]} results</h3>
          <Button tone="secondary" disabled={query.isFetching} onClick={() => void query.refetch()}>Refresh recommendations</Button></div>
        <p>{data.result_count} results from {data.candidate_count} candidates · {distance(data.radius_km)} search radius</p>
        {data.requested_method !== data.applied_method && <p>Requested ranking could not be applied with the available evidence.</p>}
        {data.learned_personalization_applied && <p>Learned preferences contributed to this ranking.</p>}
        {data.learned_ranking_adjusted && <p>Results were balanced by interest. Display order can differ from score order.</p>}
        {data.learned_memory_status === 'unavailable' && <p>Learned memory is currently unavailable.</p>}
        {data.learned_memory_status === 'disabled' && <p>Learned personalization is disabled.</p>}
        {!!data.unsupported_interests?.length && <p>Candidate evidence unavailable for {data.unsupported_interests.map(key => interests[key]).join(', ')}.</p>}
        <details className="reason"><summary>Coverage and preference sources</summary>
          <p>{data.retrieval.eligible_within_radius} eligible catalog records within radius. Additional local catalog evidence: {data.enrichment_status}.</p>
          <ul>{data.preferences.interests.filter(item => item.origin !== 'unspecified').map(item => <li key={item.interest}>
            {interests[item.interest]} · {item.weight}/5 · {originNames[item.origin]}
            {item.supporting_feedback_count != null && ' · ' + item.supporting_feedback_count + ' supporting ratings'}
          </li>)}</ul>
        </details>
      </section>}
      {data?.results.length === 0 && <EmptyState symbol="compass" title="No matching recommendations"
        description="Try a wider radius or remove some category exclusions." />}
      {!!data?.results.length && <SelectionPanel trip={trip}>
        {memory.isError && <Notice>Ratings are unavailable. <Button tone="secondary" onClick={() => void memory.refetch()}>Reload memory</Button></Notice>}
        {memory.isPending && <p role="status"><Busy>Loading saved ratings</Busy></p>}
        {memory.data && !memory.data.enabled && <p className="subtle">You can save ratings while learning-based ranking is disabled.</p>}
        {memory.data && !memory.data.writable && <p className="subtle">Ratings are currently read-only.</p>}
        <ol className="catalog-grid">{data.results.map((item, index) => <RecommendationCard key={item.poi_id}
          item={item} position={index + 1} trip={trip.id} memory={memory.isError ? undefined : memory.data} />)}</ol>
      </SelectionPanel>}
    </>}
  </div>
}
