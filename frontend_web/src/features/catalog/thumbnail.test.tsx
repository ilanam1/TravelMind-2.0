import { fireEvent, render, screen } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../../app/routes'
import { SessionProvider } from '../../auth/context'
import { createSession } from '../../auth/session'
import { api, credentials, draft, wireAuth } from '../../test/fixtures'
import { server } from '../../test/setup'

const base = '/trips/' + draft.id
const place = (id: string, name: string, extra = {}) => ({
  poi_id: id, name, distance_km: 1, category: 'sightseeing', country_code: 'FR', latitude: 48.8, longitude: 2.3,
  source_type: 'osm', osm_source_id: null, wv_source_id: null, ...extra,
})
const paris = { geonameid: '2988507', name: 'Paris', country_code: 'FR', admin1_code: '11', admin2_code: '75',
  timezone: 'Europe/Paris', population: null, destination_type: 'city', latitude: 48.86, longitude: 2.35 }

async function discover(results: unknown[], images: Record<string, unknown>, onImages = vi.fn()) {
  wireAuth()
  server.use(
    http.get(api + base, () => HttpResponse.json({ ...draft, destination: paris })),
    http.get(api + '/pois/search', () => HttpResponse.json({ results })),
    http.post(api + base + '/attraction-images', async ({ request }) => {
      const body = await request.json() as { poi_ids: string[] }
      onImages(body.poi_ids)
      return HttpResponse.json({ images: Object.fromEntries(body.poi_ids.map(id => [id, images[id] ?? { status: 'none' }])) })
    }),
  )
  const session = createSession()
  await session.authenticate('sign-in', credentials)
  render(<SessionProvider service={session}><RouterProvider router={createMemoryRouter(routes, { initialEntries: [base + '/discover'] })} /></SessionProvider>)
}

describe('attraction thumbnails', () => {
  it('batches visible attractions, labels placeholders and shows English-first names with the original', async () => {
    const onImages = vi.fn()
    await discover([
      place('a', 'Eiffel Tower'),
      place('b', 'Thip Samai', { local_name: 'ทิพย์สมัย', category: 'food_drink' }),
    ], {
      a: { status: 'resolved', thumbnail_url: 'https://upload.wikimedia.org/x/320px-Tower.jpg', page_url: 'https://commons.wikimedia.org/wiki/File:Tower.jpg',
        provider: 'Wikimedia Commons', author: 'Jane Doe', license: 'CC BY-SA 4.0', license_url: 'https://creativecommons.org/licenses/by-sa/4.0' },
    }, onImages)
    const photo = await screen.findByRole('img', { name: 'Photo of Eiffel Tower' })
    expect(photo).toHaveAttribute('loading', 'lazy')
    expect(photo.closest('[data-thumb]')).toHaveAttribute('data-thumb', 'photo')
    expect(await screen.findByRole('img', { name: /Food & drink category icon\. No photo available\./ }).then(node => node.closest('[data-thumb]')))
      .toHaveAttribute('data-thumb', 'placeholder')
    expect(screen.getByText('ทิพย์สมัย')).toBeInTheDocument()
    expect(onImages).toHaveBeenCalledTimes(1)
    expect(onImages.mock.calls[0]?.[0].sort()).toEqual(['a', 'b'])
  })

  it('falls back to the placeholder when the image URL is broken or the provider fails', async () => {
    await discover([place('a', 'Eiffel Tower'), place('b', 'Louvre')], {
      a: { status: 'resolved', thumbnail_url: 'https://upload.wikimedia.org/x/broken.jpg', page_url: 'https://commons.wikimedia.org/wiki/File:Tower.jpg', license: 'CC0' },
      b: { status: 'unavailable' },
    })
    fireEvent.error(await screen.findByRole('img', { name: 'Photo of Eiffel Tower' }))
    expect(await screen.findAllByRole('img', { name: /No photo available/ })).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: /^Add to draft/ })).toHaveLength(2)
  })
})
