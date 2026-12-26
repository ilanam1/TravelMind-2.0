import { useQuery } from '@tanstack/react-query'
import { ApiError, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { catalogKeys } from '../catalog/model'

export const draftPath = '/trips/{trip_id}/itinerary/draft' as const

export function useDraftLayout(trip: string, enabled = true) {
  const session = useSession()
  const { account, epoch } = useAccount()
  return useQuery({
    queryKey: catalogKeys(account.id, epoch).draftLayout(trip), enabled, retry: retryRead, staleTime: 15_000,
    queryFn: ({ signal }) => session.owned(async (token, active) => {
      const result = await request(draftPath, 'GET', { token, signal: active }, { tripId: trip })
      if (!Array.isArray(result.items) || result.items.some(row => row.trip_id !== trip || row.version_id !== result.version_id))
        throw new ApiError('invalid-response')
      return result
    }, signal),
  })
}
