import { delay, http, HttpResponse } from 'msw'
import { expect, it, vi } from 'vitest'
import { request } from '../api/client'
import { alice, api, bob, credentials, reject, tokens, wireAuth } from '../test/fixtures'
import { server } from '../test/setup'
import { createSession } from './session'

it('verifies identity on login and does not expose tokens in subscribable state', async () => {
  wireAuth()
  const service = createSession()
  await expect(service.authenticate('sign-in', credentials)).resolves.toBe('authenticated')
  expect(service.snapshot()).toEqual({ kind: 'authenticated', account: alice, epoch: 1 })
  expect(JSON.stringify(service.snapshot())).not.toContain(tokens.access_token)
})

it('surfaces denied credentials and confirmation-required registration', async () => {
  wireAuth()
  server.use(http.post(api + '/auth/signup', () => HttpResponse.json({ confirmation_required: true, session: null })))
  const service = createSession()
  await expect(service.authenticate('sign-in', { ...credentials, password: 'wrong' })).rejects.toHaveProperty('code', 'invalid_credentials')
  await expect(service.authenticate('register', credentials)).resolves.toBe('confirmation-required')
  expect(service.snapshot().kind).toBe('anonymous')
})

it('shares one refresh after concurrent 401 responses and rotates both tokens', async () => {
  wireAuth()
  const rotations: string[] = []
  let currentAccess = ''
  server.use(
    http.get(api + '/trips', ({ request: incoming }) => currentAccess && incoming.headers.get('Authorization') === 'Bearer ' + currentAccess
      ? HttpResponse.json({ results: [] }) : reject(401, 'invalid_session')),
    http.post(api + '/auth/refresh', async ({ request: incoming }) => {
      const body = await incoming.json() as { refresh_token: string }
      rotations.push(body.refresh_token)
      await delay(15)
      currentAccess = 'renewed-access-' + rotations.length
      return HttpResponse.json({ access_token: currentAccess, refresh_token: 'renewed-refresh-' + rotations.length, expires_in: 3600 })
    }),
  )
  const service = createSession()
  await service.authenticate('sign-in', credentials)
  const read = () => service.owned((token, signal) => request('/trips', 'GET', { token, signal }))
  await expect(Promise.all([read(), read()])).resolves.toEqual([{ results: [] }, { results: [] }])
  expect(rotations).toEqual(['refresh-fixture'])
  currentAccess = 'server-revoked-access'
  await expect(read()).resolves.toEqual({ results: [] })
  expect(rotations).toEqual(['refresh-fixture', 'renewed-refresh-1'])
})

it('renews before sending an operation when the token is near expiry', async () => {
  wireAuth()
  server.use(
    http.post(api + '/auth/login', () => HttpResponse.json({ ...tokens, expires_in: 1 })),
    http.post(api + '/auth/refresh', () => HttpResponse.json({ ...tokens, access_token: 'renewed-access' })),
    http.get(api + '/trips', ({ request: incoming }) => incoming.headers.get('Authorization') === 'Bearer renewed-access'
      ? HttpResponse.json({ results: [] }) : reject(401, 'invalid_session')),
  )
  const service = createSession()
  await service.authenticate('sign-in', credentials)
  await expect(service.owned((token, signal) => request('/trips', 'GET', { token, signal }))).resolves.toEqual({ results: [] })
})

it.each([false, true])('ends an invalid session without a refresh loop (retry denied: %s)', async retryDenied => {
  wireAuth()
  const refreshes = vi.fn()
  server.use(
    http.get(api + '/trips', () => reject(401, 'invalid_session')),
    http.post(api + '/auth/refresh', () => {
      refreshes()
      return retryDenied ? HttpResponse.json({ ...tokens, access_token: 'rejected-new-token' }) : reject(401, 'invalid_session')
    }),
  )
  const service = createSession()
  await service.authenticate('sign-in', credentials)
  await expect(service.owned((token, signal) => request('/trips', 'GET', { token, signal }))).rejects.toBeDefined()
  expect(refreshes).toHaveBeenCalledTimes(1)
  expect(service.snapshot()).toEqual({ kind: 'anonymous', reason: 'expired' })
})

it('does not replay even a denied write after refreshing', async () => {
  wireAuth()
  const writes = vi.fn()
  server.use(
    http.post(api + '/trips', () => { writes(); return reject(401, 'invalid_session') }),
    http.post(api + '/auth/refresh', () => HttpResponse.json({ ...tokens, access_token: 'renewed-access' })),
  )
  const service = createSession()
  await service.authenticate('sign-in', credentials)
  await expect(service.owned((token, signal) => request('/trips', 'POST', { token, signal, body: { title: 'Write', travelers_count: 1 } }),
    undefined, 'write')).rejects.toHaveProperty('code', 'auth_retry_required')
  expect(writes).toHaveBeenCalledTimes(1)
  expect(service.snapshot().kind).toBe('authenticated')
})

it('rejects a response from the old session even when its transport ignores cancellation', async () => {
  wireAuth()
  const service = createSession()
  await service.authenticate('sign-in', credentials)
  let finish!: (value: string) => void
  const pending = service.owned(() => new Promise<string>(resolve => { finish = resolve }))
  const late = expect(pending).rejects.toHaveProperty('name', 'AbortError')
  await service.logout()
  expect(service.snapshot()).toEqual({ kind: 'anonymous', reason: 'signed-out' })
  await service.authenticate('sign-in', { ...credentials, email: bob.email! })
  finish('old private result')
  await late
  expect(service.snapshot()).toMatchObject({ kind: 'authenticated', account: bob, epoch: 3 })
})

it('keeps local logout effective if remote revocation fails', async () => {
  wireAuth()
  server.use(http.post(api + '/auth/logout', () => reject(503, 'auth_unavailable')))
  const service = createSession()
  await service.authenticate('sign-in', credentials)
  await service.logout()
  expect(service.snapshot()).toEqual({ kind: 'anonymous', reason: 'sign-out-unconfirmed' })
})
