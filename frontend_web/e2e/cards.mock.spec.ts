// Stage 6.23F-R1: real-browser verification of saved read-only cards with MOCKED API responses (no backend, no provider, no network).
// The real database persistence is covered by tests/test_local_supabase_evidence_cards.py.
import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import { alice, draft } from '../src/test/planning-fixtures'

const tripPath = '/trips/' + draft.id
const thread = '0a1b2c3d-1111-4222-8333-444455556666'
const stamp = '2026-12-21T10:00:00Z'
const r = (n: number) => '00000000-0000-4000-8000-00000000000' + n
const fact = (extra = {}) => ({ field: 'opening_hours', status: 'verified', summary: '09:00-17:00 | closed 25 December',
  source_urls: ['https://www.sainte-chapelle.fr/en/visite'], retrieved_at: '2026-12-05T09:36:00Z', valid_until: '2026-12-12T09:36:00Z',
  method: 'semantic', source_kind: 'operator', ...extra })
const card = (extra = {}) => ({ tool: 'get_attraction_details', status: 'ok', name: 'Sainte-Chapelle', enrichment: 'cached', limit_scope: null,
  facts: [fact()], choices: [], unverified_note: null, ...extra })
const search = { tool: 'search_trip_pois', status: 'ok', destination: 'Paris', items: [{ poi_id: 'p', name: 'Should not appear', category: 'museum', distance_km: 1 }] }

let seq = 0
const message = (role: string, content: string, request: string, metadata = {}) => ({ id: crypto.randomUUID(), seq: ++seq, role, content,
  created_at: stamp, metadata: { request_id: request, ...(role === 'assistant' ? { outcome: 'answered' } : {}), ...metadata } })

function seeded() {
  seq = 0
  return [
    message('user', 'Hello', r(1)), message('assistant', 'Hi, how can I help?', r(1), { language: 'en' }),                         // legacy
    message('user', 'מה שעות הפתיחה של הסנט-שאפל?', r(2)),
    message('assistant', 'פתוח 09:00–17:00 לפי מידע שנשמר.', r(2), { language: 'he', evidence: [card()] }),
    message('user', 'Find museums', r(3)),
    message('assistant', 'Here are some museums.', r(3), { language: 'en', evidence: [search, { tool: 'preview_trip_changes', status: 'ok' }] }),  // never restored
    message('user', 'Tell me about the harbour', r(4)),
    message('assistant', 'No saved card here.', r(4), { language: 'en', evidence: 'garbage' }),
  ]
}

async function signIn(page: Page) {
  await page.getByLabel('Email address').fill(alice.email!)
  await page.getByLabel('Password', { exact: true }).fill('fixture-only')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
}

test('saved cards render as read-only snapshots after load and reload; unsafe and legacy messages stay clean', async ({ page }) => {
  test.setTimeout(60_000)
  const messages = seeded()
  let chats = 0
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/auth/login')) return route.fulfill({ json: { access_token: 'mock-only', refresh_token: 'mock-only', expires_in: 3600 } })
    if (path.endsWith('/auth/me')) return route.fulfill({ json: alice })
    if (path === '/api' + tripPath) return route.fulfill({ json: draft })
    if (path.endsWith('/agents/status')) return route.fulfill({ json: { status: 'available' } })
    if (path.endsWith('/agents/threads')) return route.fulfill({ json: { items: [{ id: thread, title: 'Paris', status: 'active',
      created_at: stamp, updated_at: stamp }] } })
    if (path.endsWith('/agents/threads/' + thread + '/messages')) return route.fulfill({ json: { items: messages, next_before_seq: null } })
    if (path.endsWith('/agents/chat')) { chats += 1 }
    return route.fulfill({ json: {} })
  })
  await page.goto(tripPath + '/assistant')
  await signIn(page)
  const saved = page.locator('.chat-response', { hasText: 'פתוח 09:00–17:00' })
  await expect(saved.getByRole('heading', { name: 'Visitor information' })).toBeVisible()
  await expect(saved.getByRole('note')).toContainText('עותק שמור של המידע שהוצג עם תשובה זו')
  await expect(saved.getByRole('heading', { name: 'Sainte-Chapelle' })).toBeVisible()
  await expect(saved.getByText(/expired: was due for re-checking on|פג תוקף/)).toBeVisible()
  await expect(saved.getByRole('button')).toHaveCount(0)                       // strictly read-only: no actions
  // actionable cards and malformed payloads are never shown, and legacy messages keep no card
  await expect(page.getByText('Should not appear')).toHaveCount(0)
  for (const text of ['Hi, how can I help?', 'Here are some museums.', 'No saved card here.']) {
    await expect(page.locator('.chat-response', { hasText: text }).locator('section.evidence-section')).toHaveCount(0)
  }
  await expect(page.locator('section.evidence-snapshot')).toHaveCount(1)
  // a reload keeps the identical card and sends nothing to the assistant
  await page.reload()
  await signIn(page)
  await expect(page.locator('section.evidence-snapshot')).toHaveCount(1)
  await expect(page.locator('.chat-response', { hasText: 'פתוח 09:00–17:00' }).getByRole('note')).toBeVisible()
  expect(chats).toBe(0)
})
