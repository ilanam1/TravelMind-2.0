
import { useInfiniteQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router'
import { ApiError, describeError, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { EmptyState } from '../../components/states'
import { catalogKeys, localDate } from '../catalog/model'
import type { Schema } from '../catalog/model'
import { useWorkspaceTrip } from '../trips/workspace'
import { freshCompleteVersions, versionKeys } from '../planning/versions-data'
import { useDraftWrite } from './write'

const pageSize = 40
type Row = Schema['ItineraryDisplayItem']
export function Component() {
  const trip = useWorkspaceTrip()
  const session = useSession()
  const { account, epoch } = useAccount()
  const client = useQueryClient()
  const { state, retry, dismiss } = useDraftWrite(trip)
  const query = useInfiniteQuery({
    queryKey: catalogKeys(account.id, epoch).items(trip.id),
    initialPageParam: 0, retry: retryRead, staleTime: 15_000,
    queryFn: ({ signal, pageParam }) => session.owned(async (token, active) => {
      const params = { tripId: trip.id }
      const versionLookup = () => request('/trips/{trip_id}/itinerary/versions', 'GET', {
        token, signal: active, query: new URLSearchParams({ limit: '100' }),
      }, params).then(response => response.results)
      const cached = freshCompleteVersions(client, account.id, epoch, trip.id)
      const [display, initialVersions] = await Promise.all([
        request('/trips/{trip_id}/itinerary/items/display', 'GET', {
          token, signal: active, query: new URLSearchParams({ limit: String(pageSize), offset: String(pageParam) }),
        }, params).catch((error: unknown) => {
          if (error instanceof ApiError && (error.kind === 'timeout' || error.status === 503 || error.status === 502)) return null
          throw error
        }),
        cached ?? versionLookup(),
      ])
      const known = new Set(initialVersions.map(row => row.id))
      const versions = cached && (!display || display.results.some(row => !known.has(row.version_id)))
        ? await versionLookup() : initialVersions
      if (display?.results.some(row => row.trip_id !== trip.id) || versions.some(row => row.trip_id !== trip.id))
        throw new ApiError('invalid-response')
      const drafts = versions.filter(row => row.status === 'draft')
      const bounded = versions.length === 100
      if (display) {
        const draftIds = new Set(drafts.map(row => row.id))
        const classified = new Set(versions.map(row => row.id))
        const unclassified = display.results.some(row => !classified.has(row.version_id))
        return { rows: display.results.filter(row => draftIds.has(row.version_id)),
          more: display.results.length === pageSize, fallback: false, unclassified }
      }
      const latestDraft = drafts[0]
      if (!latestDraft) return { rows: [], more: false, fallback: true, unclassified: bounded }
      const raw = await request('/trips/{trip_id}/itinerary/items', 'GET', {
        token, signal: active, query: new URLSearchParams({
          version_id: latestDraft.id, limit: String(pageSize), offset: String(pageParam),
        }),
      }, params)
      if (raw.results.some(row => row.trip_id !== trip.id || row.version_id !== latestDraft.id))
        throw new ApiError('invalid-response')
      return {
        rows: raw.results.map(row => ({ ...row, version_number: latestDraft.version_number }) as Row),
        more: raw.results.length === pageSize, fallback: true, unclassified: false,
      }
    }, signal),
    getNextPageParam: (last, _pages, offset) => last.more ? offset + pageSize : undefined,
  })
  const rows = query.data?.pages.flatMap(page => page.rows) ?? []
  const unclassified = query.data?.pages.some(page => page.unclassified)
  const groups = new Map<string, Row[]>()
  for (const row of rows) {
    const day = row.trip_date ?? ''
    const group = groups.get(day)
    if (group) group.push(row)
    else groups.set(day, [row])
  }
  function refresh() {
    void client.invalidateQueries({ queryKey: [...versionKeys(account.id, epoch, trip.id), 'list'], exact: true, refetchType: 'none' })
    void query.refetch()
  }
  return <section className="surface feature-panel">
    <h2>Draft selections</h2>
    <p>Choose attractions in Discover or Recommendations and add them to a trip day. Draft selections have no optimized schedule.</p>
    <div className="feature-actions"><Link to="../discover">Find attractions</Link>
      <Link to="../planner">Open planner</Link>
      <Button tone="secondary" disabled={query.isFetching} onClick={refresh}>Refresh saved selections</Button>
    </div>
    {state?.kind === 'pending' && <p role="status"><Busy>Saving draft selection</Busy></p>}
    {state?.kind === 'saved' && <Notice kind="success">Selection saved for {localDate(state.command.date)}.</Notice>}
    {state?.kind === 'uncertain' && <Notice>
      The selection for <bdi>{state.command.name}</bdi> could not be confirmed. Review the saved draft before retrying this same selection.
      <div className="feature-actions"><Button tone="secondary" disabled={!query.isSuccess || query.isFetching}
        onClick={retry}>Retry same draft selection</Button>
        <Button tone="quiet" disabled={!query.isSuccess || query.isFetching}
          onClick={dismiss}>Continue without retry</Button></div>
    </Notice>}
    {query.isFetching && <p role="status"><Busy>Loading saved selections</Busy></p>}
    {query.isError && <Notice>{describeError(query.error)}</Notice>}
    {query.data?.pages.some(page => page.fallback) && <Notice kind="info">
      Full draft details could not be loaded. Only saved items from the latest confirmed draft are available without names and dates.
    </Notice>}
    {unclassified && <Notice kind="info">Some saved items could not be confirmed as drafts.{' '}
      <Link to="../itinerary">Review version history</Link></Notice>}
    {query.isSuccess && rows.length === 0 && !query.hasNextPage && !unclassified && <EmptyState symbol="compass" title="No saved selections"
      description="Choose a trip day and add a catalog attraction to get started." />}
    {rows.length > 0 && <><h3>Saved draft selections</h3>
      {Array.from(groups, ([date, group]) => <section key={date} className="saved-day">
        <h4>{date ? localDate(date) : 'Date unavailable'}</h4>
        <ul>{group.map((row: Row) => <li key={row.id}><bdi>{row.poi_name ?? 'Attraction name unavailable'}</bdi>
          <span>{row.version_number == null ? 'Version unavailable' : 'Version ' + row.version_number}</span></li>)}</ul>
      </section>)}
    </>}
    {query.hasNextPage && <Button tone="secondary" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>Load more selections</Button>}
  </section>
}
