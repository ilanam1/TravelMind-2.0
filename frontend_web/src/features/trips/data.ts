import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { ApiError, request, retryRead } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount, useSession } from '../../auth/context'

const pageSize = 12
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
export function isTripId(value: string): boolean { return uuid.test(value) }
export function tripPath(id: string): string { return '/trips/' + encodeURIComponent(id) }

export function tripKeys(accountId: string, epoch: number) {
  const root = ['private', accountId, epoch, 'trips'] as const
  return { list: [...root, 'list'] as const, detail: (id: string) => [...root, 'detail', id.toLowerCase()] as const }
}

export function requireOwnedTrip(trip: Trip, ownerId: string, id?: string): Trip {
  if (typeof trip.id !== 'string' || trip.user_id !== ownerId
    || (id && trip.id.toLowerCase() !== id.toLowerCase())) {
    throw new ApiError('http', 404)
  }
  return trip
}

export function useTrips() {
  const session = useSession()
  const { account, epoch } = useAccount()
  return useInfiniteQuery({
    queryKey: tripKeys(account.id, epoch).list,
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => session.owned(async (token, active) => {
      const query = new URLSearchParams({ limit: String(pageSize), offset: String(pageParam) })
      const data = await request('/trips', 'GET', { token, signal: active, query })
      if (!Array.isArray(data.results)) throw new ApiError('invalid-response')
      return data.results.map(trip => requireOwnedTrip(trip, account.id))
    }, signal),
    getNextPageParam: (page, _pages, offset) => page.length === pageSize ? offset + pageSize : undefined,
    staleTime: 30_000,
    retry: retryRead,
  })
}

export function useTrip(id: string) {
  const session = useSession()
  const { account, epoch } = useAccount()
  return useQuery({
    queryKey: tripKeys(account.id, epoch).detail(id),
    enabled: isTripId(id),
    queryFn: ({ signal }) => session.owned(async (token, active) => {
      const trip = await request('/trips/{trip_id}', 'GET', { token, signal: active }, { tripId: id })
      return requireOwnedTrip(trip, account.id, id)
    }, signal),
    staleTime: 45_000,
    retry: retryRead,
  })
}
