import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { catalogKeys } from './model'
import type { Schema } from './model'

const path = '/trips/{trip_id}/discovery' as const
const limitNotices = {
  discovery: 'Today’s sourced search limit has been reached. Nearby attractions and saved results are still available.',
  global: 'Sourced search is paused for today because the shared research budget is used up. Nearby attractions are still available.',
  user: 'You have reached your daily limit for sourced search. Nearby attractions are still available.',
} as const
export const discoveryKeys = (account: string, epoch: number, trip?: string) =>
  trip ? ['private', account, epoch, 'discovery-evidence', trip] as const
    : ['private', account, epoch, 'discovery-evidence'] as const

export function useDiscovery(trip: string) {
  const cache = useQueryClient()
  const session = useSession()
  const { account, epoch } = useAccount()
  const key = discoveryKeys(account.id, epoch, trip)
  const status = useQuery<Schema['DiscoveryStatus']>({
    queryKey: key, retry: retryRead, staleTime: 60_000,
    refetchInterval: query => query.state.data?.enabled ? 120_000 : false,
    queryFn: ({ signal }) => session.owned((token, active) =>
      request(path, 'GET', { token, signal: active }, { tripId: trip }), signal),
  })
  const attempted = useRef<string | null>(null)
  const refresh = useMutation({
    mutationFn: () => session.owned((token, signal) =>
      request(path, 'POST', { token, signal, timeoutMs: 45_000 }, { tripId: trip }), undefined, 'write'),
    onSuccess: response => {
      if (response.status === 'available' || response.status === 'reused') {
        void cache.invalidateQueries({ queryKey: catalogKeys(account.id, epoch).ranking(trip) })
      }
      if (response.status !== 'busy') void cache.invalidateQueries({ queryKey: key, exact: true })
    },
  })
  const { mutate } = refresh
  const context = status.data?.context
  useEffect(() => {
    if (!context) attempted.current = null
    if (status.data?.enabled && status.data.auto_refresh !== false && context && attempted.current !== context) {
      attempted.current = context
      mutate()
    }
  }, [context, mutate, status.data?.enabled, status.data?.auto_refresh])
  return { status, refresh }
}

export function DiscoveryRefresh({ discovery }: { discovery: ReturnType<typeof useDiscovery> }) {
  const { status, refresh } = discovery
  if (status.data?.provider_state === 'provider_unconfigured') {
    return <p className="subtle">Live discovery needs server configuration.</p>
  }
  if (!status.data?.enabled) return null
  const latest = refresh.data?.status
  return <div className="feature-actions">
    <Button tone="secondary" disabled={refresh.isPending} onClick={() => refresh.mutate()}>
      {refresh.isPending ? <Busy>Checking travel sources</Busy> : 'Refresh sourced attractions'}
    </Button>
    {(refresh.isError || latest === 'unavailable' || latest === 'disabled') &&
      <Notice kind="info">Sourced search is unavailable right now. Nearby attractions are still available.</Notice>}
    {latest === 'limit_reached' && <Notice kind="info">{limitNotices[refresh.data?.limit_scope ?? 'discovery']}</Notice>}
    {latest === 'busy' && <span role="status">Another sourced search is in progress.</span>}
    {latest === 'available' && <span role="status">{refresh.data?.validated_count
      ? 'Sourced attractions refreshed.' : 'No additional attractions met the verification checks.'}</span>}
    {latest === 'reused' && <span role="status">Showing recently verified results.</span>}
  </div>
}

export function AttractionEvidence({ evidence }: { evidence: Schema['DiscoveryEvidence'] }) {
  return <details className="reason">
    <summary>Source · {evidence.source_name}</summary>
    <p>{evidence.source_summary}</p>
    {evidence.prominence === 'multilingual_reference' && <p>Referenced across multiple language editions of Wikipedia.</p>}
    {evidence.address && <p>{evidence.address}</p>}
    {evidence.popularity_quote && <blockquote>{evidence.popularity_quote}</blockquote>}
    <p>Retrieved {new Date(evidence.retrieved_at).toLocaleDateString('en')}.</p>
    <a href={evidence.source_url} target="_blank" rel="noopener noreferrer">Open source</a>
  </details>
}
