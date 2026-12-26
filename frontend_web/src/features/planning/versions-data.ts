
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import type { InfiniteData, QueryClient } from '@tanstack/react-query'
import { request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { catalogKeys } from '../catalog/model'
import { verifySaved, verifyVersion, versionPath } from './contracts'
import type { SavedVersion, VersionSummary } from './contracts'
import { useTripWork } from './session'

const pageSize = 20
const versionStaleMs = 15_000
export const versionKeys = (account: string, epoch: number, trip: string) => ['private', account, epoch, 'versions', trip] as const
const listKey = (account: string, epoch: number, trip: string) => [...versionKeys(account, epoch, trip), 'list'] as const

export function freshCompleteVersions(client: QueryClient, account: string, epoch: number, trip: string) {
  const state = client.getQueryState<InfiniteData<VersionSummary[]>>(listKey(account, epoch, trip))
  const pages = state?.data?.pages
  return state && state.status === 'success' && !state.isInvalidated && state.fetchStatus === 'idle'
    && Date.now() - state.dataUpdatedAt < versionStaleMs && pages?.length && pages.at(-1)!.length < pageSize
    ? pages.flat() : undefined
}

export function useVersions(trip: string) {
  const { account, epoch } = useAccount()
  const session = useSession()
  return useInfiniteQuery({
    queryKey: listKey(account.id, epoch, trip), initialPageParam: 0, retry: retryRead, staleTime: versionStaleMs,
    queryFn: ({ pageParam, signal }) => session.owned(async (token, active) => {
      const result = await request('/trips/{trip_id}/itinerary/versions', 'GET', {
        token, signal: active, query: new URLSearchParams({ limit: String(pageSize), offset: String(pageParam) }),
      }, { tripId: trip })
      return result.results.map(row => verifyVersion(row, trip))
    }, signal),
    getNextPageParam: (last, _pages, offset) => last.length === pageSize ? offset + pageSize : undefined,
  })
}

export function useSavedVersion(trip: string, id?: string) {
  const { account, epoch } = useAccount()
  const session = useSession()
  return useQuery({
    queryKey: [...versionKeys(account.id, epoch, trip), 'detail', id], enabled: !!id, retry: retryRead, staleTime: 20_000,
    queryFn: ({ signal }) => session.owned(async (token, active) => {
      const data = await request(versionPath, 'GET', { token, signal: active }, { tripId: trip, versionId: id! })
      return verifySaved(data, trip, id)
    }, signal),
  })
}

export function useAfterApproval(trip: string) {
  const { account, epoch } = useAccount()
  const client = useQueryClient()
  const { update } = useTripWork(trip)
  return async (saved: SavedVersion) => {
    const versionKey = versionKeys(account.id, epoch, trip)
    const receiptKey = [...versionKey, 'detail', saved.id]
    await client.cancelQueries({ queryKey: versionKey })
    client.setQueryData(receiptKey, saved)
    void client.invalidateQueries({ queryKey: versionKey, refetchType: 'none',
      predicate: query => query.queryKey[versionKey.length + 1] !== saved.id })
    void client.invalidateQueries({ queryKey: catalogKeys(account.id, epoch).items(trip), refetchType: 'none' })
    update(previous => ({ ...previous, draftDays: undefined }))
  }
}
