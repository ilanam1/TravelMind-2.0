import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../app/routes'
import { SessionProvider } from '../auth/context'
import { createSession } from '../auth/session'
import { alice, api, credentials, draft, wireAuth } from '../test/fixtures'
import { server } from '../test/setup'
import { Attention, plainAssumption } from './planning/timeline'
import type { Schema } from './catalog/model'

const path = '/trips/' + draft.id
const destination = { geonameid: '2988507', name: 'Paris', country_code: 'FR', admin1_code: '11', admin2_code: '75',
  latitude: 48.85, longitude: 2.35, timezone: 'Europe/Paris' }
const trip = { ...draft, destination, start_date: '2026-12-24', end_date: '2026-12-26' }
const museum = { poi_id: 'osm:France:node:70', name: 'Nearby Museum', category: 'sightseeing', distance_km: 0.25 }
const garden = { poi_id: 'osm:France:node:71', name: 'Quiet Garden', category: 'nature', distance_km: 0.5 }
const revision = '91a43024-1d77-4e45-95d1-1073c1719f15'
const memory = (feedback: unknown[] = [], writable = true) => ({ enabled: true, writable, revision, learned_interests: [], feedback })

async function open(route: string, handlers: Parameters<typeof server.use>) {
  wireAuth()
  server.use(
    http.get(api + path, () => HttpResponse.json(trip)),
    http.get(api + path + '/discovery', () => HttpResponse.json({ enabled: false, offers: [] })),
    http.post(api + path + '/recommendations', () => HttpResponse.json({ trip_id: draft.id, destination, results: [museum, garden] })),
    ...handlers,
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}>
    <RouterProvider router={createMemoryRouter(routes, { initialEntries: [route] })} />
  </SessionProvider>)
  return userEvent.setup()
}

describe('sign-in and registration', () => {
  it('shows the product pitch with the AI planning point and without the removed claim', async () => {
    render(<SessionProvider service={createSession()}><RouterProvider router={createMemoryRouter(routes, { initialEntries: ['/sign-in'] })} /></SessionProvider>)
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.getByText('Smart AI-powered itinerary planning')).toBeInTheDocument()
    expect(screen.getByText('Recommendations shaped by your interests')).toBeInTheDocument()
    expect(screen.queryByText(/Opening hours checked/)).toBeNull()
    expect(screen.getByRole('link', { name: 'Create an account' })).toHaveAttribute('href', '/register')
    expect(screen.getByLabelText('Password')).toHaveAttribute('type', 'password')
    await userEvent.click(screen.getByRole('button', { name: 'Show password' }))
    expect(screen.getByLabelText('Password')).toHaveAttribute('type', 'text')
  })

  it('keeps the registration form and its pitch consistent with sign-in', async () => {
    render(<SessionProvider service={createSession()}><RouterProvider router={createMemoryRouter(routes, { initialEntries: ['/register'] })} /></SessionProvider>)
    expect(await screen.findByRole('heading', { name: 'Create your account' })).toBeVisible()
    for (const label of ['First name', 'Last name', 'Email address', 'Confirm password']) expect(screen.getByLabelText(label)).toBeVisible()
    expect(screen.getByText('Smart AI-powered itinerary planning')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/sign-in')
  })
})

describe('trip navigation', () => {
  it('does not offer a More tools menu or the retired tool pages as tabs', async () => {
    await open(path + '/manual', [
      http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
      http.get(api + '/memory', () => HttpResponse.json(memory([], false))),
    ])
    expect(await screen.findByRole('heading', { name: museum.name })).toBeVisible()
    expect(screen.queryByText('More tools')).toBeNull()
    expect(screen.queryByRole('link', { name: 'Discover' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'Recommendations' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'Draft selections' })).toBeNull()
    expect(screen.getAllByRole('link', { name: /Manual/ }).length).toBeGreaterThan(0)
    expect(screen.getAllByRole('link', { name: /Smart/ }).length).toBeGreaterThan(0)
  })
})

describe('attraction ratings in planning', () => {
  it('shows a saved rating, updates it with the existing endpoint and rates an unrated attraction', async () => {
    const writes = vi.fn()
    let saved = [{ poi_id: 'c1', catalog_id: museum.poi_id, poi_name: museum.name, rating: 4 }]
    const user = await open(path + '/manual', [
      http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
      http.get(api + '/memory', () => HttpResponse.json(memory(saved))),
      http.put(api + path + '/memory/feedback', async ({ request }) => {
        const body = await request.json() as { poi_id: string; rating: number; revision: string }
        writes(body)
        saved = [...saved.filter(item => item.catalog_id !== body.poi_id),
          { poi_id: 'c-' + body.poi_id, catalog_id: body.poi_id, poi_name: body.poi_id, rating: body.rating }]
        return HttpResponse.json(memory(saved))
      }),
    ])
    const first = within((await screen.findByRole('heading', { name: museum.name })).closest('li')!)
    const second = within(screen.getByRole('heading', { name: garden.name }).closest('li')!)
    expect(await first.findByText('Your rating: 4/5')).toBeVisible()
    expect(second.getByText('Rate this attraction')).toBeVisible()
    await user.click(first.getByText('Your rating: 4/5'))
    await user.click(first.getByRole('radio', { name: '5 out of 5' }))
    await user.click(first.getByRole('button', { name: 'Save rating' }))
    await waitFor(() => expect(writes).toHaveBeenCalledExactlyOnceWith({ revision, poi_id: museum.poi_id, rating: 5 }))
    expect(await first.findByText('Your rating: 5/5')).toBeVisible()
    await user.click(second.getByText('Rate this attraction'))
    await user.click(second.getByRole('radio', { name: '2 out of 5' }))
    await user.click(second.getByRole('button', { name: 'Save rating' }))
    await waitFor(() => expect(writes).toHaveBeenLastCalledWith({ revision, poi_id: garden.poi_id, rating: 2 }))
    expect(await second.findByText('Your rating: 2/5')).toBeVisible()
    expect(first.getByText('Your rating: 5/5')).toBeVisible()   // no cross-entity mix-up, one saved rating per attraction
  })

  it('shows no rating control when personalization is off and nothing was saved', async () => {
    await open(path + '/manual', [
      http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
      http.get(api + '/memory', () => HttpResponse.json(memory([], false))),
    ])
    await screen.findByRole('heading', { name: museum.name })
    expect(screen.queryByText('Rate this attraction')).toBeNull()
  })
})

describe('required stops in Smart Planning', () => {
  const version = '45e60b3a-dcad-4eb2-8a0c-f55f773a44a0'
  const item = (catalog_id: string, name: string, position: number) => ({ id: '00000000-0000-4000-8000-00000000000' + position,
    trip_id: draft.id, version_id: version, day_id: '76fcf7e2-5803-46ef-bf5c-211140faa150', poi_id: '5514edae-c29d-4735-87bf-70ce49f32f0' + position,
    position, is_locked: false, created_at: '2026-12-20T10:00:00Z', poi_name: name, catalog_id })

  it('offers no required-stop choice before anything is selected', async () => {
    await open(path + '/smart', [
      http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
      http.get(api + '/memory', () => HttpResponse.json(memory([], false))),
    ])
    expect(await screen.findByRole('button', { name: /Generate/ })).toBeVisible()
    expect(screen.queryByText(/required stops/i)).toBeNull()
    expect(screen.queryByRole('checkbox', { name: /Must visit/ })).toBeNull()
  })

  it('lists each saved selection separately and never marks one required by itself', async () => {
    await open(path + '/smart', [
      http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: version,
        items: [item(museum.poi_id, museum.name, 1), item(garden.poi_id, garden.name, 2)] })),
      http.get(api + '/memory', () => HttpResponse.json(memory([], false))),
    ])
    const boxes = await screen.findAllByRole('checkbox', { name: /^Must visit:/ })
    expect(boxes.map(box => box.getAttribute('name'))).toEqual(['keep:' + museum.poi_id, 'keep:' + garden.poi_id])
    expect(boxes.every(box => !(box as HTMLInputElement).checked)).toBe(true)
    expect(screen.getByText('Your saved selections')).toBeVisible()
  })
})

describe('visitor information fallback', () => {
  async function details(body: Record<string, unknown>) {
    const user = await open(path + '/manual', [
      http.get(api + path + '/itinerary/draft', () => HttpResponse.json({ version_id: null, items: [] })),
      http.get(api + '/memory', () => HttpResponse.json(memory([], false))),
      http.get(api + path + '/attraction-intelligence', () => HttpResponse.json({ enabled: true, fields: {}, ...body })),
    ])
    const card = within((await screen.findByRole('heading', { name: museum.name })).closest('li')!)
    await user.click(card.getByText('Attraction details'))
    return card
  }

  it('replaces the technical blocked-access message with a short unavailable state and the catalog website', async () => {
    const card = await details({ status: 'source_inaccessible', reason: 'source_blocked', listed_website: 'http://www.louvre.fr/' })
    expect(await card.findByText(/could not be verified automatically/)).toBeVisible()
    expect(card.queryByText(/blocked automated access/)).toBeNull()
    const link = card.getByRole('link', { name: 'louvre.fr' })
    expect(link).toHaveAttribute('href', 'http://www.louvre.fr/')
    expect(card.getByText(/Website named in the catalog \(not verified\)/)).toBeVisible()
  })

  it('does not show a website pointer when the catalog names none', async () => {
    const card = await details({ status: 'source_inaccessible', reason: 'no_usable_sources' })
    expect(await card.findByText(/could not be verified automatically/)).toBeVisible()
    expect(card.queryByText(/Website named in the catalog/)).toBeNull()
  })
})

describe('proposal wording', () => {
  it('keeps technical estimation notes out of the assumptions', () => {
    expect(plainAssumption('Travel minutes are estimates from haversine-v1 distances.')).toBe('Travel times are straight-line estimates, not live routing.')
    expect(plainAssumption('Visits are limited to six per day.')).toBe('Visits are limited to six per day.')
  })

  it('warns only about what the traveller must act on', () => {
    const base = { checks: [{ status: 'satisfied' }], omitted: [], mandatory_poi_ids: [], mandatory_aliases: {} } as unknown as Schema['PlanningProposal']
    expect(render(<Attention plan={base} />).container).toBeEmptyDOMElement()
    const violated = { ...base, checks: [{ status: 'violated' }] } as unknown as Schema['PlanningProposal']
    render(<Attention plan={violated} />)
    expect(screen.getByRole('alert')).toHaveTextContent('cannot be approved as it is')
    expect(screen.queryByText(/Validation checks/)).toBeNull()
  })
})

void alice
