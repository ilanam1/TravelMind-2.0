import { delay, http, HttpResponse } from 'msw'
import { describe, expect, it, vi } from 'vitest'
import { api, credentials, draft, reject, tokens } from '../test/fixtures'
import { server } from '../test/setup'
import { ApiError, describeError, request, retryRead } from './client'

describe('local API client', () => {
  it('sends relative browser API paths, the exact JSON and an optional bearer', async () => {
    server.use(
      http.post(api + '/auth/login', async ({ request: incoming }) => {
        expect(incoming.headers.get('Authorization')).toBeNull()
        expect(await incoming.json()).toEqual(credentials)
        return HttpResponse.json(tokens)
      }),
      http.get(api + '/trips', ({ request: incoming }) => {
        expect(incoming.headers.get('Authorization')).toBe('Bearer access-fixture')
        expect(new URL(incoming.url).search).toBe('?limit=12&offset=0')
        return HttpResponse.json({ results: [draft] })
      }),
    )
    await expect(request('/auth/login', 'POST', { body: credentials })).resolves.toEqual(tokens)
    await expect(request('/trips', 'GET', {
      token: tokens.access_token, query: new URLSearchParams({ limit: '12', offset: '0' }),
    })).resolves.toEqual({ results: [draft] })
  })

  it('handles 204 without decoding a body', async () => {
    server.use(http.post(api + '/auth/logout', () => new HttpResponse(null, { status: 204 })))
    await expect(request('/auth/logout', 'POST', { token: tokens.access_token })).resolves.toBeUndefined()
  })

  it('exposes structured codes while keeping upstream text out of UI errors', async () => {
    server.use(http.post(api + '/auth/login', () => reject(401, 'invalid_credentials')))
    const error = await request('/auth/login', 'POST', { body: credentials }).catch((value: unknown) => value)
    expect(error).toMatchObject({ kind: 'http', status: 401, code: 'invalid_credentials' })
    expect(describeError(error)).toBe('That email and password did not match. Check them and try again.')
  })

  it('rejects malformed successful JSON without leaking its text', async () => {
    server.use(http.get(api + '/trips', () => new HttpResponse('invalid JSON')))
    await expect(request('/trips', 'GET', {})).rejects.toMatchObject({ kind: 'invalid-response' })
  })

  it('cancels a read when its caller leaves', async () => {
    server.use(http.get(api + '/trips', async () => { await delay(50); return HttpResponse.json({ results: [] }) }))
    const control = new AbortController()
    const response = request('/trips', 'GET', { signal: control.signal })
    control.abort()
    await expect(response).rejects.toHaveProperty('name', 'AbortError')
  })

  it('enforces a deadline and does not replay an uncertain write', async () => {
    const insert = vi.fn()
    server.use(http.post(api + '/trips', async () => {
      insert()
      await delay(120)
      return HttpResponse.json(draft, { status: 201 })
    }))
    await expect(request('/trips', 'POST', { body: { title: draft.title, travelers_count: 2 }, timeoutMs: 55 })).rejects.toMatchObject({ kind: 'timeout' })
    expect(insert).toHaveBeenCalledTimes(1)
  })

  it('uses a one-attempt retry policy only for transient reads', () => {
    expect(retryRead(0, new ApiError('http', 503))).toBe(true)
    expect(retryRead(0, new ApiError('timeout'))).toBe(true)
    expect(retryRead(1, new ApiError('network'))).toBe(false)
    expect(retryRead(0, new ApiError('http', 404))).toBe(false)
    expect(retryRead(0, new ApiError('http', 401))).toBe(false)
  })
})
