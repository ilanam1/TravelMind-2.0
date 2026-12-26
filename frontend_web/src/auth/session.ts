import { ApiError, request } from '../api/client'
import type { Account, AuthTokens, Credentials, SignupBody } from '../api/contracts'

type SessionEnd = 'signed-out' | 'sign-out-unconfirmed' | 'expired'
type SessionState = { kind: 'anonymous'; reason?: SessionEnd }
  | { kind: 'restoring' }
  | { kind: 'authenticated'; account: Account; epoch: number }
type Boundary = { id: number; controller: AbortController }
type SecretSession = { access: string; refresh: string; expiresAt: number }
type AuthOperation = 'sign-in' | 'register'
/** Tab-scoped storage (sessionStorage): survives reloads of this tab, is cleared when the tab closes. */
export type SessionStore = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>
const STORE_KEY = 'travelmind.session.v1'

function safely<T>(action: () => T): T | undefined {
  try { return action() } catch { return undefined }
}

function readTokens(response: AuthTokens): SecretSession {
  if (!response.access_token || !response.refresh_token || !Number.isFinite(response.expires_in) || response.expires_in <= 0) {
    throw new ApiError('invalid-response')
  }
  return { access: response.access_token, refresh: response.refresh_token, expiresAt: Date.now() + response.expires_in * 1_000 }
}

function waitFor<T>(task: Promise<T>, signal: AbortSignal): Promise<T> {
  signal.throwIfAborted()
  return new Promise((resolve, reject) => {
    const stop = () => reject(signal.reason)
    signal.addEventListener('abort', stop, { once: true })
    void task.then(resolve, reject).finally(() => signal.removeEventListener('abort', stop))
  })
}

/**
 * Only the REFRESH token is persisted, and only when a store is supplied (the app passes `sessionStorage`; tests pass none).
 * The access token, the password and the account are never stored. On start the refresh token is exchanged through the
 * existing `/auth/refresh` endpoint and the account is re-read from `/auth/me`; nothing stored is trusted as proof of identity.
 */
export function createSession(store?: SessionStore) {
  const saved = store ? safely(() => store.getItem(STORE_KEY)) : undefined
  const stored = typeof saved === 'string' && saved.length > 0 && saved.length < 4096 ? saved : undefined
  if (store && saved && !stored) safely(() => store.removeItem(STORE_KEY))
  let state: SessionState = stored ? { kind: 'restoring' } : { kind: 'anonymous' }
  let boundary: Boundary = { id: 0, controller: new AbortController() }
  const persist = (value: SecretSession | undefined) => {
    if (!store) return
    if (value) safely(() => store.setItem(STORE_KEY, value.refresh))
    else safely(() => store.removeItem(STORE_KEY))
  }
  let tokens: SecretSession | undefined
  let refreshing: Promise<SecretSession> | undefined
  const subscribers = new Set<() => void>()

  function publish(next: SessionState) {
    state = next
    subscribers.forEach(notify => notify())
  }

  function advance(reason?: SessionEnd): Boundary {
    boundary.controller.abort()
    boundary = { id: boundary.id + 1, controller: new AbortController() }
    tokens = undefined
    refreshing = undefined
    persist(undefined)
    publish({ kind: 'anonymous', reason })
    return boundary
  }

  async function restore(refreshToken: string) {
    const current = boundary
    const { signal } = current.controller
    try {
      const received = readTokens(await request('/auth/refresh', 'POST', { body: { refresh_token: refreshToken }, signal }))
      signal.throwIfAborted()
      const account = await request('/auth/me', 'GET', { token: received.access, signal })
      signal.throwIfAborted()
      if (typeof account.id !== 'string' || account.id.length === 0) throw new ApiError('invalid-response')
      tokens = received
      persist(received)
      publish({ kind: 'authenticated', account, epoch: current.id })
    } catch (error) {
      if (boundary !== current || signal.aborted) return   // a sign-in or sign-out took over; it owns the stored value
      // A definitive rejection (revoked, expired, malformed) discards the stored token. A temporary failure (network, 5xx)
      // keeps it, so a later reload can still recover, but this load ends at the sign-in page.
      const definitive = error instanceof ApiError && error.status !== undefined && error.status >= 400 && error.status < 500
        || error instanceof ApiError && error.kind === 'invalid-response'
      if (definitive) persist(undefined)
      publish({ kind: 'anonymous' })
    }
  }

  async function authenticate(action: AuthOperation, body: Credentials | SignupBody, caller?: AbortSignal) {
    const current = advance()
    const signal = caller ? AbortSignal.any([caller, current.controller.signal]) : current.controller.signal
    const response = action === 'register' ? await request('/auth/signup', 'POST', { body: body as SignupBody, signal }) : undefined
    signal.throwIfAborted()
    if (response?.confirmation_required) return 'confirmation-required'
    const candidate = action === 'register' ? response?.session : await request('/auth/login', 'POST', { body: body as Credentials, signal })
    if (!candidate) throw new ApiError('invalid-response')
    const received = readTokens(candidate)
    const account = await request('/auth/me', 'GET', { token: received.access, signal })
    signal.throwIfAborted()
    if (typeof account.id !== 'string' || account.id.length === 0) throw new ApiError('invalid-response')
    tokens = received
    persist(received)
    publish({ kind: 'authenticated', account, epoch: current.id })
    return 'authenticated'
  }

  function refresh(current: Boundary, past: SecretSession): Promise<SecretSession> {
    current.controller.signal.throwIfAborted()
    if (tokens && tokens !== past) return Promise.resolve(tokens)
    if (refreshing) return refreshing
    const job = (async () => {
      try {
        const response = await request('/auth/refresh', 'POST', {
          body: { refresh_token: past.refresh },
          signal: current.controller.signal,
        })
        current.controller.signal.throwIfAborted()
        const replacement = readTokens(response)
        tokens = replacement
        if (boundary === current) persist(replacement)
        return replacement
      } catch {
        if (boundary === current) advance('expired')
        throw new ApiError('session')
      }
    })()
    refreshing = job
    const clear = () => { if (refreshing === job) refreshing = undefined }
    void job.then(clear, clear)
    return job
  }

  async function owned<T>(
    operation: (access: string, signal: AbortSignal) => Promise<T>,
    caller?: AbortSignal,
    mode: 'read' | 'write' = 'read',
  ): Promise<T> {
    if (!tokens || state.kind !== 'authenticated') throw new ApiError('session')
    const current = boundary
    const signal = caller ? AbortSignal.any([caller, current.controller.signal]) : current.controller.signal
    signal.throwIfAborted()
    const didRefresh = tokens.expiresAt <= Date.now() + 30_000
    const used = didRefresh ? await waitFor(refresh(current, tokens), signal) : tokens
    async function send(access: string) {
      signal.throwIfAborted()
      const value = await operation(access, signal)
      signal.throwIfAborted()
      return value
    }

    try {
      return await send(used.access)
    } catch (error) {
      signal.throwIfAborted()
      if (!(error instanceof ApiError) || error.status !== 401) throw error
      if (didRefresh) {
        if (tokens === used) advance('expired')
        throw new ApiError('session')
      }
      const renewed = await waitFor(refresh(current, used), signal)
      if (mode === 'write') throw new ApiError('http', 401, 'auth_retry_required')
      try {
        return await send(renewed.access)
      } catch (retryError) {
        signal.throwIfAborted()
        if (retryError instanceof ApiError && retryError.status === 401 && tokens === renewed) advance('expired')
        throw retryError
      }
    }
  }

  async function logout() {
    const access = tokens?.access
    const ended = advance('signed-out')
    if (!access) return
    try {
      await request('/auth/logout', 'POST', { token: access })
    } catch {
      if (boundary === ended) publish({ kind: 'anonymous', reason: 'sign-out-unconfirmed' })
    }
  }

  if (stored) void restore(stored)

  return {
    authenticate, owned, logout,
    /** Replace the displayed account (same session) after a confirmed profile change. */
    updateAccount: (account: Account) => {
      if (state.kind === 'authenticated' && state.account.id === account.id) publish({ ...state, account })
    },
    snapshot: () => state,
    subscribe: (notify: () => void) => {
      subscribers.add(notify)
      return () => { subscribers.delete(notify) }
    },
  }
}

export type Session = ReturnType<typeof createSession>
