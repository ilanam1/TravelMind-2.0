
import { Link, useParams } from 'react-router'
import { ApiError, describeError } from '../../api/client'
import { Busy, Button, Notice } from '../../components/controls'
import { EmptyState } from '../../components/states'
import { tripPath, isTripId } from '../trips/data'
import { useWorkspaceTrip } from '../trips/workspace'
import { SavedTimeline } from './timeline'
import { useSavedVersion, useVersions } from './versions-data'

export function Component() {
  const { id } = useWorkspaceTrip()
  const routeVersion = useParams().versionId?.toLowerCase()
  const list = useVersions(id)
  const rows = list.data?.pages.flat() ?? []
  const current = rows.find(version => version.is_current)
  const versionId = routeVersion ?? current?.id
  const invalid = routeVersion !== undefined && !isTripId(routeVersion)
  const detail = useSavedVersion(id, invalid ? undefined : versionId)
  const link = tripPath(id) + '/itinerary'
  const metadata = rows.find(version => version.id === versionId) ?? detail.data
  return <div className="feature-stack">
    <section className="feature-intro"><h2>Saved itinerary</h2><p>Review the current plan or open a saved version.</p></section>
    {(invalid || (detail.error instanceof ApiError && detail.error.status === 404)) && <Notice>
      This itinerary version is unavailable. <Link to={link}>Return to current itinerary</Link>
    </Notice>}
    {!!versionId && !invalid && detail.isPending && <p role="status"><Busy>Loading saved version</Busy></p>}
    {detail.isError && !(detail.error instanceof ApiError && detail.error.status === 404) && <Notice>{describeError(detail.error)}
      {' '}<Button tone="secondary" onClick={() => void detail.refetch()}>Retry saved version</Button></Notice>}
    {detail.data && <section className="surface feature-panel">
      <h2>Version {detail.data.version_number}</h2>
      <p>{metadata?.is_current ? 'Current approved itinerary' : metadata?.status === 'draft' ? 'Draft version' : 'Previous approved version'}</p>
      <SavedTimeline version={detail.data} />
    </section>}
    {!routeVersion && !current && list.isSuccess && !list.isFetching && !list.hasNextPage &&
      <EmptyState symbol="compass" title="No approved itinerary" description="Generate and approve a proposal to save the first itinerary."
        action={<Link to={tripPath(id) + '/planner'}>Open planner</Link>} />}
    <section className="surface feature-panel">
      <div className="feature-actions split"><h2>Version history</h2>
        <Button tone="secondary" disabled={list.isFetching} onClick={() => void list.refetch()}>Refresh versions</Button>
      </div>
      {list.isFetching && <p role="status"><Busy>Loading versions</Busy></p>}
      {list.isError && <Notice>{describeError(list.error)}
        {' '}<Button tone="secondary" onClick={() => void list.refetch()}>Retry version history</Button></Notice>}
      {rows.length > 0 && <ul className="evidence-list">{rows.map(version => <li key={version.id}>
        <Link aria-current={versionId === version.id ? 'page' : undefined} to={link + '/' + version.id}>Version {version.version_number}</Link>
        <span>{version.is_current ? 'Current approved' : version.status === 'draft' ? 'Draft' : 'Previous approved'}</span>
        {version.activated_at && <span>{new Intl.DateTimeFormat('en', { dateStyle: 'medium' }).format(new Date(version.activated_at))}</span>}
      </li>)}</ul>}
      {list.hasNextPage && <Button tone="secondary" disabled={list.isFetching} onClick={() => void list.fetchNextPage()}>Load older versions</Button>}
      {list.isSuccess && !list.isFetching && rows.length === 0 && !detail.data && <p>No saved versions yet.</p>}
    </section>
  </div>
}
