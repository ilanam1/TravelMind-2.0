import { http, HttpResponse } from 'msw'
import type { Account, Trip } from '../api/contracts'
import { server } from './setup'

export const api = 'http://127.0.0.1:5173/api'
export const alice: Account = { id: '02ef7796-6791-4817-ad7c-c6fe06dd3659', email: 'alice@example.test', display_name: 'Alice Quinn', preferred_language: 'en' }
export const bob: Account = { id: '8ca85c75-551c-4a0a-b3d0-bdf7523ff51c', email: 'bob@example.test', display_name: 'Bob Lee', preferred_language: null }
export const draft: Trip = {
  id: 'f99249c9-a191-413b-97ab-9cfbfa58d5ee',
  user_id: alice.id, title: 'Coast and countryside', status: 'draft',
  start_date: '2026-12-19', end_date: '2026-12-23', travelers_count: 2,
  created_at: '2026-12-17T11:00:00Z', updated_at: '2026-12-17T11:00:00Z',
}
export const credentials = { email: 'alice@example.test', password: 'example-passphrase' }
export const tokens = { access_token: 'access-fixture', refresh_token: 'refresh-fixture', expires_in: 3600 }
export const reject = (status: number, code: string) => HttpResponse.json({
  error: { code, message: 'Private upstream detail that must stay hidden.' },
}, { status })

export function wireAuth() {
  server.use(
    http.post(api + '/auth/login', async ({ request }) => {
      const body = await request.json() as { email: string; password: string }
      if (body.password !== credentials.password) return reject(401, 'invalid_credentials')
      return HttpResponse.json(body.email === bob.email ? { ...tokens, access_token: 'access-bob' } : tokens)
    }),
    http.get(api + '/auth/me', ({ request }) => {
      const auth = request.headers.get('Authorization')
      if (auth === 'Bearer access-bob') return HttpResponse.json(bob)
      return auth === 'Bearer access-fixture' ? HttpResponse.json(alice) : reject(401, 'invalid_session')
    }),
    http.post(api + '/auth/logout', ({ request }) => request.headers.has('Authorization')
      ? new HttpResponse(null, { status: 204 }) : reject(401, 'invalid_session')),
  )
}

