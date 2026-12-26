import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { expect, it, vi } from 'vitest'
import { routes } from '../../app/routes'
import { SessionProvider } from '../../auth/context'
import { createSession } from '../../auth/session'
import { api, credentials, draft, wireAuth } from '../../test/fixtures'
import { server } from '../../test/setup'

const path = '/trips/' + draft.id
const destination = { geonameid: '2988507', name: 'Paris', country_code: 'FR', admin1_code: '11', admin2_code: '75',
  latitude: 48.85, longitude: 2.35, timezone: 'Europe/Paris' }
const local = { poi_id: 'osm:France:node:70', name: 'Nearby Museum', category: 'sightseeing', distance_km: 0.25 }
const external = { ...local, poi_id: 'ext:wd:Q900002', name: 'Verified Garden', category: 'nature', distance_km: 0.9 }
const evidence = { source_url: 'https://tourism.example.test/park', source_name: 'tourism.example.test',
  wikidata_id: 'Q900002', retrieved_at: '2026-12-18T11:00:00Z', source_summary: 'The destination’s garden.', popularity_quote: null }

it('starts discovery automatically and keeps local results after a sourced discovery failure', async () => {
  wireAuth()
  let resolve!: () => void
  const delayed = new Promise<void>(release => { resolve = release })
  let offers = false
  const refreshes = vi.fn()
  server.use(
    http.get(api + path, () => HttpResponse.json({ ...draft, destination })),
    http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: true, context: offers ? null : 'paris', offers: [] })),
    http.get(api + '/memory', () => HttpResponse.json({ enabled: true, writable: false, feedback: [], learned_interests: [],
      revision: '00000000-0000-0000-0000-000000000000' })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({
      trip_id: draft.id, destination, results: offers ? [local, external] : [local],
      discovery_evidence: offers ? { [external.poi_id]: evidence } : {},
    })),
    http.post(api + path + '/discovery', async () => {
      refreshes()
      if (refreshes.mock.calls.length === 2) return HttpResponse.json({ status: 'unavailable', validated_count: 0 })
      await delayed
      offers = true
      return HttpResponse.json({ status: 'available', validated_count: 1 })
    }),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path + '/manual'] })} />
  </SessionProvider>)
  const user = userEvent.setup()
  expect(await screen.findByRole('heading', { name: local.name })).toBeVisible()
  await waitFor(() => expect(refreshes).toHaveBeenCalledTimes(1))
  expect(await screen.findByRole('button', { name: 'Checking travel sources' })).toBeDisabled()
  expect(screen.getByRole('heading', { name: local.name })).toBeVisible()
  resolve()
  const heading = await screen.findByRole('heading', { name: external.name })
  const card = heading.closest('li')!
  await user.click(within(card).getByText('Source · tourism.example.test'))
  expect(within(card).getByRole('link', { name: 'Open source' })).toHaveAttribute('href', evidence.source_url)
  expect(within(card).getByRole('button', { name: 'Add ' + external.name })).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Refresh sourced attractions' }))
  expect(await screen.findByText(/Nearby attractions are still available/)).toBeVisible()
  expect(screen.getByRole('heading', { name: local.name })).toBeVisible()
  expect(screen.getByRole('heading', { name: external.name })).toBeVisible()
  await waitFor(() => expect(refreshes).toHaveBeenCalledTimes(2))
})

it('loads current visitor information only when details are opened', async () => {
  wireAuth()
  const opened = vi.fn()
  const fields = { opening_hours: { status: 'verified', sources: [{
    source_url: evidence.source_url, retrieved_at: evidence.retrieved_at, method: 'semantic',
    values: [{ value: { timezone: 'Europe/Paris', closed: true }, evidence: 'Official closure' }],
  }] }, price: { status: 'unknown' } }
  server.use(
    http.get(api + path, () => HttpResponse.json({ ...draft, destination })),
    http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: false, offers: [] })),
    http.get(api + '/memory', () => HttpResponse.json({ enabled: false, writable: false, feedback: [], learned_interests: [] })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({ trip_id: draft.id, destination, results: [local] })),
    http.get(api + path + '/attraction-intelligence', ({ request }) => {
      opened(new URL(request.url).searchParams.get('poi_id'))
      return HttpResponse.json({ enabled: false, status: 'available', fields })
    }),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path + '/manual'] })} />
  </SessionProvider>)
  expect(await screen.findByRole('heading', { name: local.name })).toBeVisible()
  expect(opened).not.toHaveBeenCalled()
  await userEvent.click(screen.getByText('Attraction details'))
  expect(await screen.findByText('Closed')).toBeVisible()
  expect(screen.getByText(/Unavailable · Admission information/)).toBeVisible()
  expect(screen.getByRole('link', { name: 'Official source' })).toHaveAttribute('href', evidence.source_url)
  expect(screen.getByText(/Read from the page by AI; every value was matched to the page text/)).toBeVisible()
  expect(opened).toHaveBeenCalledExactlyOnceWith(local.poi_id)
})

it('shows one status message and one link per source page when the shared budget is used up', async () => {
  wireAuth()
  const page = evidence.source_url
  const source = (kind: string) => ({ source_url: page, retrieved_at: evidence.retrieved_at, method: 'pattern', source_kind: kind,
    values: [{ value: { timezone: 'Europe/Paris', closed: true }, evidence: 'Official closure' }] })
  const fields = { opening_hours: { status: 'verified', sources: [source('operator'), source('operator')] },
    accessibility: { status: 'verified', sources: [{ ...source('operator'), values: [{ value: 'yes', evidence: 'Step-free' }] }] },
    price: { status: 'unknown' } }
  server.use(
    http.get(api + path, () => HttpResponse.json({ ...draft, destination })),
    http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: false, offers: [] })),
    http.get(api + '/memory', () => HttpResponse.json({ enabled: false, writable: false, feedback: [], learned_interests: [] })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({ trip_id: draft.id, destination, results: [local] })),
    http.get(api + path + '/attraction-intelligence', () => HttpResponse.json({
      enabled: true, status: 'limit_reached', limit_scope: 'global', reason: 'budget_exhausted', refresh_recommended: false, fields })),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path + '/manual'] })} />
  </SessionProvider>)
  expect(await screen.findByRole('heading', { name: local.name })).toBeVisible()
  await userEvent.click(screen.getByText('Attraction details'))
  expect(await screen.findByText(/shared research budget is used up/)).toBeVisible()
  expect(screen.getAllByRole('status')).toHaveLength(1)
  expect(screen.getByText(/Saved information is still shown/)).toBeVisible()
  expect(screen.getAllByRole('link', { name: 'Official source' })).toHaveLength(1)
  expect(screen.getByText(/Opening hours, Accessibility information/)).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull()
})

it('follows a refresh that outlives the request, keeps one paid refresh and shows the saved result', async () => {
  wireAuth()
  const reads = vi.fn()
  const refreshes = vi.fn()
  const fields = { opening_hours: { status: 'verified', sources: [{
    source_url: evidence.source_url, retrieved_at: evidence.retrieved_at, method: 'semantic',
    values: [{ value: { timezone: 'Europe/Paris', closed: true }, evidence: 'Official closure' }],
  }] }, price: { status: 'unknown' } }
  server.use(
    http.get(api + path, () => HttpResponse.json({ ...draft, destination })),
    http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: false, offers: [] })),
    http.get(api + '/memory', () => HttpResponse.json({ enabled: false, writable: false, feedback: [], learned_interests: [] })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({ trip_id: draft.id, destination, results: [local] })),
    http.get(api + path + '/attraction-intelligence', () => {
      reads()
      const call = reads.mock.calls.length
      if (call === 1) return HttpResponse.json({ enabled: true, status: 'available', refresh_recommended: true, fields: {} })
      if (call === 2) return HttpResponse.json({ enabled: true, status: 'busy', refresh_recommended: true, fields: {} })
      return HttpResponse.json({ enabled: true, status: 'available', refresh_recommended: false, fields })
    }),
    // The browser's request is lost (timeout/network) while the server keeps working.
    http.post(api + path + '/attraction-intelligence', () => { refreshes(); return HttpResponse.error() }),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path + '/manual'] })} />
  </SessionProvider>)
  expect(await screen.findByRole('heading', { name: local.name })).toBeVisible()
  await userEvent.click(screen.getByText('Attraction details'))
  expect(await screen.findByText(/still being checked/)).toBeVisible()
  expect(screen.queryByText(/could not be refreshed/)).toBeNull()
  expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull()
  expect(await screen.findByText('Closed', undefined, { timeout: 8_000 })).toBeVisible()
  expect(screen.queryByText(/still being checked/)).toBeNull()
  expect(screen.queryByText(/could not be refreshed/)).toBeNull()
  expect(refreshes).toHaveBeenCalledTimes(1)
  expect(reads).toHaveBeenCalledTimes(3)
}, 20_000)

it('in the demo (auto_refresh=false) opening the details never starts a paid refresh; the button does', async () => {
  wireAuth()
  const refreshes = vi.fn()
  server.use(
    http.get(api + path, () => HttpResponse.json({ ...draft, destination })),
    http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: true, offers: [], context: 'ctx', auto_refresh: false, provider_state: 'enabled' })),
    http.get(api + '/memory', () => HttpResponse.json({ enabled: false, writable: false, feedback: [], learned_interests: [] })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({ trip_id: draft.id, destination, results: [local] })),
    http.get(api + path + '/attraction-intelligence', () => HttpResponse.json({
      enabled: true, status: 'available', refresh_recommended: true, auto_refresh: false, fields: {} })),
    http.post(api + path + '/attraction-intelligence', () => { refreshes(); return HttpResponse.json({
      enabled: true, status: 'available', refresh_recommended: false, auto_refresh: false, fields: {} }) }),
    http.post(api + path + '/discovery', () => { refreshes(); return HttpResponse.json({ status: 'reused', offers: [] }) }),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path + '/manual'] })} />
  </SessionProvider>)
  expect(await screen.findByRole('heading', { name: local.name })).toBeVisible()
  await userEvent.click(screen.getByText('Attraction details'))
  const button = await screen.findByRole('button', { name: 'Check visitor information' })
  expect(screen.getByText(/may use the AI budget/)).toBeVisible()
  await new Promise(resolve => setTimeout(resolve, 300))
  expect(refreshes).not.toHaveBeenCalled()
  await userEvent.click(button)
  await vi.waitFor(() => expect(refreshes).toHaveBeenCalledTimes(1))
})

it('says which sourced-search limit was reached', async () => {
  wireAuth()
  server.use(
    http.get(api + path, () => HttpResponse.json({ ...draft, destination })),
    http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: true, context: 'paris', offers: [] })),
    http.get(api + '/memory', () => HttpResponse.json({ enabled: false, writable: false, feedback: [], learned_interests: [] })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({ trip_id: draft.id, destination, results: [local] })),
    http.post(api + path + '/discovery', () => HttpResponse.json({ status: 'limit_reached', validated_count: 0, limit_scope: 'global' })),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [path + '/manual'] })} />
  </SessionProvider>)
  expect(await screen.findByText(/shared research budget is used up/)).toBeVisible()
  expect(screen.getByRole('heading', { name: local.name })).toBeVisible()
})
