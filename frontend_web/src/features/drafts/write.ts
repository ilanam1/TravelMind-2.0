
import { useQueryClient } from '@tanstack/react-query'
import { ApiError, isUncertainWrite, request } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount, useSession } from '../../auth/context'
import { useCatalog } from '../catalog/context'
import { catalogKeys } from '../catalog/model'
import { calendarDate, uuid } from '../planning/contracts'
import { useTripWork } from '../planning/session'
import type { DraftCommand, DraftWrite } from '../planning/session'
import { versionKeys } from '../planning/versions-data'

export function validDraftDate(trip: Pick<Trip, 'status' | 'start_date' | 'end_date'>, date: string) {
  return trip.status === 'draft' && !!trip.start_date && !!trip.end_date &&
    calendarDate(date) && date >= trip.start_date && date <= trip.end_date
}

export function useDraftWrite(trip: Trip) {
  const session = useSession()
  const cache = useQueryClient()
  const { account, epoch } = useAccount()
  const { rememberSelection } = useCatalog()
  const { work, update, lock } = useTripWork(trip.id)
  const state = work.draftWrite
  const draftItems = catalogKeys(account.id, epoch).items(trip.id)
  const versionList = [...versionKeys(account.id, epoch, trip.id), 'list'] as const

  async function submit(command: DraftCommand, retry = false) {
    if (!validDraftDate(trip, command.date) || !command.poi || state?.kind === 'pending'
      || (state?.kind === 'uncertain' && (!retry || state.command !== command))) return
    const unlock = lock('draft-write')
    if (!unlock) return
    const store = (value: DraftWrite) => update(previous => ({ ...previous, draftWrite: value }))
    store({ kind: 'pending', command })
    let draft = command.draft ?? work.draftDays?.[command.date]
    let initialized = false
    try {
      const verified = await session.owned(async (token, signal) => {
        const options = { token, signal }
        const parameters = { tripId: trip.id }
        if (!draft) {
          initialized = true
          draft = await request('/trips/{trip_id}/itinerary/draft', 'POST', {
            ...options, body: { trip_date: command.date },
          }, parameters)
          if (draft.trip_id !== trip.id || draft.trip_date !== command.date || !uuid(draft.day_id) || !uuid(draft.version_id)) {
            draft = undefined
            throw new ApiError('invalid-response')
          }
        }
        const item = await request('/trips/{trip_id}/itinerary/selections', 'POST', {
          ...options, body: { poi_id: command.poi, day_id: draft.day_id, version_id: draft.version_id },
        }, parameters)
        if (item.trip_id !== trip.id || item.day_id !== draft.day_id || item.version_id !== draft.version_id)
          throw new ApiError('invalid-response')
        return { draft, item }
      }, undefined, 'write')
      rememberSelection(trip.id, { ...verified, catalogId: command.poi, name: command.name, destinationId: command.destinationId })
      update(previous => ({ ...previous, draftDays: { ...previous.draftDays, [command.date]: verified.draft },
        draftWrite: { kind: 'saved', command } }))
    } catch (error) {
      const uncertain = isUncertainWrite(error)
      update(previous => {
        const draftDays = { ...previous.draftDays }
        if (!uncertain) delete draftDays[command.date]
        const recovery = uncertain ? { ...command, draft } : command
        return { ...previous, draftDays, draftWrite: { kind: uncertain ? 'uncertain' : 'failed', command: recovery, error } }
      })
    } finally {
      if (initialized) void cache.invalidateQueries({ queryKey: versionList, exact: true, refetchType: 'none' })
      if (draft) void cache.invalidateQueries({
        queryKey: [...versionKeys(account.id, epoch, trip.id), 'detail', draft.version_id], exact: true,
      })
      void cache.invalidateQueries({ queryKey: draftItems, exact: true })
      void cache.invalidateQueries({ queryKey: catalogKeys(account.id, epoch).draftLayout(trip.id), exact: true })
      unlock()
    }
  }
  return {
    date: work.draftDate ?? trip.start_date ?? '', state, submit,
    selectDate: (date: string) => update(previous => ({ ...previous, draftDate: date })),
    retry: () => { if (state?.kind === 'uncertain') void submit(state.command, true) },
    dismiss: () => update(previous => previous.draftWrite?.kind === 'uncertain'
      ? { ...previous, draftWrite: undefined } : previous),
  }
}
