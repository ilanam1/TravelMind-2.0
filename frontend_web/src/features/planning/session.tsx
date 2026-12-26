
import { createContext, useContext, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { AgentTurn, Approval, Proposal, SavedVersion } from './contracts'
import type { Schema } from '../catalog/model'

export type ApprovalAttempt = {
  body: Readonly<Approval>
  status: 'pending' | 'uncertain' | 'failed' | 'saved'
  error?: unknown
  version?: SavedVersion
  replayed?: boolean
}
export type Turn = {
  id: number; prompt: string; requestId: string; thread: string | null; reply?: AgentTurn; error?: unknown
}
export type PreferenceAttempt = { status: 'pending' | 'saved' | 'failed'; error?: unknown }
export type DraftCommand = { poi: string; name: string; date: string; destinationId?: string; draft?: Schema['DraftItinerary'] }
export type DraftWrite = { kind: 'pending' | 'uncertain' | 'failed' | 'saved'; command: DraftCommand; error?: unknown }
type Work = {
  proposal?: Proposal; planning?: boolean; planningError?: unknown
  approvals?: Record<string, ApprovalAttempt>; turns?: Turn[]; chatPending?: boolean
  preferences?: Record<string, PreferenceAttempt>
  draftDate?: string; draftWrite?: DraftWrite; draftDays?: Record<string, Schema['DraftItinerary']>
}
const EMPTY: Work = {}
const Workspace = createContext<{
  state: Record<string, Work>; update: (trip: string, change: (previous: Work) => Work) => void
  lock: (key: string) => (() => void) | undefined
} | null>(null)

export function PlanningSession({ children }: { children: ReactNode }) {
  const [state, setState] = useState<Record<string, Work>>({})
  const locks = useRef(new Set<string>())
  return <Workspace.Provider value={{
    state,
    update: (trip, change) => setState(previous => ({ ...previous, [trip]: change(previous[trip] ?? EMPTY) })),
    lock: key => {
      if (locks.current.has(key)) return
      locks.current.add(key)
      return () => { locks.current.delete(key) }
    },
  }}>{children}</Workspace.Provider>
}

export function useTripWork(trip: string) {
  const workspace = useContext(Workspace)
  if (!workspace) throw new Error('Planning session missing')
  return {
    work: workspace.state[trip] ?? EMPTY,
    update: (change: (previous: Work) => Work) => workspace.update(trip, change),
    lock: (operation: string) => workspace.lock(trip + ':' + operation),
    lockAccount: (operation: string) => workspace.lock('account:' + operation),
  }
}
