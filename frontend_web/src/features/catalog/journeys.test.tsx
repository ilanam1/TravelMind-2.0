
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { delay, http, HttpResponse } from 'msw'
import { act } from 'react'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../../app/routes'
import { SessionProvider } from '../../auth/context'
import { createSession } from '../../auth/session'
import { alice, api, bob, credentials, draft, reject, wireAuth } from '../../test/fixtures'
import { server } from '../../test/setup'
import { validDraftDate } from '../drafts/selection'
import { preferencePatch } from '../preferences/page'
import { catalogKeys, rankingFilter } from './model'
import type { Destination, Schema } from './model'

const base = '/trips/' + draft.id
const path = api + base
const paris: Destination = {
  geonameid: '2988507', name: 'Paris', country_code: 'FR', admin1_code: '11', admin2_code: '75',
  timezone: 'Europe/Paris', population: null, destination_type: 'city', latitude: 48.86, longitude: 2.35,
}
const parisTexas: Destination = { ...paris, geonameid: '4717560', country_code: 'US', timezone: 'America/Chicago' }
const porto: Destination = { ...paris, name: 'Porto', geonameid: '2735943', country_code: 'PT', longitude: -8.61 }
const version = '45e60b3a-dcad-4eb2-8a0c-f55f773a44a0'
const day = '76fcf7e2-5803-46ef-bf5c-211140faa150'
const canonical = '5514edae-c29d-4735-87bf-70ce49f32fb2'
const poi = { poi_id: 'catalog:trusted', name: 'מוזאון · Музей', distance_km: 1.25, category: 'sightseeing',
  country_code: 'FR', latitude: 48.8, longitude: 2.3, source_type: 'osm', osm_source_id: '123', wv_source_id: null }
const resolved = { interest: 'museums_art', origin: 'global', weight: 4 }
const rankItem = { ...poi, ranking_method: 'personalized', final_score: .64, distance_score: .38, matched_interests: [
  { interest: 'museums_art', preference_origin: 'global', evidence: { provider: 'osm' } },
], unestablished_interests: [] }
const revision = '91a43024-1d77-4e45-95d1-1073c1719f15'
const nextRevision = '67903f3a-c53f-44f0-b1b8-9588a9b2232c'
const blankMemory = { enabled: true, writable: true, revision, learned_interests: [], feedback: [] }
const rating = { poi_id: canonical, catalog_id: poi.poi_id, poi_name: poi.name, rating: 4 }
const savedMemory = { ...blankMemory, revision: nextRevision, feedback: [rating] }

async function launch(relative: string) {
  wireAuth()
  server.use(http.get(path, ({ request }) => request.headers.get('Authorization') === 'Bearer access-fixture'
    ? HttpResponse.json(draft) : reject(404, 'trip_not_found')))
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  const router = createMemoryRouter(routes, { initialEntries: [relative] })
  render(<SessionProvider service={session}><RouterProvider router={router} /></SessionProvider>)
  const user = userEvent.setup()
  const navigate = (url: string) => act(async () => { await router.navigate(url) })
  return { user, session, router, navigate }
}

const prefs = (values: Record<string, number>, etag: string) =>
  HttpResponse.json({ interests: values, updated_at: draft.updated_at }, { headers: { ETag: etag } })

function wireDestinations() {
  server.use(http.get(api + '/destinations/search', ({ request }) => {
    const params = new URL(request.url).searchParams
    return HttpResponse.json({ results: params.get('q') === 'Porto' ? [porto]
      : (params.get('country_code') === 'FR' ? [paris] : [paris, parisTexas]) })
  }))
}

async function selectPlace(user: ReturnType<typeof userEvent.setup>, name = 'Paris', id: string | null = paris.geonameid) {
  const input = await screen.findByLabelText('Destination name')
  await user.clear(input)
  await user.type(input, name)
  await user.click(await screen.findByRole('button', { name: new RegExp('Select ' + name + ',.*' + id) }))
}

function ranking(body: Schema['RecommendationRequest'], trip = draft.id) {
  return { trip_id: trip, destination: body.geonameid === porto.geonameid ? porto : paris,
    requested_method: body.method, applied_method: body.method, candidate_count: 2, result_count: 2,
    radius_km: body.radius_km, preferences: { interests: [resolved] }, retrieval: { eligible_within_radius: 2 },
    learned_ranking_adjusted: true, enrichment_status: 'matched', unsupported_interests: [],
    results: [{ ...rankItem, ranking_method: body.method }, { ...rankItem, poi_id: 'second:catalog', name: 'Second place', final_score: .95 }],
  }
}

describe('Stage 6.11C contract helpers', () => {
  it('sets explicit zero, unsets removed interests and leaves unchanged fields out of the patch', () => {
    expect(preferencePatch({ nature: 4, food: 2, shopping: 1 }, { nature: 0, food: 2 }))
      .toEqual({ interests: { nature: 0 }, unset_interests: ['shopping'] })
  })
  it('scopes resource keys and invalidations by account, session, trip and ranking method', () => {
    const scoped = catalogKeys(alice.id, 1)
    const body = { geonameid: 'a', radius_km: 2, limit: 2, method: 'personalized' as const }
    const key = scoped.recommendation(draft.id, body)
    expect(key).not.toEqual(scoped.recommendation('another', body))
    expect(key).not.toEqual(catalogKeys(bob.id, 1).recommendation(draft.id, body))
    expect(key).not.toEqual(catalogKeys(alice.id, 2).recommendation(draft.id, body))
    expect(rankingFilter(alice.id, 1, draft.id).queryKey).toEqual(key.slice(0, 5))
    expect(rankingFilter(alice.id, 1, draft.id, true).predicate({ queryKey: key })).toBe(true)
    expect(rankingFilter(alice.id, 1).predicate({ queryKey: scoped.recommendation(draft.id, { ...body, method: 'distance' }) })).toBe(false)
  })
  it('restricts draft dates to an owned draft with both bounds (including the edges)', () => {
    expect(validDraftDate(draft, draft.start_date!)).toBe(true)
    expect(validDraftDate(draft, draft.end_date!)).toBe(true)
    expect(validDraftDate(draft, '2026-12-24')).toBe(false)
    expect(validDraftDate({ ...draft, status: 'active' }, draft.start_date!)).toBe(false)
    expect(validDraftDate({ ...draft, end_date: null }, draft.start_date!)).toBe(false)
  })
})

describe('preferences and destination', () => {
  it('reads global values and submits an exact quoted revision with set and unset', async () => {
    const write = vi.fn()
    server.use(http.get(api + '/preferences', () => prefs({ food: 3, nature: 2 }, '"first-etag"')),
      http.patch(api + '/preferences', async ({ request }) => {
        write(request.headers.get('If-Match'), await request.json())
        return prefs({ nature: 0 }, '"second-etag"')
      }))
    const { user } = await launch('/account/preferences')
    await user.selectOptions(await screen.findByLabelText('Food'), '')
    await user.selectOptions(screen.getByLabelText('Nature'), '0')
    await user.click(screen.getByRole('button', { name: 'Save preferences' }))
    expect(await screen.findByText('Preferences saved.')).toBeVisible()
    expect(write).toHaveBeenCalledExactlyOnceWith('"first-etag"', { interests: { nature: 0 }, unset_interests: ['food'] })
    expect(screen.getByLabelText('Nature')).toHaveValue('0')
    expect(screen.getByLabelText('Food')).toHaveValue('')
  })

  it('loads current trip values on conflict and requires a fresh explicit save', async () => {
    let reads = 0
    const revisions: (string | null)[] = []
    server.use(http.get(path + '/preferences', () => ++reads === 1 ? prefs({ food: 3 }, '"old"') : prefs({ food: 3, nature: 4 }, '"new"')),
      http.patch(path + '/preferences', ({ request }) => {
        revisions.push(request.headers.get('If-Match'))
        return revisions.length === 1 ? reject(412, 'preference_revision_conflict') : prefs({ nature: 4, food: 0 }, '"saved"')
      }))
    const { user } = await launch(base + '/preferences')
    await user.selectOptions(await screen.findByLabelText('Food'), '0')
    await user.click(screen.getByRole('button', { name: 'Save preferences' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('changed before your update')
    await user.click(screen.getByRole('button', { name: 'Load latest and review' }))
    await screen.findByText(/Latest values loaded/)
    expect(revisions).toEqual(['"old"'])
    expect(screen.getByLabelText('Nature')).toHaveValue('4')
    expect(screen.getByLabelText('Food')).toHaveValue('0')
    await user.click(screen.getByRole('button', { name: 'Save preferences' }))
    await screen.findByText('Preferences saved.')
    expect(revisions).toEqual(['"old"', '"new"'])
  })

  it('debounces, abandons an obsolete request and selects an unambiguous GeoNames match', async () => {
    const calls: string[] = []
    let abandoned = false
    server.use(http.get(api + '/destinations/search', async ({ request }) => {
      const q = new URL(request.url).searchParams.get('q')!
      calls.push(q)
      if (q === 'Slow') {
        request.signal.addEventListener('abort', () => { abandoned = true })
        await delay(850)
        return HttpResponse.json({ results: [{ ...paris, name: 'Obsolete' }] })
      }
      return HttpResponse.json({ results: [paris, parisTexas] })
    }), http.get(api + '/pois/search', () => HttpResponse.json({ results: [] })))
    const { user } = await launch(base + '/discover')
    const input = await screen.findByLabelText('Destination name')
    await user.type(input, 'Slow')
    expect(calls).toEqual([])
    await waitFor(() => expect(calls).toEqual(['Slow']))
    await user.clear(input)
    await user.type(input, 'Paris')
    expect(await screen.findAllByRole('button', { name: /Select Paris,/ })).toHaveLength(2)
    await user.click(screen.getByRole('button', { name: /Select Paris, France/ }))
    await screen.findByRole('heading', { name: 'No nearby attractions' })
    expect(calls).toEqual(['Slow', 'Paris'])
    expect(abandoned).toBe(true)
    expect(screen.queryByText('Obsolete')).not.toBeInTheDocument()
  })

  it('applies typed radius/category filters and retains destination only for this trip and session', async () => {
    wireDestinations()
    const query = vi.fn()
    server.use(http.get(api + '/pois/search', ({ request }) => {
      const params = new URL(request.url).searchParams
      query(params.get('latitude'), params.get('radius_km'), params.getAll('category'))
      return HttpResponse.json({ results: [{ ...poi, category: null, source_type: null, osm_source_id: null }] })
    }))
    const { user, navigate, session } = await launch(base + '/discover')
    await selectPlace(user)
    expect(await screen.findByRole('heading', { name: poi.name })).toHaveAttribute('dir', 'auto')
    expect(screen.getByText('Category unavailable')).toBeVisible()
    await user.clear(screen.getByLabelText('Radius (km)'))
    await user.type(screen.getByLabelText('Radius (km)'), '3')
    await user.click(screen.getByRole('checkbox', { name: 'Sightseeing' }))
    await user.click(screen.getByRole('button', { name: 'Apply filters' }))
    await waitFor(() => expect(query).toHaveBeenLastCalledWith('48.86', '3', ['sightseeing']))
    const next = 'fba6bab1-75c3-4ebb-82d5-43af20863fd6'
    server.use(http.get(api + '/trips/' + next, () => HttpResponse.json({ ...draft, id: next })))
    await navigate('/trips/' + next + '/discover')
    expect(await screen.findByRole('heading', { name: 'Choose a destination' })).toBeVisible()
    await navigate(base + '/discover')
    expect(await screen.findByRole('heading', { name: 'Paris' })).toBeVisible()
    await act(async () => { await session.logout() })
    await act(async () => { await session.authenticate('sign-in', { ...credentials, email: bob.email! }) })
    await navigate(base + '/discover')
    expect(await screen.findByRole('heading', { name: 'Trip unavailable' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Paris' })).not.toBeInTheDocument()
  })
})

describe('ranking, ratings and selection', () => {
  it('preserves server order, renders grounded origin, and replaces data when the query changes', async () => {
    wireDestinations()
    const calls = vi.fn()
    server.use(http.get(api + '/memory', () => HttpResponse.json(blankMemory)),
      http.post(path + '/recommendations', async ({ request }) => {
        const body = await request.json() as Schema['RecommendationRequest']
        calls(body)
        if (body.geonameid === porto.geonameid) return reject(503, 'dataset_unavailable')
        return HttpResponse.json(ranking(body))
      }))
    const { user } = await launch(base + '/recommendations')
    await selectPlace(user)
    const first = await screen.findByRole('heading', { name: poi.name })
    const second = screen.getByRole('heading', { name: 'Second place' })
    expect(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    await user.click(screen.getAllByText('Why this recommendation?')[0]!)
    expect(screen.getAllByText(/Global preference/).length).toBeGreaterThan(0)
    expect(screen.getByText(/Results were balanced/)).toBeVisible()
    await user.selectOptions(screen.getByLabelText('Ranking'), 'distance')
    await user.click(screen.getByRole('button', { name: 'Apply filters' }))
    await screen.findByRole('heading', { name: 'Nearest first results' })
    expect(calls).toHaveBeenLastCalledWith(expect.objectContaining({ method: 'distance' }))
    await user.click(screen.getByRole('button', { name: 'Change destination' }))
    await selectPlace(user, 'Porto', porto.geonameid)
    expect(await screen.findByRole('heading', { name: 'Porto' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: poi.name })).not.toBeInTheDocument()
    expect(await screen.findByRole('alert', {}, { timeout: 3000 })).toHaveTextContent('temporarily unavailable')
  })

  it('serializes feedback, uses the current revision and invalidates personalized rankings after confirmation', async () => {
    wireDestinations()
    const calls = vi.fn()
    const ranks = vi.fn()
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    server.use(http.get(api + '/memory', () => HttpResponse.json(blankMemory)),
      http.post(path + '/recommendations', async ({ request }) => {
        ranks()
        return HttpResponse.json(ranking(await request.json() as Schema['RecommendationRequest']))
      }),
      http.put(path + '/memory/feedback', async ({ request }) => {
        calls(await request.json())
        await gate
        return HttpResponse.json(savedMemory)
      }))
    const { user } = await launch(base + '/recommendations')
    await selectPlace(user)
    const first = within((await screen.findByRole('heading', { name: poi.name })).closest('li.catalog-card')!)
    const second = within(screen.getByRole('heading', { name: 'Second place' }).closest('li.catalog-card')!)
    await user.click(await first.findByRole('radio', { name: '4 out of 5' }))
    await user.click(second.getByRole('radio', { name: '3 out of 5' }))
    const save = first.getByRole('button', { name: 'Save rating' })
    fireEvent.click(save)
    fireEvent.click(save)
    await waitFor(() => expect(second.getByRole('button', { name: 'Save rating' })).toBeDisabled())
    expect(first.queryByText('Rating saved.')).not.toBeInTheDocument()
    release()
    expect(await first.findByText('Saved rating 4/5')).toBeVisible()
    expect(calls).toHaveBeenCalledExactlyOnceWith({ revision, poi_id: poi.poi_id, rating: 4 })
    await waitFor(() => expect(ranks).toHaveBeenCalledTimes(2))
  })

  it('refreshes memory after a revision conflict without resending the write', async () => {
    let reads = 0
    const writes = vi.fn()
    server.use(http.get(api + '/memory', () => HttpResponse.json(++reads === 1 ? blankMemory : savedMemory)),
      http.put(api + '/memory/settings', ({ request }) => { writes(request.method); return reject(409, 'memory_revision_conflict') }))
    const { user } = await launch(base + '/memory')
    await user.click(await screen.findByRole('button', { name: 'Disable personalization' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Memory changed')
    expect(screen.getByText('1 saved rating')).toBeVisible()
    expect(writes).toHaveBeenCalledExactlyOnceWith('PUT')
  })

  it('keeps disabled ratings, only resets after confirmation, and represents read-only controls', async () => {
    let profile = savedMemory
    const reset = vi.fn()
    server.use(http.get(api + '/memory', () => HttpResponse.json(profile)),
      http.put(api + '/memory/settings', async ({ request }) => {
        expect(await request.json()).toEqual({ revision: nextRevision, enabled: false })
        profile = { ...profile, enabled: false, revision }
        return HttpResponse.json(profile)
      }),
      http.post(api + '/memory/reset', async ({ request }) => {
        reset(await request.json())
        profile = { ...profile, writable: false, feedback: [] }
        return HttpResponse.json(profile)
      }))
    HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', '') }
    HTMLDialogElement.prototype.close = function () { this.removeAttribute('open') }
    const { user } = await launch(base + '/memory')
    await user.click(await screen.findByRole('button', { name: 'Disable personalization' }))
    await screen.findByText('Personalization disabled')
    expect(screen.getByText('1 saved rating')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Reset learned memory' }))
    const dialog = screen.getByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Keep my ratings' }))
    expect(reset).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Reset learned memory' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Clear ratings and learned interests' }))
    await screen.findByText('Learned memory reset.')
    expect(reset).toHaveBeenCalledExactlyOnceWith({ revision })
    expect(screen.getByRole('button', { name: 'Enable personalization' })).toBeDisabled()
  })

  it('uses server draft and day IDs, preserves catalog identity and avoids duplicate submissions', async () => {
    wireDestinations()
    const init = vi.fn()
    const select = vi.fn()
    server.use(http.get(api + '/pois/search', () => HttpResponse.json({ results: [poi] })),
      http.post(path + '/itinerary/draft', async ({ request }) => {
        init(await request.json())
        return HttpResponse.json({ trip_id: draft.id, version_id: version, day_id: day, trip_date: draft.start_date })
      }), http.post(path + '/itinerary/selections', async ({ request }) => {
        select(await request.json())
        return HttpResponse.json({ id: 'item', trip_id: draft.id, version_id: version, day_id: day, poi_id: canonical })
      }))
    const { user } = await launch(base + '/discover')
    await selectPlace(user)
    const button = await screen.findByRole('button', { name: /^Add to draft/ })
    fireEvent.click(button)
    fireEvent.click(button)
    expect(await screen.findByRole('button', { name: /^Saved to draft/ })).toBeDisabled()
    expect(init).toHaveBeenCalledExactlyOnceWith({ trip_date: draft.start_date })
    expect(select).toHaveBeenCalledExactlyOnceWith({ day_id: day, version_id: version, poi_id: poi.poi_id })
  })

  it('shows only items whose versions are confirmed to be drafts', async () => {
    const archived = 'historical-version'
    const row = { trip_id: draft.id, trip_date: draft.start_date, day_id: day, poi_id: canonical }
    server.use(http.get(path + '/itinerary/items/display', () => HttpResponse.json({ results: [
      { ...row, id: 'item-one', version_id: version, poi_name: poi.name, version_number: 2 },
      { ...row, id: 'item-two', version_id: archived, poi_name: 'Previously approved', version_number: 1 },
    ] })), http.get(path + '/itinerary/versions', () => HttpResponse.json({ results: [
      { id: version, trip_id: draft.id, status: 'draft' }, { id: archived, trip_id: draft.id, status: 'active' },
    ] })))
    await launch(base + '/draft')
    expect(await screen.findByText(poi.name)).toBeVisible()
    expect(screen.queryByText('Previously approved')).not.toBeInTheDocument()
  })

  it('keeps an unconfirmed selection out of saved state and directs the user to draft review', async () => {
    wireDestinations()
    const attempts = vi.fn()
    server.use(http.get(api + '/pois/search', () => HttpResponse.json({ results: [poi] })),
      http.post(path + '/itinerary/draft', () => HttpResponse.json({
        trip_id: draft.id, version_id: version, day_id: day, trip_date: draft.start_date,
      })),
      http.post(path + '/itinerary/selections', () => {
        attempts()
        return reject(503, 'draft_write_unconfirmed')
      }))
    const { user } = await launch(base + '/discover')
    await selectPlace(user)
    const add = await screen.findByRole('button', { name: /^Add to draft/ })
    await user.click(add)
    expect(await screen.findByRole('alert')).toHaveTextContent('could not be confirmed')
    expect(screen.getByRole('link', { name: 'Review the draft' })).toHaveAttribute('href', base + '/draft')
    expect(add).toBeDisabled()
    expect(attempts).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(/Selection saved for/)).not.toBeInTheDocument()
  })

  it('falls back to the exact draft item read if named display is unavailable', async () => {
    const requestedVersion = vi.fn()
    server.use(http.get(path + '/itinerary/items/display', () => reject(503, 'database_unavailable')),
      http.get(path + '/itinerary/versions', () => HttpResponse.json({ results: [
        { id: version, trip_id: draft.id, status: 'draft', version_number: 2 },
      ] })),
      http.get(path + '/itinerary/items', ({ request }) => {
        requestedVersion(new URL(request.url).searchParams.get('version_id'))
        return HttpResponse.json({ results: [{
          id: 'item-one', trip_id: draft.id, version_id: version, day_id: day, poi_id: canonical,
        }] })
      }))
    await launch(base + '/draft')
    expect(await screen.findByText('Attraction name unavailable')).toBeVisible()
    expect(screen.getByText(/Full draft details could not be loaded/)).toBeVisible()
    expect(requestedVersion).toHaveBeenCalledExactlyOnceWith(version)
  })

  it('preserves a pending draft operation across routes and retries only the exact uncertain selection', async () => {
    wireDestinations()
    const init = vi.fn()
    const select = vi.fn()
    let release!: () => void
    const held = new Promise<void>(resolve => { release = resolve })
    const result = { id: 'saved', trip_id: draft.id, version_id: version, day_id: day, poi_id: canonical }
    let wasSaved = false
    server.use(http.get(api + '/pois/search', () => HttpResponse.json({ results: [poi] })),
      http.get(path + '/itinerary/items/display', () => HttpResponse.json({ results: wasSaved
        ? [{ ...result, poi_name: poi.name, trip_date: draft.start_date }] : [] })),
      http.get(path + '/itinerary/versions', () => HttpResponse.json({ results: [
        { id: version, trip_id: draft.id, status: 'draft', version_number: 1 },
      ] })),
      http.post(path + '/itinerary/draft', () => {
        init()
        return HttpResponse.json({ trip_id: draft.id, version_id: version, day_id: day, trip_date: draft.start_date })
      }), http.post(path + '/itinerary/selections', async ({ request }) => {
        select(await request.json())
        if (select.mock.calls.length === 1) { await held; return reject(503, 'draft_write_unconfirmed') }
        wasSaved = true
        return HttpResponse.json(result)
      }))
    const { user, navigate } = await launch(base + '/discover')
    await selectPlace(user)
    await user.click(await screen.findByRole('button', { name: /^Add to draft/ }))
    await waitFor(() => expect(select).toHaveBeenCalledTimes(1))
    await navigate(base)
    await navigate(base + '/discover')
    expect(await screen.findByRole('button', { name: /^Add to draft/ })).toBeDisabled()
    release()
    await screen.findByText(/could not be confirmed/)
    await navigate(base + '/draft')
    const retry = await screen.findByRole('button', { name: 'Retry same draft selection' })
    await waitFor(() => expect(retry).toBeEnabled())
    expect(select).toHaveBeenCalledTimes(1)
    await user.click(retry)
    await waitFor(() => expect(select).toHaveBeenCalledTimes(2))
    expect(select.mock.calls[0]).toEqual(select.mock.calls[1])
    expect(init).toHaveBeenCalledTimes(1)
  })
})
