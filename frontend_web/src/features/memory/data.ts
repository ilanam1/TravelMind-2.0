
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiError, isConflict, isUncertainWrite, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { catalogKeys, rankingFilter } from '../catalog/model'
import type { Schema } from '../catalog/model'

type Memory = Schema['MemoryProfile']
type Action = { type: 'rating'; trip: string; poi: string; rating: number }
  | { type: 'settings'; enabled: boolean } | { type: 'reset' }
const writing = new WeakSet<object>()
const mutationKey = ['memory-write'] as const

export function useMemory(enabled = true) {
  const session = useSession()
  const { account, epoch } = useAccount()
  return useQuery({
    queryKey: catalogKeys(account.id, epoch).memory, enabled, staleTime: 20_000, retry: retryRead,
    queryFn: ({ signal }) => session.owned((token, active) => request('/memory', 'GET', { token, signal: active }), signal),
  })
}

export function useWriteMemory() {
  const session = useSession()
  const cache = useQueryClient()
  const { account, epoch } = useAccount()
  const queryKey = catalogKeys(account.id, epoch).memory
  const busy = useIsMutating({ mutationKey }) > 0
  const result = useMutation({
    mutationKey,
    mutationFn: ({ action, revision }: { action: Action; revision: string }) => session.owned((token, signal) => {
      const options = { token, signal }
      if (cache.getQueryData<Memory>(queryKey)?.revision !== revision)
        throw new ApiError('http', 409, 'memory_revision_conflict')
      switch (action.type) {
        case 'rating': return request('/trips/{trip_id}/memory/feedback', 'PUT', {
          ...options, body: { revision, poi_id: action.poi, rating: action.rating },
        }, { tripId: action.trip })
        case 'settings': return request('/memory/settings', 'PUT', { ...options, body: { revision, enabled: action.enabled } })
        case 'reset': return request('/memory/reset', 'POST', { ...options, body: { revision } })
      }
    }, undefined, 'write'),
    onSuccess: async data => {
      await cache.cancelQueries({ queryKey, exact: true })
      cache.setQueryData(queryKey, data)
      void cache.invalidateQueries(rankingFilter(account.id, epoch, undefined, true))
    },
    onError: async error => {
      if (isConflict(error) || isUncertainWrite(error)) {
        await cache.invalidateQueries({ queryKey, exact: true })
        if (isUncertainWrite(error)) void cache.invalidateQueries(rankingFilter(account.id, epoch, undefined, true))
      }
    },
    onSettled: () => writing.delete(cache),
  })
  return {
    ...result, busy,
    submit: (action: Action, profile: Memory) => {
      if (!profile.writable || writing.has(cache)) return
      writing.add(cache)
      result.mutate({ action, revision: profile.revision })
    },
  }
}
