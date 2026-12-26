import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { ApiError, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import type { Schema } from '../catalog/model'

export type Thread = Schema['ThreadSummary']
export type StoredMessage = Schema['StoredMessage']
const pageSize = 40

const valid = (message: StoredMessage) => typeof message.id === 'string' && typeof message.seq === 'number'
  && (message.role === 'user' || message.role === 'assistant') && typeof message.content === 'string'
const checked = <T,>(ok: boolean, value: T): T => { if (!ok) throw new ApiError('invalid-response'); return value }

export function useThreads(trip: string) {
  const { account, epoch } = useAccount()
  const session = useSession()
  return useQuery({
    queryKey: ['private', account.id, epoch, 'assistant-threads', trip], staleTime: 15_000, retry: retryRead,
    queryFn: async ({ signal }) => {
      const page = await session.owned((token, active) => request('/trips/{trip_id}/agents/threads', 'GET', {
        token, signal: active, query: new URLSearchParams({ limit: '30' }),
      }, { tripId: trip }), signal)
      return checked(Array.isArray(page.items) && page.items.every(item => typeof item.id === 'string' && typeof item.title === 'string'), page.items)
    },
  })
}

export function useMessages(trip: string, thread: string | null) {
  const { account, epoch } = useAccount()
  const session = useSession()
  const query = useInfiniteQuery({
    queryKey: ['private', account.id, epoch, 'assistant-messages', trip, thread], enabled: thread !== null, staleTime: 5_000,
    retry: retryRead, initialPageParam: undefined as number | undefined,
    queryFn: async ({ signal, pageParam }) => {
      const params = new URLSearchParams({ limit: String(pageSize) })
      if (pageParam !== undefined) params.set('before_seq', String(pageParam))
      const page = await session.owned((token, active) => request('/trips/{trip_id}/agents/threads/{thread_id}/messages', 'GET', {
        token, signal: active, query: params,
      }, { tripId: trip, threadId: thread! }), signal)
      return checked(Array.isArray(page.items) && page.items.every(valid), page)
    },
    getNextPageParam: page => page.next_before_seq ?? undefined,
  })
  // Pages arrive newest first; each page is chronological. Present oldest to newest.
  const messages = [...(query.data?.pages ?? [])].reverse().flatMap(page => page.items)
  return { query, messages }
}
