import { createContext, useContext, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import type { Session } from './session'

const SessionContext = createContext<Session | null>(null)

export function SessionProvider({ service, children }: { service: Session; children: ReactNode }) {
  return <SessionContext.Provider value={service}>{children}</SessionContext.Provider>
}

export function useSession() {
  const session = useContext(SessionContext)
  if (!session) throw new Error('SessionProvider is required.')
  return session
}

export function useSessionState() {
  const service = useSession()
  return useSyncExternalStore(service.subscribe, service.snapshot, service.snapshot)
}

export function useAccount() {
  const state = useSessionState()
  if (state.kind !== 'authenticated') throw new Error('An authenticated route is required.')
  return state
}
