// Stage 6.23D-R1: real-browser verification of the Sources panel with MOCKED API responses (no backend, no provider, no network).
// Distinct from persistence: the saved-message contract served here is what the real backend returns after reload; the real database
// persistence is covered by tests/test_local_supabase_knowledge_sources.py.
import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import { alice, draft } from '../src/test/planning-fixtures'

const tripPath = '/trips/' + draft.id
const thread = '0a1b2c3d-1111-4222-8333-444455556666'
const stamp = '2026-12-21T10:00:00Z'
const source = (extra = {}) => ({ ref: 'Pabcdef0123', refs: ['Pabcdef0123'], title: 'Rome', section: 'Understand > History',
  url: 'https://en.wikivoyage.org/wiki/Rome', revision: '4123', license: 'CC BY-SA 4.0', attribution: 'Wikivoyage contributors',
  kind: 'wikivoyage_snapshot', time_sensitivity: 'no_signal_detected', ...extra })
const knowledge = (status: string, sources: unknown[], extra = {}) => ({ evidence_status: status, retrieval_strategy: 'dense',
  retrieval_mode: 'dense', degraded: false, sources, snapshot_notice: true, currency: 'not_applicable', ...extra })

let seq = 0
const user = (content: string, request: string) => ({ id: crypto.randomUUID(), seq: ++seq, role: 'user', content, created_at: stamp,
  metadata: { request_id: request } })
const assistant = (content: string, request: string, metadata = {}) => ({ id: crypto.randomUUID(), seq: ++seq, role: 'assistant', content,
  created_at: stamp, metadata: { request_id: request, outcome: 'answered', ...metadata } })

function seeded() {
  seq = 0
  const r = (n: number) => '00000000-0000-4000-8000-00000000000' + n
  return [
    user('Hello', r(1)), assistant('Hi, how can I help with your trip?', r(1), { language: 'en' }),                       // legacy, no knowledge
    user('מה ההיסטוריה של רומא?', r(2)),
    assistant('רומא נוסדה לפי המסורת ב-753 לפנה"ס. [1][2]', r(2), { language: 'he', knowledge_basis: 'evidence', knowledge: knowledge('supported', [
      source(), source({ ref: 'P2', title: 'Rome/Centro Storico', section: null, url: 'javascript:alert(1)', revision: '99' }),
      source({ ref: 'P3', title: 'Rome/Forged', url: 'https://evil.example/wiki/Rome' })]) }),
    user('Расскажи о Колизее', r(3)),
    assistant('Колизей построен в I веке.', r(3), { language: 'ru', knowledge_basis: 'mixed', knowledge: knowledge('partial', [
      source({ ref: 'P4', title: 'Колизей', url: 'https://ru.wikivoyage.org/wiki/Колизей', section: 'Смотреть' })]) }),
    user('Who designed the invisible tower?', r(4)),
    assistant('The available source does not say who designed it.', r(4), { knowledge_basis: 'none', knowledge: knowledge('insufficient', []) }),
    user('What are the opening hours of the Colosseum?', r(5)),
    assistant('Historically it opened to the public in 80 AD.', r(5), { knowledge_basis: 'evidence', knowledge: knowledge('supported',
      [source({ ref: 'P5', title: 'Colosseum', time_sensitivity: 'possibly_time_sensitive' })], { currency: 'snapshot_only' }) }),
    user('Tell me about the harbour', r(6)),
    assistant('I could not verify this.', r(6), { knowledge: { evidence_status: 'bogus', sources: 'x' } }),                  // malformed: ignored
  ]
}

async function signIn(page: Page) {
  await page.getByLabel('Email address').fill(alice.email!)
  await page.getByLabel('Password', { exact: true }).fill('fixture-only')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
}

async function run(page: Page, messages: ReturnType<typeof seeded>) {
  let chats = 0
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path.endsWith('/auth/login')) return route.fulfill({ json: { access_token: 'mock-only', refresh_token: 'mock-only', expires_in: 3600 } })
    if (path.endsWith('/auth/me')) return route.fulfill({ json: alice })
    if (path === '/api' + tripPath) return route.fulfill({ json: draft })
    if (path.endsWith('/agents/status')) return route.fulfill({ json: { status: 'available' } })
    if (path.endsWith('/agents/threads')) return route.fulfill({ json: { items: [{ id: thread, title: 'Rome', status: 'active',
      created_at: stamp, updated_at: stamp }] } })
    if (path.endsWith('/agents/threads/' + thread + '/messages')) return route.fulfill({ json: { items: messages, next_before_seq: null } })
    if (path.endsWith('/agents/chat')) {
      chats += 1
      const body = req.postDataJSON()
      const k = knowledge('supported', [source({ ref: 'P9', title: 'Rome/Forum' })])
      messages.push(user(body.message, body.client_request_id), assistant('The Forum was the centre of public life.', body.client_request_id,
        { knowledge_basis: 'evidence', knowledge: k }))
      return route.fulfill({ json: { language: 'en', message: 'The Forum was the centre of public life.', outcome: 'answered', evidence: [],
        thread_id: thread, message_id: messages.at(-1)!.id, knowledge_basis: 'evidence', knowledge: k } })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto(tripPath + '/assistant')
  await signIn(page)
  return { chats: () => chats }
}

test('persisted sources render safely after load and reload; legacy and malformed messages stay clean', async ({ page }) => {
  test.setTimeout(60_000)
  const messages = seeded()
  const state = await run(page, messages)
  const panels = page.locator('section.chat-sources')
  // Hebrew supported answer with an attributed, clickable source; unsafe and untrusted URLs are plain text.
  await expect(page.getByText('רומא נוסדה לפי המסורת')).toBeVisible()
  // Stage 6.23E-R1: the panel follows the reply language and numbers the sources like the [n] markers in the answer
  const hebrew = page.locator('.chat-response', { hasText: 'רומא נוסדה לפי המסורת' })
  await expect(hebrew.getByRole('heading', { name: 'מקורות' })).toBeVisible()
  await expect(hebrew.getByRole('listitem').nth(0)).toContainText('[1]')
  await expect(hebrew.getByRole('listitem').nth(1)).toContainText('[2]')
  await expect(hebrew.getByRole('listitem').nth(2)).toContainText('[3]')
  const link = page.getByRole('link', { name: 'Rome', exact: true })
  await expect(link).toHaveAttribute('href', 'https://en.wikivoyage.org/wiki/Rome')
  await expect(link).toHaveAttribute('rel', /noopener/)
  await expect(link).toHaveAttribute('target', '_blank')
  await expect(page.getByText('Rome/Centro Storico')).toBeVisible()
  await expect(page.getByRole('link', { name: 'Rome/Centro Storico' })).toHaveCount(0)
  await expect(page.getByRole('link', { name: 'Rome/Forged' })).toHaveCount(0)
  expect(await page.locator('a[href^="javascript:"]').count()).toBe(0)
  await expect(page.getByText('Wikivoyage contributors').first()).toBeVisible()
  await expect(page.getByText('revision 4123').first()).toBeVisible()
  // Russian partial answer, insufficient answer without invented sources, snapshot-only current-info caveat.
  await expect(page.getByRole('link', { name: 'Колизей', exact: true })).toHaveAttribute('href', /^https:\/\/ru\.wikivoyage\.org\//)
  await expect(page.getByText('Доступный источник покрывает только часть вопроса.')).toBeVisible()
  await expect(page.getByText('does not contain enough information')).toBeVisible()
  await expect(page.getByText(/could not be verified for this question/)).toBeVisible()
  await expect(page.getByText('may contain outdated prices or hours')).toBeVisible()
  // legacy message and malformed stored metadata: no Sources panel at all
  const legacy = page.locator('.chat-response', { hasText: 'Hi, how can I help with your trip?' })
  await expect(legacy.locator('section.chat-sources')).toHaveCount(0)
  const malformed = page.locator('.chat-response', { hasText: 'I could not verify this.' })
  await expect(malformed.locator('section.chat-sources')).toHaveCount(0)
  // no internal ids are ever shown as labels
  const text = await page.locator('.chat-transcript').innerText()
  expect(text).not.toMatch(/Pabcdef0123|\bP[0-9]\b|\bsig\b|"v"/)
  // right-to-left answer keeps its own direction
  expect(await page.locator('.chat-response [dir="auto"]', { hasText: 'רומא נוסדה' }).count()).toBeGreaterThan(0)
  const before = await panels.count()
  expect(before).toBe(4)

  // A new live turn, then a browser reload: the live reply is gone, the saved contract restores the same source list once.
  await page.getByLabel('Message the assistant').fill('What was the Forum?')
  await page.getByRole('button', { name: 'Send message' }).click()
  await expect(page.getByText('The Forum was the centre of public life.')).toHaveCount(1)
  await expect(page.getByRole('link', { name: 'Rome/Forum' })).toHaveCount(1)
  expect(state.chats()).toBe(1)
  await page.reload()            // the in-memory session ends with the page: sign in again, then the saved conversation is reloaded
  await signIn(page)
  await expect(page.getByText('The Forum was the centre of public life.')).toHaveCount(1)
  await expect(page.getByRole('link', { name: 'Rome/Forum' })).toHaveCount(1)
  await expect(panels).toHaveCount(before + 1)
  expect(state.chats()).toBe(1)                                   // restoring sources never re-sends or regenerates a turn
  await expect(page.getByRole('link', { name: 'Rome', exact: true })).toHaveCount(1)
})
