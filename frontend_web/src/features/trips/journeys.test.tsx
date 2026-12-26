import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { delay, http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../../app/routes'
import { SessionProvider } from '../../auth/context'
import { createSession } from '../../auth/session'
import { alice, api, bob, credentials, draft, reject, wireAuth } from '../../test/fixtures'
import { server } from '../../test/setup'
import type { Destination } from '../catalog/model'
import { tripKeys, tripPath } from './data'
import { tripDates } from './format'

const paris: Destination = { geonameid: '2988507', name: 'Paris', country_code: 'FR', admin1_code: '11',
  admin2_code: '75', latitude: 48.85, longitude: 2.35, timezone: 'Europe/Paris', population: null, destination_type: 'city' }
const texas: Destination = { ...paris, geonameid: '4717560', country_code: 'US', admin1_code: 'TX',
  latitude: 33.66, longitude: -95.56, timezone: 'America/Chicago' }
const savedTrip = { ...draft, destination: paris }

function wirePlaces() {
  server.use(http.get(api + '/destinations/search', () => HttpResponse.json({ results: [paris, texas] })))
}

async function chooseParis(user: ReturnType<typeof userEvent.setup>) {
  await user.type(await screen.findByRole('combobox', { name: 'Destination' }), 'Paris')
  await user.click(await screen.findByRole('option', { name: /Paris France/ }))
}

function renderRoute(path: string, session = createSession()) {
  const router = createMemoryRouter(routes, { initialEntries: [path] })
  render(<SessionProvider service={session}><RouterProvider router={router} /></SessionProvider>)
  return { router, user: userEvent.setup() }
}

async function signIn(user: ReturnType<typeof userEvent.setup>, email = credentials.email) {
  await user.type(await screen.findByLabelText('Email address'), email)
  await user.type(screen.getByLabelText('Password', { exact: true }), credentials.password)
  await user.click(screen.getByRole('button', { name: /^Sign in$/ }))
}

async function privateRoute(path: string) {
  wireAuth()
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  return renderRoute(path, session)
}

describe('TravelMind routes', () => {
  it('redirects protected routes and shows a useful login error', async () => {
    wireAuth()
    const { router, user } = renderRoute('/trips')
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/sign-in')
    await user.type(screen.getByLabelText('Email address'), credentials.email)
    await user.type(screen.getByLabelText('Password', { exact: true }), 'wrong-password')
    await user.click(screen.getByRole('button', { name: /^Sign in$/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent('did not match')
  })

  it('shows confirmation guidance instead of opening a private route', async () => {
    server.use(http.post(api + '/auth/signup', async ({ request }) => {
      expect(await request.json()).toEqual({ ...credentials, first_name: 'Dana', last_name: 'Cohen-Levi' })
      return HttpResponse.json({ confirmation_required: true, session: null })
    }))
    const { user } = renderRoute('/register')
    await user.type(await screen.findByLabelText('First name'), ' Dana ')
    await user.type(screen.getByLabelText('Last name'), 'Cohen-Levi')
    await user.type(screen.getByLabelText('Email address'), credentials.email)
    await user.type(screen.getByLabelText('Password', { exact: true }), credentials.password)
    await user.type(screen.getByLabelText('Confirm password'), credentials.password)
    await user.click(screen.getByRole('button', { name: 'Create your account' }))
    expect(await screen.findByRole('heading', { name: 'Check your email' })).toBeVisible()
    expect(screen.getByRole('link', { name: 'Go to sign in' })).toBeVisible()
  })

  it('keeps loading distinct from the empty list', async () => {
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    server.use(http.get(api + '/trips', async () => {
      await gate
      return HttpResponse.json({ results: [] })
    }))
    await privateRoute('/trips')
    expect(await screen.findByRole('status', { name: 'Loading trips' })).toBeVisible()
    release()
    expect(await screen.findByRole('heading', { name: 'No trips yet' })).toBeVisible()
  })

  it('shows service failure and keeps dashboard navigation available', async () => {
    server.use(http.get(api + '/trips', () => reject(503, 'database_unavailable')))
    await privateRoute('/trips')
    expect(await screen.findByRole('alert', {}, { timeout: 3_000 })).toHaveTextContent('temporarily unavailable')
    expect(screen.getByRole('link', { name: 'Create trip' })).toBeVisible()
  })

  it('scopes dashboard data to the current account through logout and a second login', async () => {
    wireAuth()
    server.use(http.get(api + '/trips', ({ request }) => HttpResponse.json({
      results: request.headers.get('Authorization') === 'Bearer access-fixture' ? [draft] : [],
    })))
    const { user } = renderRoute('/trips')
    await signIn(user)
    expect(await screen.findByRole('heading', { name: draft.title })).toBeVisible()
    await user.click(screen.getByLabelText('Account menu'))
    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.queryByText(draft.title)).not.toBeInTheDocument()
    await signIn(user, bob.email!)
    expect(await screen.findByRole('heading', { name: 'No trips yet' })).toBeVisible()
    expect(screen.queryByText(draft.title)).not.toBeInTheDocument()
    expect(tripKeys(alice.id, 1).list).not.toEqual(tripKeys(bob.id, 1).list)
    expect(tripKeys(alice.id, 1).detail(draft.id)).not.toEqual(tripKeys(alice.id, 2).detail(draft.id))
  })

  it('validates empty names, reversed dates and traveler bounds before posting', async () => {
    const post = vi.fn()
    server.use(http.post(api + '/trips', () => { post(); return HttpResponse.json(draft, { status: 201 }) }))
    const { user } = await privateRoute('/trips/new')
    const submit = await screen.findByRole('button', { name: 'Create trip' })
    fireEvent.change(screen.getByLabelText('Start date (optional)'), { target: { value: '2026-12-23' } })
    fireEvent.change(screen.getByLabelText('End date (optional)'), { target: { value: '2026-12-20' } })
    fireEvent.change(screen.getByLabelText('Travelers'), { target: { value: '0' } })
    await user.click(submit)
    expect(screen.getByText('Enter a trip name of up to 200 characters.')).toBeVisible()
    expect(screen.getByText('Choose a destination from the search results.')).toBeVisible()
    expect(screen.getByText('Choose an end date on or after the start date.')).toBeVisible()
    expect(screen.getByText('Enter a whole number between 1 and 2,147,483,647.')).toBeVisible()
    expect(post).not.toHaveBeenCalled()
  })

  it('coalesces duplicate submissions and navigates on a confirmed creation', async () => {
    wirePlaces()
    const post = vi.fn()
    server.use(http.post(api + '/trips', async ({ request }) => {
      post(await request.json())
      await delay(50)
      return HttpResponse.json(savedTrip, { status: 201 })
    }), http.get(api + '/trips/' + draft.id + '/preferences', () =>
      HttpResponse.json({ interests: {}, updated_at: draft.updated_at }, { headers: { ETag: '"revision"' } })))
    const { user, router } = await privateRoute('/trips/new')
    const button = await screen.findByRole('button', { name: 'Create trip' })
    await user.type(screen.getByLabelText('Trip name'), draft.title)
    await chooseParis(user)
    fireEvent.submit(button.closest('form')!)
    fireEvent.submit(button.closest('form')!)
    expect(await screen.findByRole('heading', { name: draft.title })).toBeVisible()
    expect(post.mock.calls).toEqual([[{ title: draft.title, travelers_count: 1, start_date: null, end_date: null,
      destination_geonameid: paris.geonameid }]])
    expect(screen.getByText('Paris, France')).toBeVisible()
    expect(router.state.location.pathname).toBe(tripPath(draft.id) + '/onboarding')
  })

  it.each([502, 'network'])('offers owned-list reconciliation after an uncertain %s submission', async failure => {
    wirePlaces()
    const post = vi.fn()
    server.use(
      http.post(api + '/trips', () => { post(); return failure === 'network' ? HttpResponse.error() : reject(502, 'unconfirmed') }),
      http.get(api + '/trips', () => HttpResponse.json({ results: [draft] })),
    )
    const { user } = await privateRoute('/trips/new')
    await user.type(await screen.findByLabelText('Trip name'), draft.title)
    await chooseParis(user)
    await user.click(screen.getByRole('button', { name: 'Create trip' }))
    expect(await screen.findByText('The server did not confirm creation.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Create trip' })).toBeDisabled()
    await user.click(screen.getByRole('link', { name: 'Review My trips' }))
    expect(await screen.findByRole('heading', { name: draft.title })).toBeVisible()
    expect(post).toHaveBeenCalledTimes(1)
  })

  it('debounces queries and discards a stale response while handling empty and unavailable searches', async () => {
    let release!: () => void
    const held = new Promise<void>(resolve => { release = resolve })
    const search = vi.fn()
    server.use(http.get(api + '/destinations/search', async ({ request }) => {
      const term = new URL(request.url).searchParams.get('q')
      search(term)
      if (term === 'Paris') {
        await held
        return HttpResponse.json({ results: [paris] })
      }
      if (term === 'Error') return reject(400, 'bad_search')
      return HttpResponse.json({ results: [] })
    }))
    const { user } = await privateRoute('/trips/new')
    const field = await screen.findByRole('combobox', { name: 'Destination' })
    await user.type(field, 'Paris')
    expect(search).not.toHaveBeenCalled()
    expect(screen.getByText('Searching destinations')).toBeVisible()
    await waitFor(() => expect(search).toHaveBeenCalledExactlyOnceWith('Paris'))
    fireEvent.change(field, { target: { value: 'Unknown' } })
    expect(await screen.findByText('No usable destinations match this search.')).toBeVisible()
    release()
    expect(screen.queryByRole('option')).not.toBeInTheDocument()
    fireEvent.change(field, { target: { value: 'Error' } })
    expect(await screen.findByRole('alert')).toHaveTextContent('Destination search is temporarily unavailable.')
    expect(search.mock.calls).toEqual([['Paris'], ['Unknown'], ['Error']])
  })

  it('selects between two cities by keyboard, clears a choice and rejects edited labels', async () => {
    wirePlaces()
    const post = vi.fn()
    server.use(http.post(api + '/trips', async ({ request }) => {
      post(await request.json())
      return reject(422, 'invalid_trip_destination')
    }))
    const { user, router } = await privateRoute('/trips/new')
    await user.type(await screen.findByLabelText('Trip name'), draft.title)
    const field = screen.getByRole('combobox', { name: 'Destination' })
    await user.type(field, 'Paris')
    expect(await screen.findByRole('option', { name: /United States.*TX/ })).toBeVisible()
    await user.keyboard('{ArrowDown}{ArrowDown}{Enter}')
    expect(field).toHaveValue('Paris')
    expect(screen.getByText(/United States.*TX/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Create trip' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('This destination is unavailable.')
    expect(router.state.location.pathname).toBe('/trips/new')
    expect(post).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ destination_geonameid: texas.geonameid }))
    await user.click(screen.getByRole('button', { name: 'Clear destination' }))
    expect(field).toHaveValue('')
    await chooseParis(user)
    await user.type(field, 'x')
    await user.click(screen.getByRole('button', { name: 'Create trip' }))
    expect(screen.getByText('Choose a destination from the search results.')).toBeVisible()
    expect(post).toHaveBeenCalledTimes(1)
  })

  it.each([null, { ...draft, user_id: bob.id }])('shows an unavailable trip without foreign metadata', async body => {
    server.use(http.get(api + '/trips/:id', () => body ? HttpResponse.json(body) : reject(404, 'trip_not_found')))
    await privateRoute('/trips/' + draft.id)
    expect(await screen.findByRole('heading', { name: 'Trip unavailable' })).toBeVisible()
    expect(screen.queryByText(draft.title)).not.toBeInTheDocument()
  })

  it('keeps floating calendar dates on their original day', () => {
    expect(tripDates({ start_date: '2026-12-19', end_date: null }, 'en-US')).toBe('From Dec 19, 2026')
    expect(tripDates({ start_date: null, end_date: null }, 'en-US')).toBe('Dates flexible')
    expect(tripDates({ start_date: draft.start_date, end_date: draft.end_date }, 'en-US')).toMatch(/19.*23.*2026/)
  })

  it('preserves a safe owned-trip deep link through sign-in', async () => {
    wireAuth()
    server.use(http.get(api + '/trips/:id', () => HttpResponse.json(draft)))
    const { user, router } = renderRoute(tripPath(draft.id))
    await signIn(user)
    await waitFor(() => expect(router.state.location.pathname).toBe(tripPath(draft.id)))
    expect(await screen.findByRole('heading', { name: draft.title })).toBeVisible()
    expect(screen.getByText('No saved destination')).toBeVisible()
  })
})
