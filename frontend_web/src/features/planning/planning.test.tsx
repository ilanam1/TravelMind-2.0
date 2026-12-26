
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { MemoryRouter, RouterProvider, createMemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../../app/routes'
import { SessionQueries } from '../../app/shell'
import { SessionProvider } from '../../auth/context'
import { createSession } from '../../auth/session'
import { api, bob, credentials, reject, wireAuth } from '../../test/fixtures'
import { baselineId, draft, evidenceFixtures, expiration, inputDigest, paris, plan, preferenceEvidence, replanEvidence, reviewDigest, saved } from '../../test/planning-fixtures'
import { server } from '../../test/setup'
import { evidenceFor, verifiedTurn } from '../assistant/evidence-contracts'
import { ApprovalReview } from './approval'
import { buildPlan, calendarDays } from './inputs'

const base = '/trips/' + draft.id

function inputData(date = '2026-12-19') {
  const data = new FormData()
  for (const [name, value] of Object.entries({
    mode: 'selected_visits', pace: 'relaxed', transport: 'walking',
    opening: 'allow_unknown', radius: '4.5', candidates: '8',
    ['start-' + date]: '09:00', ['end-' + date]: '16:15', ['max-' + date]: '3',
  })) data.set(name, value)
  return data
}

describe('planner request and evidence contracts', () => {
  it('retains consecutive destination-local dates and rejects invalid or out-of-range windows', () => {
    expect(calendarDays('2026-12-19', 2, draft)).toEqual(['2026-12-19', '2026-12-20'])
    expect(calendarDays('2026-12-23', 2, draft)).toEqual([])
    expect(calendarDays('2026-02-30', 1, { start_date: '2026-02-01', end_date: '2026-03-10' })).toEqual([])
    expect(calendarDays('2026-12-19', 15, draft)).toEqual([])
  })
  it('serializes actual catalog IDs, limits and local clock strings without converting timezones', () => {
    const data = inputData()
    data.set('break-start-1-2026-12-19', '11:00')
    data.set('break-end-1-2026-12-19', '11:30')
    data.append('excluded_category', 'shopping')
    expect(buildPlan(data, ['2026-12-19'], paris.geonameid, {
      'osm:FR:node:1': { usage: 'required', minutes: '40' }, 'osm:FR:node:2': { usage: 'excluded', minutes: '' },
    })).toMatchObject({
      geonameid: '2988507', days: [{ date: '2026-12-19', start: '09:00', end: '16:15', max_visits: 3, breaks: [{ start: 660, end: 690 }] }],
      mandatory_poi_ids: ['osm:FR:node:1'], excluded_poi_ids: ['osm:FR:node:2'], excluded_categories: ['shopping'],
      visit_durations: { 'osm:FR:node:1': 40 }, radius_km: 4.5,
    })
  })
  it('rejects invalid ranges and selected-only requests without a trusted required place', () => {
    const data = inputData()
    expect(() => buildPlan(data, ['2026-12-19'], paris.geonameid, {})).toThrow('required stop')
    data.set('end-2026-12-19', '08:00')
    expect(() => buildPlan(data, ['2026-12-19'], paris.geonameid, {})).toThrow('end time')
  })
  it.each(evidenceFixtures.map(value => ({ value, tool: value.tool })))('recognizes $tool', ({ value }) => {
    expect(evidenceFor(value, draft.id)?.tool).toBe(value.tool)
  })
  it('rejects unknown evidence and inconsistent or foreign write proposals', () => {
    expect(evidenceFor({ tool: 'save' }, draft.id)).toBeUndefined()
    expect(evidenceFor(replanEvidence(), 'other')).toBeUndefined()
    const bad = { ...preferenceEvidence, proposal: { ...preferenceEvidence.proposal,
      after: { museums_art: 1 } } }
    expect(evidenceFor(bad, draft.id)).toBeUndefined()
    expect(evidenceFor({ ...evidenceFixtures[5], days: 'invalid' }, draft.id)).toBeUndefined()
  })
  it('preserves semantic failure and drops internal provider trace', () => {
    expect(verifiedTurn({ language: 'he', outcome: 'unsupported', message: 'אין מידע מאומת', trace: { private: 'fixture' } }))
      .toEqual({ language: 'he', outcome: 'unsupported', message: 'אין מידע מאומת', evidence: [],
        thread_id: null, message_id: null, knowledge_basis: null })
    expect(() => verifiedTurn({ message: 'invalid', outcome: 'ok' })).toThrow()
  })
})

async function authenticated() {
  wireAuth()
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  return session
}

describe('explicit approval', () => {
  it('retries an uncertain write only on request with its exact frozen body and key', async () => {
    const session = await authenticated()
    const requests = vi.fn()
    server.use(http.post(api + base + '/planning/proposals/' + plan.proposal_id + '/approve', async ({ request }) => {
      requests(await request.json())
      if (requests.mock.calls.length === 1) return reject(503, 'planning_write_unconfirmed')
      return HttpResponse.json({ version: saved(), replayed: true })
    }))
    HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', '') }
    HTMLDialogElement.prototype.close = function () { this.removeAttribute('open') }
    render(<SessionProvider service={session}><SessionQueries><MemoryRouter>
      <ApprovalReview trip={draft.id} review={{ plan, reviewDigest, acknowledgment: true, eligible: true, expires: expiration() }} />
    </MemoryRouter></SessionQueries></SessionProvider>)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Review approval' }))
    const approve = screen.getByRole('button', { name: 'Approve and save' })
    expect(approve).toBeDisabled()
    expect(requests).not.toHaveBeenCalled()
    await user.click(screen.getByRole('checkbox'))
    fireEvent.click(approve)
    fireEvent.click(approve)
    expect(await screen.findByRole('button', { name: 'Retry same approval' })).toBeVisible()
    expect(requests).toHaveBeenCalledTimes(1)
    expect(requests.mock.calls[0]?.[0]).toMatchObject({ input_sha256: inputDigest, review_sha256: reviewDigest, acknowledge_assumptions: true })
    expect(requests.mock.calls[0]?.[0].idempotency_key).toMatch(/^[0-9a-f-]{36}$/)
    await user.click(screen.getByRole('button', { name: 'Retry same approval' }))
    expect(await screen.findByText(/Version 2 saved/)).toBeVisible()
    expect(requests).toHaveBeenCalledTimes(2)
    expect(requests.mock.calls[1]?.[0]).toEqual(requests.mock.calls[0]?.[0])
  })

  it('handles a stale plan with no retry or saved success', async () => {
    const session = await authenticated()
    const requests = vi.fn()
    server.use(http.post(api + base + '/planning/proposals/' + plan.proposal_id + '/approve', () => {
      requests()
      return reject(409, 'planning_proposal_stale')
    }))
    render(<SessionProvider service={session}><SessionQueries><MemoryRouter>
      <ApprovalReview trip={draft.id} review={{ plan, acknowledgment: false, eligible: true, expires: expiration() }} />
    </MemoryRouter></SessionQueries></SessionProvider>)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Review approval' }))
    await user.click(screen.getByRole('button', { name: 'Approve and save' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('baseline, or saved trip changed')
    expect(requests).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: 'Retry same approval' })).not.toBeInTheDocument()
  })
})

describe('assistant session', () => {
  const status = api + base + '/agents/status'
  async function open() {
    const session = await authenticated()
    server.use(http.get(api + base, ({ request }) => request.headers.get('Authorization') === 'Bearer access-fixture'
      ? HttpResponse.json(draft) : reject(404, 'trip_not_found')),
    http.get(api + base + '/agents/threads', () => HttpResponse.json({ items: [], next_offset: null })))
    const router = createMemoryRouter(routes, { initialEntries: [base + '/assistant'] })
    render(<SessionProvider service={session}><RouterProvider router={router} /></SessionProvider>)
    return { router, session }
  }

  it.each([
    ['disabled', null, 'assistant is disabled'],
    ['provider_unavailable', null, 'temporarily unavailable|currently unavailable'],
    ['live_demo', 0, 'No demo chat turns'],
  ] as const)('locks the composer for %s', async (mode, remaining, label) => {
    server.use(http.get(status, () => HttpResponse.json({ status: mode, remaining_chat_turns: remaining })))
    await open()
    expect(await screen.findByText(new RegExp(label))).toBeVisible()
    expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()
  })

  it('sends only a single turn, makes no automatic replay, and clears private text after account switch', async () => {
    const calls = vi.fn()
    server.use(http.get(status, () => HttpResponse.json({ status: 'available' })),
      http.post(api + base + '/agents/chat', async ({ request }) => {
        calls(await request.json())
        return reject(503, 'provider_unavailable')
      }))
    const { router, session } = await open()
    const message = await screen.findByLabelText('Message the assistant')
    fireEvent.change(message, { target: { value: 'a'.repeat(2001) } })
    const send = screen.getByRole('button', { name: 'Send message' })
    expect(send).toBeDisabled()
    fireEvent.change(message, { target: { value: 'Private trip question' } })
    fireEvent.click(send)
    fireEvent.click(send)
    expect(await screen.findByRole('alert')).toHaveTextContent('temporarily unavailable')
    expect(calls).toHaveBeenCalledExactlyOnceWith({ message: 'Private trip question', client_request_id: expect.stringMatching(/^[0-9a-f-]{36}$/) })
    await session.logout()
    await session.authenticate('sign-in', { ...credentials, email: bob.email! })
    await router.navigate(base + '/assistant')
    expect(await screen.findByRole('heading', { name: 'Trip unavailable' })).toBeVisible()
    await waitFor(() => expect(screen.queryByText('Private trip question')).not.toBeInTheDocument())
  })
})

describe('persistent assistant conversations', () => {
  const status = api + base + '/agents/status'
  const thread = '3f1c2b8e-5d3a-4f2e-9a61-0c6e2d7b9a11'
  const stored = (seq: number, role: 'user' | 'assistant', content: string, metadata = {}) => ({
    id: '00000000-0000-4000-8000-' + String(seq).padStart(12, '0'), seq, role, content,
    created_at: '2026-12-19T10:0' + seq + ':00Z', metadata,
  })
  async function open() {
    const session = await authenticated()
    server.use(http.get(api + base, () => HttpResponse.json(draft)),
      http.get(status, () => HttpResponse.json({ status: 'available' })))
    const router = createMemoryRouter(routes, { initialEntries: [base + '/assistant'] })
    render(<SessionProvider service={session}><RouterProvider router={router} /></SessionProvider>)
    return { router, session }
  }

  it('reopens the latest saved conversation with RTL text, Markdown and timestamps', async () => {
    server.use(
      http.get(api + base + '/agents/threads', () => HttpResponse.json({ items: [{
        id: thread, title: 'מה מזג האוויר היום', status: 'active', created_at: '2026-12-19T10:00:00Z', updated_at: '2026-12-19T10:05:00Z',
      }], next_offset: null })),
      http.get(api + base + '/agents/threads/' + thread + '/messages', () => HttpResponse.json({ items: [
        stored(1, 'user', 'מה מזג האוויר היום בפריז?', { request_id: 'r1' }),
        stored(2, 'assistant', 'היום צפוי **גשם קל**.\n- קחו מטרייה\n- שקלו מוזיאון', { request_id: 'r1', language: 'he', outcome: 'answered' }),
      ], next_before_seq: null })))
    await open()
    expect(await screen.findByText('מה מזג האוויר היום בפריז?')).toBeVisible()
    const bold = await screen.findByText('גשם קל')
    expect(bold.tagName).toBe('STRONG')
    expect(screen.getAllByRole('listitem').some(item => item.textContent === 'קחו מטרייה')).toBe(true)
    expect(bold.closest('[lang="he"]')).not.toBeNull()
    expect(bold.closest('[dir="auto"]')).not.toBeNull()
    expect(screen.getByRole('button', { name: /מה מזג האוויר היום/ })).toHaveAttribute('aria-current', 'true')
  })

  it('sends the saved thread and a stable request id, retries the same id and starts a new conversation without one', async () => {
    const bodies: unknown[] = []
    let fail = true
    server.use(
      http.get(api + base + '/agents/threads', () => HttpResponse.json({ items: [{
        id: thread, title: 'Existing', status: 'active', created_at: '2026-12-19T10:00:00Z', updated_at: '2026-12-19T10:05:00Z',
      }], next_offset: null })),
      http.get(api + base + '/agents/threads/' + thread + '/messages', () => HttpResponse.json({ items: [
        stored(1, 'user', 'Hello', { request_id: 'r1' }), stored(2, 'assistant', 'Hi there', { request_id: 'r1', language: 'en' }),
      ], next_before_seq: null })),
      http.post(api + base + '/agents/chat', async ({ request }) => {
        bodies.push(await request.json())
        if (fail) { fail = false; return reject(503, 'provider_unavailable') }
        return HttpResponse.json({ request_id: thread, outcome: 'answered', language: 'en', message: 'Sure.', evidence: [],
          trace: { model_calls: 1, tool_calls: 0, tools: [], usage: [], duration_ms: 1 }, thread_id: thread, composed: true, replayed: false })
      }))
    await open()
    expect(await screen.findByText('Hi there')).toBeVisible()
    const user = userEvent.setup()
    fireEvent.change(await screen.findByLabelText('Message the assistant'), { target: { value: 'And the price?' } })
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await user.click(await screen.findByRole('button', { name: 'Retry this message' }))
    expect(await screen.findByText('Sure.')).toBeVisible()
    expect(bodies).toHaveLength(2)
    expect(bodies[0]).toMatchObject({ message: 'And the price?', thread_id: thread })
    expect(bodies[1]).toEqual(bodies[0])  // identical request id: a retry cannot duplicate the message
    await user.click(screen.getByRole('button', { name: 'New conversation' }))
    fireEvent.change(screen.getByLabelText('Message the assistant'), { target: { value: 'Different topic' } })
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(bodies).toHaveLength(3))
    expect(bodies[2]).not.toHaveProperty('thread_id')
  })
})

describe('conversation ordering and saved clarifications', () => {
  const thread = '3f1c2b8e-5d3a-4f2e-9a61-0c6e2d7b9a11'
  const stored = (seq: number, role: 'user' | 'assistant', content: string, metadata = {}) => ({
    id: '00000000-0000-4000-8000-' + String(seq).padStart(12, '0'), seq, role, content,
    created_at: '2026-12-19T10:0' + seq + ':00Z', metadata,
  })
  const summary = { id: thread, title: 'Louvre', status: 'active', created_at: '2026-12-19T10:00:00Z', updated_at: '2026-12-19T10:09:00Z' }
  async function open(rows: ReturnType<typeof stored>[], onChat?: (body: unknown) => Response | undefined) {
    const session = await authenticated()
    server.use(http.get(api + base, () => HttpResponse.json(draft)),
      http.get(api + base + '/agents/status', () => HttpResponse.json({ status: 'available' })),
      http.get(api + base + '/agents/threads', () => HttpResponse.json({ items: [summary], next_offset: null })),
      http.get(api + base + '/agents/threads/' + thread + '/messages', () => HttpResponse.json({ items: rows, next_before_seq: null })),
      http.post(api + base + '/agents/chat', async ({ request }) =>
        onChat?.(await request.json()) ?? reject(503, 'provider_unavailable')))
    const router = createMemoryRouter(routes, { initialEntries: [base + '/assistant'] })
    render(<SessionProvider service={session}><RouterProvider router={router} /></SessionProvider>)
  }
  const before = (first: HTMLElement, second: HTMLElement) =>
    Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING)

  it('keeps a saved clarification directly after its question and never moves earlier messages', async () => {
    await open([
      stored(1, 'user', 'ספר לי על הלובר', { request_id: 'r1' }),
      stored(2, 'assistant', 'איזה לובר התכוונת?', { request_id: 'r1', language: 'he', outcome: 'clarification' }),
      stored(3, 'user', 'המוזיאון', { request_id: 'r2' }),
      stored(4, 'assistant', 'הנה ההיסטוריה.', { request_id: 'r2', language: 'he', outcome: 'answered' }),
    ])
    const order = [await screen.findByText('ספר לי על הלובר'), screen.getByText('איזה לובר התכוונת?'),
      screen.getByText('המוזיאון'), screen.getByText('הנה ההיסטוריה.')]
    order.slice(1).forEach((node, index) => expect(before(order[index]!, node)).toBe(true))
    expect(screen.getAllByText('איזה לובר התכוונת?')).toHaveLength(1)
  })

  it('places an unanswered saved question before later messages and retries it with the same request id', async () => {
    const bodies: unknown[] = []
    await open([
      stored(1, 'user', 'First question', { request_id: 'r1' }),
      stored(2, 'user', 'Second question', { request_id: 'r2' }),
      stored(3, 'assistant', 'Second answer', { request_id: 'r2', language: 'en', outcome: 'answered' }),
    ], body => {
      bodies.push(body)
      return HttpResponse.json({ request_id: thread, outcome: 'clarification', language: 'en', message: 'Which one do you mean?',
        evidence: [], trace: { model_calls: 1, tool_calls: 0, tools: [], usage: [], duration_ms: 1 }, thread_id: thread,
        message_id: '00000000-0000-4000-8000-000000000009', composed: true, replayed: false })
    })
    const first = await screen.findByText('First question')
    const notice = screen.getByText('No reply was saved for this message.')
    expect(before(first, notice)).toBe(true)
    expect(before(notice, screen.getByText('Second question'))).toBe(true)
    await userEvent.setup().click(screen.getByRole('button', { name: 'Retry this message' }))
    expect(await screen.findByText('Which one do you mean?')).toBeVisible()
    expect(bodies[0]).toMatchObject({ message: 'First question', client_request_id: 'r1', thread_id: thread })
    // The retried reply is rendered at the question it answers, before the later saved messages.
    expect(before(screen.getByText('Which one do you mean?'), screen.getByText('Second question'))).toBe(true)
    expect(screen.getAllByText('First question')).toHaveLength(1)
  })

  it('labels a reopened proposal honestly: no approval action and no claim that anything changed', async () => {
    await open([
      stored(1, 'user', 'Replace the park with a museum', { request_id: 'r1' }),
      stored(2, 'assistant', 'I prepared a proposal that swaps the park for a museum.', {
        request_id: 'r1', language: 'en', outcome: 'preview', status: 'proposal_ready' }),
    ])
    expect(await screen.findByText('I prepared a proposal that swaps the park for a museum.')).toBeVisible()
    expect(screen.getByText(/TravelMind · For review/)).toBeVisible()
    expect(screen.getByText(/is not kept after the page is reloaded or the proposal expires, and nothing has been changed/)).toBeVisible()
    expect(screen.queryByRole('button', { name: /approve/i })).toBeNull()
  })

  it('does not report a failure when the connection drops: it keeps the sent message, checks for the saved reply and never resends by itself', async () => {
    const bodies: unknown[] = []
    let saved = false
    await open([stored(1, 'user', 'Earlier question', { request_id: 'r0' }),
      stored(2, 'assistant', 'Earlier answer', { request_id: 'r0', language: 'en', outcome: 'answered' })],
    body => { bodies.push(body); return HttpResponse.error() })
    server.use(http.get(api + base + '/agents/threads/' + thread + '/messages', () => HttpResponse.json({ items: [
      stored(1, 'user', 'Earlier question', { request_id: 'r0' }), stored(2, 'assistant', 'Earlier answer', { request_id: 'r0', language: 'en', outcome: 'answered' }),
      ...(saved ? [stored(3, 'user', 'Slow question', { request_id: (bodies[0] as { client_request_id: string }).client_request_id }),
        stored(4, 'assistant', 'The saved slow answer', { request_id: (bodies[0] as { client_request_id: string }).client_request_id,
          language: 'en', outcome: 'answered' })] : []),
    ], next_before_seq: null })))
    expect(await screen.findByText('Earlier answer')).toBeVisible()
    const user = userEvent.setup()
    fireEvent.change(await screen.findByLabelText('Message the assistant'), { target: { value: 'Slow question' } })
    await user.click(screen.getByRole('button', { name: 'Send message' }))
    expect(await screen.findByText(/The reply is taking longer than expected/)).toBeVisible()
    expect(screen.queryByText('TravelMind could not connect to the server.')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Retry this message' })).toBeNull()
    saved = true  // the server finished and saved the reply after the client lost the connection
    await user.click(screen.getByRole('button', { name: 'Check now' }))
    expect(await screen.findByText('The saved slow answer')).toBeVisible()
    expect(screen.queryByText(/taking longer than expected/)).toBeNull()
    expect(bodies).toHaveLength(1)
  })
})

describe('owned version history', () => {
  it('paginates history, uses is_current instead of version number, and does not replace a missing detail', async () => {
    const session = await authenticated()
    const pageOffsets = vi.fn()
    const latest = saved(true)
    const rows = Array.from({ length: 20 }, (_, index) => ({
      ...saved(), id: '436c7d43-e2ef-4509-aff3-b6dbdcd' + String(81000 + index),
      version_number: 30 - index, status: 'draft', is_current: false,
    }))
    server.use(http.get(api + base, () => HttpResponse.json(draft)),
      http.get(api + base + '/itinerary/versions', ({ request }) => {
        const offset = new URL(request.url).searchParams.get('offset')
        pageOffsets(offset)
        return HttpResponse.json({ results: offset === '0' ? rows : [latest] })
      }),
      http.get(api + base + '/itinerary/versions/:id', ({ params }) => params.id === baselineId
        ? HttpResponse.json(latest) : reject(404, 'itinerary_version_not_found')))
    const router = createMemoryRouter(routes, { initialEntries: [base + '/itinerary'] })
    render(<SessionProvider service={session}><RouterProvider router={router} /></SessionProvider>)
    const user = userEvent.setup()
    expect(await screen.findByRole('link', { name: 'Version 30' })).toBeVisible()
    expect(screen.queryByText('Current approved itinerary', { exact: true })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Load older versions' }))
    expect(await screen.findByText('Current approved itinerary', { exact: true })).toBeVisible()
    expect(screen.getByRole('heading', { name: 'Version 1' })).toBeVisible()
    expect(pageOffsets.mock.calls.flat()).toEqual(['0', '20'])
    await user.click(screen.getByRole('link', { name: 'Version 30' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('This itinerary version is unavailable')
    expect(screen.queryByRole('heading', { name: 'Version 1' })).not.toBeInTheDocument()
  })
})
