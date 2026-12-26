
import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'

const owner = { id: '4fd09a97-bf1a-46a3-9c1d-dd83a7cc02a7', email: 'catalog@example.test', display_name: 'Robin', preferred_language: 'en' }
const trip = { id: '39a46ac1-d21a-4e31-a310-7b279c7fb49f', user_id: owner.id, title: 'Gallery weekend',
  status: 'draft', start_date: '2027-05-08', end_date: '2027-05-09', travelers_count: 2 }
const place = { geonameid: '2988507', name: 'Paris', country_code: 'FR', longitude: 2.3522, latitude: 48.8566,
  admin1_code: '11', admin2_code: '75', timezone: 'Europe/Paris' }
const revision = '8fae49d5-06f7-4491-9d45-a79a91723cc5'
const gallery = { poi_id: 'catalog:123', name: 'גלריה · Галерея', category: 'sightseeing', distance_km: 0.6,
  ranking_method: 'personalized', final_score: .81, distance_score: .8, unestablished_interests: [],
  matched_interests: [{ interest: 'museums_art', preference_origin: 'trip', evidence: { provider: 'osm' } }] }
const item = { poi_id: '11d7280c-6d3f-4af6-86a8-4e130426daa6', catalog_id: gallery.poi_id, poi_name: gallery.name, rating: 4 }

test('mobile discovery workspace, keyboard rating and accessible reset', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  let feedback: typeof item[] = []
  let revisionValue = revision
  let writes = 0
  let resets = 0
  const profile = () => ({ enabled: true, writable: true, revision: revisionValue, feedback, learned_interests: [] })
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const { pathname } = new URL(route.request().url())
    const request = route.request()
    if (pathname === '/api/auth/login') {
      await route.fulfill({ json: { access_token: 'fixture-only', refresh_token: 'fixture-refresh', expires_in: 3600 } })
      return
    }
    expect(request.headers().authorization).toBe('Bearer fixture-only')
    if (pathname === '/api/auth/me') await route.fulfill({ json: owner })
    else if (pathname === '/api/trips/' + trip.id) await route.fulfill({ json: trip })
    else if (pathname.endsWith('/preferences')) await route.fulfill({ json: { interests: { museums_art: 0 }, updated_at: '2027-04-01' },
      headers: { etag: '"revision-0"' } })
    else if (pathname.endsWith('/destinations/search')) await route.fulfill({ json: { results: [place] } })
    else if (pathname.endsWith('/recommendations')) await route.fulfill({ json: {
      trip_id: trip.id, destination: place, requested_method: 'personalized', applied_method: 'personalized',
      radius_km: 10, candidate_count: 1, result_count: 1, enrichment_status: 'matched', unsupported_interests: [],
      preferences: { interests: [{ interest: 'museums_art', origin: 'trip', weight: 3 }] },
      retrieval: { eligible_within_radius: 1 }, results: [gallery],
    } })
    else if (pathname.endsWith('/memory/feedback')) {
      expect(request.postDataJSON()).toEqual({ poi_id: gallery.poi_id, rating: 4, revision })
      writes += 1
      revisionValue = '884fd0e8-8b18-4c59-bb36-ea17a9829ab7'
      feedback = [item]
      await route.fulfill({ json: profile() })
    } else if (pathname.endsWith('/memory/reset')) {
      resets += 1
      expect(request.postDataJSON()).toEqual({ revision: revisionValue })
      feedback = []
      await route.fulfill({ json: profile() })
    } else if (pathname === '/api/memory') await route.fulfill({ json: profile() })
    else await route.abort()
  })
  await page.goto('/trips/' + trip.id + '/preferences')
  await page.getByLabel('Email address').fill(owner.email)
  await page.getByLabel('Password', { exact: true }).fill('mock-browser-fixture')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByLabel('Museums & art')).toHaveValue('0')
  await page.getByRole('link', { name: 'Recommendations' }).click()
  await page.getByLabel('Destination name').fill('Paris')
  await page.getByRole('button', { name: /Select Paris,/ }).click()
  await expect(page.getByRole('heading', { name: gallery.name })).toHaveAttribute('dir', 'auto')
  await page.getByText('Why this recommendation?', { exact: true }).click()
  await expect(page.getByText(/Trip preference.*Catalog evidence/)).toBeVisible()
  await page.getByRole('radio', { name: '4 out of 5' }).focus()
  await page.keyboard.press('Space')
  await page.getByRole('button', { name: 'Save rating' }).click()
  await expect(page.getByText('Saved rating 4/5')).toBeVisible()
  expect(writes).toBe(1)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  const scan = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze()
  expect(scan.violations.map(violation => ({ rule: violation.id, nodes: violation.nodes.map(node => node.target) }))).toEqual([])
  await page.getByRole('link', { name: 'Memory', exact: true }).click()
  const reset = page.getByRole('button', { name: 'Reset learned memory' })
  await reset.click()
  await expect(page.getByRole('dialog', { name: 'Reset learned memory?' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toBeHidden()
  await expect(reset).toBeFocused()
  expect(resets).toBe(0)
  await reset.click()
  await page.getByRole('button', { name: 'Clear ratings and learned interests' }).click()
  await expect(page.getByText('0 saved ratings')).toBeVisible()
  expect(resets).toBe(1)
})
