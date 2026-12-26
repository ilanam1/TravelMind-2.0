import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../app/routes'
import { request } from '../api/client'
import { alice, api, credentials, draft, reject, tokens, wireAuth } from '../test/fixtures'
import { server } from '../test/setup'
import { SessionProvider } from './context'
import { createSession } from './session'
import type { SessionStore } from './session'

const KEY = 'travelmind.session.v1'
function memoryStore(initial?: string): SessionStore & { value: () => string | null; raw: () => Record<string, string> } {
  const data = new Map<string, string>(initial === undefined ? [] : [[KEY, initial]])
  return {
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => { data.set(key, value) },
    removeItem: key => { data.delete(key) },
    value: () => data.get(KEY) ?? null,
    raw: () => Object.fromEntries(data),
  }
}
const refreshOk = (calls?: string[]) => http.post(api + '/auth/refresh', async ({ request }) => {
  const body = await request.json() as { refresh_token: string }
  calls?.push(body.refresh_token)
  return body.refresh_token === 'refresh-fixture' || body.refresh_token === 'rotated-refresh'
    ? HttpResponse.json({ ...tokens, refresh_token: 'rotated-refresh' }) : reject(401, 'invalid_session')
})
const settle = (service: ReturnType<typeof createSession>) => waitFor(() => expect(service.snapshot().kind).not.toBe('restoring'))

describe('session persistence (tab scoped)', () => {
  it('stores only the refresh token after sign-in, never the access token, password or account', async () => {
    wireAuth()
    const store = memoryStore()
    const service = createSession(store)
    await service.authenticate('sign-in', credentials)
    expect(store.value()).toBe(tokens.refresh_token)
    const everything = JSON.stringify(store.raw())
    for (const secret of [tokens.access_token, credentials.password, alice.email!, alice.id]) expect(everything).not.toContain(secret)
  })

  it('stores nothing when no store is supplied', async () => {
    wireAuth()
    const spy = vi.spyOn(Storage.prototype, 'setItem')
    await createSession().authenticate('sign-in', credentials)
    expect(spy).not.toHaveBeenCalled()
    spy.mockRestore()
  })

  it('restores the authenticated account after a reload and rotates the stored token', async () => {
    wireAuth()
    const calls: string[] = []
    server.use(refreshOk(calls))
    const store = memoryStore(tokens.refresh_token)
    const service = createSession(store)
    expect(service.snapshot()).toEqual({ kind: 'restoring' })
    await settle(service)
    expect(service.snapshot()).toMatchObject({ kind: 'authenticated', account: alice })
    expect(calls).toEqual(['refresh-fixture'])
    expect(store.value()).toBe('rotated-refresh')
    await expect(service.owned(async access => access)).resolves.toBe(tokens.access_token)
  })

  it('discards a revoked or non-refreshable token and ends anonymous', async () => {
    wireAuth()
    server.use(refreshOk())
    const store = memoryStore('revoked-token')
    const service = createSession(store)
    await settle(service)
    expect(service.snapshot()).toEqual({ kind: 'anonymous' })
    expect(store.value()).toBeNull()
    await expect(service.owned(async access => access)).rejects.toHaveProperty('kind', 'session')
  })

  it('keeps the token after a temporary server failure but still shows sign-in for this load', async () => {
    wireAuth()
    server.use(http.post(api + '/auth/refresh', () => reject(503, 'auth_unavailable')))
    const store = memoryStore('refresh-fixture')
    const service = createSession(store)
    await settle(service)
    expect(service.snapshot()).toEqual({ kind: 'anonymous' })
    expect(store.value()).toBe('refresh-fixture')
  })

  it('refuses a restored identity that /auth/me does not confirm', async () => {
    wireAuth()
    server.use(refreshOk(), http.get(api + '/auth/me', () => reject(401, 'invalid_session')))
    const store = memoryStore('refresh-fixture')
    const service = createSession(store)
    await settle(service)
    expect(service.snapshot().kind).toBe('anonymous')
    expect(store.value()).toBeNull()
  })

  it('removes an expired refreshable session through the normal refresh and keeps the rotated token', async () => {
    wireAuth()
    server.use(
      http.post(api + '/auth/login', () => HttpResponse.json({ ...tokens, expires_in: 1 })),
      http.post(api + '/auth/refresh', () => HttpResponse.json({ ...tokens, access_token: 'access-fixture', refresh_token: 'refresh-2' })),
    )
    const store = memoryStore()
    const service = createSession(store)
    await service.authenticate('sign-in', credentials)
    await service.owned(async access => access)
    expect(store.value()).toBe('refresh-2')
  })

  it('clears the stored token on sign-out before the network call finishes, so a reload stays signed out', async () => {
    wireAuth()
    server.use(refreshOk(), http.post(api + '/auth/logout', () => reject(503, 'auth_unavailable')))
    const store = memoryStore()
    const service = createSession(store)
    await service.authenticate('sign-in', credentials)
    const done = service.logout()
    expect(store.value()).toBeNull()
    await done
    const reloaded = createSession(store)
    expect(reloaded.snapshot()).toEqual({ kind: 'anonymous' })
  })

  it('clears the stored token when the session expires during use', async () => {
    wireAuth()
    server.use(http.get(api + '/trips', () => reject(401, 'invalid_session')), http.post(api + '/auth/refresh', () => reject(401, 'invalid_session')))
    const store = memoryStore()
    const service = createSession(store)
    await service.authenticate('sign-in', credentials)
    await expect(service.owned((token, signal) => request('/trips', 'GET', { token, signal }))).rejects.toBeDefined()
    expect(service.snapshot()).toEqual({ kind: 'anonymous', reason: 'expired' })
    expect(store.value()).toBeNull()
  })

  it('lets a sign-in made during restoration win over the restoration', async () => {
    wireAuth()
    server.use(http.post(api + '/auth/refresh', async () => { await new Promise(done => setTimeout(done, 40)); return HttpResponse.json({ ...tokens, refresh_token: 'late-refresh' }) }))
    const store = memoryStore('refresh-fixture')
    const service = createSession(store)
    await service.authenticate('sign-in', credentials)
    await new Promise(done => setTimeout(done, 80))
    expect(store.value()).toBe(tokens.refresh_token)
    expect(service.snapshot()).toMatchObject({ kind: 'authenticated', epoch: 1 })
  })

  it('ignores an oversized stored value', () => {
    const store = memoryStore('x'.repeat(5000))
    expect(createSession(store).snapshot()).toEqual({ kind: 'anonymous' })
    expect(store.value()).toBeNull()
  })
})

describe('routes after a reload', () => {
  const trip = '/trips/' + draft.id + '/weather'

  async function load(route: string, store: SessionStore) {
    const service = createSession(store)
    const router = createMemoryRouter(routes, { initialEntries: [route] })
    render(<SessionProvider service={service}><RouterProvider router={router} /></SessionProvider>)
    return { service, router }
  }

  it('keeps the trip route, never shows the sign-in page and makes no paid-feature request', async () => {
    wireAuth()
    const requested: string[] = []
    server.use(refreshOk(),
      http.get(api + '/trips/' + draft.id, () => HttpResponse.json(draft)),
      http.get(api + '/memory', () => HttpResponse.json({ enabled: false, writable: false, revision: 'r', learned_interests: [], feedback: [] })),
    )
    server.events.on('request:start', ({ request }) => { requested.push(new URL(request.url).pathname) })
    const { router } = await load(trip, memoryStore('refresh-fixture'))
    expect((await screen.findAllByRole('link', { name: 'My trips' })).length).toBeGreaterThan(0)
    expect(screen.queryByRole('heading', { name: 'Sign in' })).toBeNull()
    expect(router.state.location.pathname).toBe(trip)
    expect(requested.some(path => path.endsWith('/auth/refresh'))).toBe(true)   // the listener really observes traffic
    const paid = requested.filter(path => /agents\/chat|embedding|discovery|attraction-intelligence|recommendations/.test(path))
    expect(paid).toEqual([])
    server.events.removeAllListeners()
  })

  it('shows a loading state, not the sign-in page, while the session is being restored', async () => {
    wireAuth()
    server.use(http.post(api + '/auth/refresh', async () => { await new Promise(done => setTimeout(done, 60)); return HttpResponse.json(tokens) }))
    const { router } = await load('/trips/' + draft.id + '/manual', memoryStore('refresh-fixture'))
    expect(screen.getByRole('status')).toHaveTextContent('Loading TravelMind')
    expect(screen.queryByRole('heading', { name: 'Sign in' })).toBeNull()
    expect(router.state.location.pathname).toBe('/trips/' + draft.id + '/manual')
  })

  it('redirects to sign-in, remembering the route, when nothing can be restored', async () => {
    wireAuth()
    server.use(refreshOk())
    const { router } = await load(trip, memoryStore('revoked-token'))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/sign-in')
    expect(router.state.location.state).toEqual({ returnTo: trip })
  })

  it('sends an unauthenticated visitor to sign-in without any private request', async () => {
    wireAuth()
    const private_ = vi.fn()
    server.use(http.get(api + '/trips*', () => { private_(); return reject(401, 'invalid_session') }))
    await load(trip, memoryStore())
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(private_).not.toHaveBeenCalled()
  })

  it('does not restore after an explicit sign-out followed by a reload', async () => {
    wireAuth()
    server.use(refreshOk())
    const store = memoryStore()
    const first = createSession(store)
    await first.authenticate('sign-in', credentials)
    await first.logout()
    const { router } = await load(trip, store)
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/sign-in')
    void userEvent
  })
})
