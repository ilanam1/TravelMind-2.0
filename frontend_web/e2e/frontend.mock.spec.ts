import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'

const account = { id: '01c179ee-2942-48c9-be8f-95c4811ec302', email: 'jordan@example.test', display_name: 'Jordan Rivera', preferred_language: 'en' }
const paris = {
  geonameid: '2988507', name: 'Paris', country_code: 'FR', admin1_code: '11', admin2_code: '75',
  latitude: 48.85, longitude: 2.35, timezone: 'Europe/Paris',
}
const texas = { ...paris, geonameid: '4717560', country_code: 'US', admin1_code: 'TX', admin2_code: '277',
  latitude: 33.66, longitude: -95.56, timezone: 'America/Chicago' }
const existing = {
  id: '29d662f6-c167-4d59-8ff8-abd36adeaffc',
  user_id: account.id, title: 'A coastal weekend', start_date: '2027-05-10', end_date: '2027-05-13',
  travelers_count: 2, status: 'draft', created_at: '2026-12-17T00:00:00Z', updated_at: '2026-12-17T00:00:00Z',
  destination: null as typeof paris | null,
}
const createdId = '6c260e8f-bef9-49f2-846f-fda7a122fc71'

async function fixture(page: Page) {
  const trips = [existing]
  let createCalls = 0
  let onboarding = { interests: {}, updated_at: existing.updated_at, onboarding_complete: false }
  await page.route(url => url.origin === 'http://127.0.0.1:5173' && url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    const { pathname } = new URL(request.url())
    if (pathname === '/api/auth/login') {
      expect(request.postDataJSON()).toEqual({ email: account.email, password: 'non-production-fixture' })
      await route.fulfill({ json: { access_token: 'demo-access', refresh_token: 'demo-refresh', expires_in: 3600 } })
    } else if (pathname === '/api/auth/refresh') {
      expect(request.postDataJSON()).toEqual({ refresh_token: 'demo-refresh' })
      await route.fulfill({ json: { access_token: 'demo-access', refresh_token: 'demo-refresh', expires_in: 3600 } })
    } else if (pathname === '/api/auth/signup') {
      await route.fulfill({ json: { confirmation_required: true, session: null } })
    } else {
      expect(request.headers().authorization).toBe('Bearer demo-access')
      if (pathname === '/api/auth/me') await route.fulfill({ json: account })
      else if (pathname === '/api/auth/logout') await route.fulfill({ status: 204 })
      else if (pathname === '/api/destinations/search') {
        const search = new URL(request.url()).searchParams
        expect(search.get('q')).toBe('Paris')
        expect(search.get('limit')).toBe('8')
        await route.fulfill({ json: { results: [paris, texas].map(place => ({ ...place, population: null, destination_type: 'city' })) } })
      } else if (pathname === '/api/trips' && request.method() === 'POST') {
        createCalls += 1
        const body = request.postDataJSON()
        const destination = [paris, texas].find(place => place.geonameid === body.destination_geonameid)
        if (!destination) throw new Error('Expected a known destination in the creation request')
        expect(body).toEqual({ title: 'Spring by rail', start_date: null, end_date: null, travelers_count: 3,
          destination_geonameid: destination.geonameid })
        const record = { ...existing, id: createdId, title: body.title, start_date: body.start_date,
          end_date: body.end_date, travelers_count: body.travelers_count, destination }
        trips.unshift(record)
        await route.fulfill({ status: 201, json: record })
      } else if (pathname === '/api/trips') await route.fulfill({ json: { results: trips } })
      else if (pathname === '/api/trips/' + createdId + '/preferences') {
        if (request.method() === 'PATCH') {
          const patch = request.postDataJSON()
          expect(request.headers()['if-match']).toBe('"revision"')
          expect(patch.onboarding_complete).toBe(true)
          onboarding = { ...onboarding, interests: patch.interests, onboarding_complete: true }
        }
        await route.fulfill({ json: onboarding, headers: { ETag: '"revision"' } })
      }
      else if (pathname.startsWith('/api/trips/')) {
        const trip = trips.find(entry => pathname.endsWith('/' + entry.id))
        await route.fulfill(trip ? { json: trip } : { status: 404, json: { error: { code: 'trip_not_found', message: 'Not found.' } } })
      } else await route.abort()
    }
  })
  return () => createCalls
}

async function login(page: Page) {
  await page.goto('/sign-in')
  await enterCredentials(page)
  await expect(page.getByRole('heading', { name: 'My trips' })).toBeVisible()
}

async function enterCredentials(page: Page) {
  await page.getByLabel('Email address').fill(account.email)
  await page.getByLabel('Password', { exact: true }).fill('non-production-fixture')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
}

async function accessible(page: Page) {
  const { violations } = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze()
  expect(violations.map(({ id, nodes }) => ({ id, targets: nodes.map(node => node.target) }))).toEqual([])
}

test('desktop sign-in, keyboard destination, owned trip read after refresh and logout', async ({ page }, info) => {
  const writes = await fixture(page)
  await page.goto('/trips')
  await expect(page).toHaveURL(/\/sign-in$/)
  await page.getByLabel('Email address').focus()
  await page.keyboard.press('Tab')
  await expect(page.getByLabel('Password', { exact: true })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(page.getByRole('button', { name: 'Show password' })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByLabel('Password', { exact: true })).toHaveAttribute('type', 'text')
  await accessible(page)
  await login(page)
  await expect(page.getByRole('heading', { name: existing.title })).toBeVisible()
  await accessible(page)
  await page.getByRole('link', { name: 'Create trip' }).click()
  await page.getByLabel('Trip name').fill('Spring by rail')
  await page.getByLabel('Travelers').fill('3')
  const destination = page.getByRole('combobox', { name: 'Destination' })
  await destination.fill('Paris')
  await expect(page.getByRole('option', { name: /^Paris France/ })).toBeVisible()
  await accessible(page)
  await page.screenshot({ path: info.outputPath('create-trip-desktop.png') })
  await destination.press('ArrowDown')
  await destination.press('Enter')
  await page.getByRole('button', { name: 'Create trip' }).click()
  await page.getByLabel('Nature', { exact: true }).selectOption('0')
  await page.getByRole('button', { name: 'Continue', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(createdId + '$'))
  await expect(page.getByRole('link', { name: 'Plan it myself' })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Smart AI Planning' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Spring by rail' })).toBeVisible()
  await expect(page.getByText('3 travelers', { exact: true })).toBeVisible()
  await expect(page.getByText('Paris, France', { exact: true }).first()).toBeVisible()
  expect(writes()).toBe(1)
  // Stage 6.27: a reload restores the session from the tab-scoped refresh token and keeps the route.
  expect(await page.evaluate(() => ({ local: localStorage.length, session: Object.values(sessionStorage) }))).toEqual({ local: 0, session: ['demo-refresh'] })
  await page.reload()
  await expect(page).toHaveURL(new RegExp(createdId + '$'))
  await expect(page.getByText('Paris, France', { exact: true }).first()).toBeVisible()
  await page.getByRole('link', { name: 'My trips', exact: true }).last().click()
  const tripCard = page.getByRole('article').filter({ has: page.getByRole('heading', { name: 'Spring by rail' }) })
  await expect(tripCard.getByText('Paris, France', { exact: true })).toBeVisible()
  await page.getByRole('link', { name: 'Open trip Spring by rail' }).click()
  await expect(page).toHaveURL(new RegExp(createdId + '$'))
  await expect(page.getByRole('definition').filter({ hasText: 'Paris, France' })).toBeVisible()
  await page.getByRole('button', { name: 'Account menu' }).click()
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page).toHaveURL(/\/sign-in$/)
  await expect(page.getByText('You’re signed out.')).toBeVisible()
  expect(await page.evaluate(() => ({ local: localStorage.length, session: sessionStorage.length }))).toEqual({ local: 0, session: 0 })
})

test('mobile Create Trip displays distinct Paris choices and keeps Texas on reopening', async ({ page }, info) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const writes = await fixture(page)
  await login(page)
  await page.getByRole('link', { name: 'Create trip' }).click()
  await page.getByLabel('Trip name').fill('Spring by rail')
  await page.getByLabel('Travelers').fill('3')
  await page.getByRole('combobox', { name: 'Destination' }).fill('Paris')
  await expect(page.getByRole('option', { name: /^Paris France/ })).toBeVisible()
  await expect(page.getByRole('option', { name: /^Paris United States.*TX/ })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.screenshot({ path: info.outputPath('create-trip-mobile.png') })
  await page.getByRole('option', { name: /^Paris United States.*TX/ }).click()
  await page.getByRole('button', { name: 'Create trip' }).click()
  await page.getByRole('button', { name: 'Skip', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(createdId + '$'))
  await expect(page.getByText('Paris, United States', { exact: true }).first()).toBeVisible()
  await page.getByRole('link', { name: 'My trips', exact: true }).last().click()
  const tripCard = page.getByRole('article').filter({ has: page.getByRole('heading', { name: 'Spring by rail' }) })
  await expect(tripCard.getByText('Paris, United States', { exact: true })).toBeVisible()
  await page.getByRole('link', { name: 'Open trip Spring by rail' }).click()
  await expect(page).toHaveURL(new RegExp(createdId + '$'))
  await expect(page.getByRole('definition').filter({ hasText: 'Paris, United States' })).toBeVisible()
  expect(writes()).toBe(1)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('mobile navigation maintains keyboard focus and reaches Account', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await fixture(page)
  await login(page)
  const menu = page.getByRole('button', { name: 'Open navigation' })
  await menu.click()
  const dialog = page.getByRole('dialog', { name: 'Navigation' })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Close menu' })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  await expect(menu).toBeFocused()
  await menu.click()
  await dialog.getByRole('link', { name: 'Account' }).click()
  await expect(page.getByRole('heading', { name: 'Account', exact: true })).toBeVisible()
  await expect(page.getByText(account.email, { exact: true }).last()).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await accessible(page)
})

test('tablet trip pages have no horizontal overflow at a narrow tablet width', async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 1024 })
  await fixture(page)
  await login(page)
  await page.getByRole('link', { name: 'Open trip ' + existing.title }).click()
  await expect(page.getByRole('heading', { name: existing.title })).toBeVisible()
  await expect(page.getByText('No saved destination')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await accessible(page)
})

test('register uses the confirmation-required state from the server', async ({ page }) => {
  await fixture(page)
  await page.goto('/register')
  await page.getByLabel('Email address').fill(account.email)
  await page.getByLabel('Password', { exact: true }).fill('non-production-fixture')
  await page.getByRole('button', { name: 'Create your account' }).click()
  await expect(page.getByRole('heading', { name: 'Check your email' })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Go to sign in' })).toBeVisible()
})
