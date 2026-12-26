import { mkdir } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { chooseParis } from './stage611e-helpers'
import type { Page } from '@playwright/test'

async function register(page: Page, email: string, password: string) {
  await page.goto('/register')
  await page.getByLabel('Email address').fill(email)
  await page.getByLabel('Password', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Create your account' }).click()
  await expect(page.getByRole('heading', { name: 'My trips' })).toBeVisible({ timeout: 12_000 })
}

async function signIn(page: Page, email: string, password: string) {
  await page.getByLabel('Email address').fill(email)
  await page.getByLabel('Password', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
}

async function signOut(page: Page) {
  await page.getByRole('button', { name: 'Account menu' }).click()
  const response = page.waitForResponse(res => res.url().endsWith('/api/auth/logout') && res.status() === 204)
  await page.getByRole('button', { name: 'Sign out' }).click()
  await response
  await expect(page).toHaveURL(/\/sign-in$/)
}

const capture = process.env.TRAVELMIND_QA_CAPTURE === '1'
async function screenshot(page: Page, name: string) {
  if (!capture) return
  await mkdir('qa/screenshots', { recursive: true })
  await page.screenshot({ path: 'qa/screenshots/' + name + '.jpg', type: 'jpeg', quality: 84, fullPage: true })
}

test('actual local signup, sign-in, owned dashboard, creation, RLS, reload and logout', async ({ page }) => {
  const suffix = randomUUID().slice(0, 8)
  const owner = 'tm611b-owner-' + suffix + '@example.test'
  const other = 'tm611b-other-' + suffix + '@example.test'
  const password = 'LocalQA-' + randomUUID()
  const title = 'Coastal rail weekend · QA ' + suffix
  console.info('Synthetic fixture run ' + suffix)
  await page.goto('/sign-in')
  await screenshot(page, 'sign-in-desktop')
  const started = performance.now()
  await register(page, owner, password)
  console.info('Synthetic owner registered for ' + suffix)
  const signupMs = Math.round(performance.now() - started)
  await expect(page.getByRole('heading', { name: 'No trips yet' })).toBeVisible()
  await signOut(page)
  const loginStart = performance.now()
  await signIn(page, owner, password)
  await expect(page.getByRole('heading', { name: 'No trips yet' })).toBeVisible()
  const loginMs = Math.round(performance.now() - loginStart)
  await page.getByRole('link', { name: 'Create trip' }).click()
  await page.getByLabel('Trip name').fill(title)
  await chooseParis(page)
  await page.getByLabel('Start date (optional)').fill('2027-05-08')
  await page.getByLabel('End date (optional)').fill('2027-05-12')
  await page.getByLabel('Travelers').fill('2')
  const post = page.waitForResponse(res => res.url().endsWith('/api/trips') && res.request().method() === 'POST')
  const createStart = performance.now()
  await page.getByRole('button', { name: 'Create trip' }).click()
  const created = await post
  expect(created.status()).toBe(201)
  expect((await created.json()).destination).toMatchObject({ geonameid: '2988507', country_code: 'FR', timezone: 'Europe/Paris' })
  await page.getByRole('button', { name: 'Skip', exact: true }).click()
  await expect(page.getByRole('link', { name: 'Plan it myself' })).toBeVisible()
  console.info('Synthetic trip created for ' + suffix)
  await expect(page.getByRole('heading', { name: title })).toBeVisible()
  await expect(page.getByText('Paris, France', { exact: true }).first()).toBeVisible()
  const createMs = Math.round(performance.now() - createStart)
  const tripURL = page.url()
  await page.getByRole('link', { name: 'My trips', exact: true }).last().click()
  await expect(page.getByRole('heading', { name: title })).toBeVisible()
  const tripCard = page.getByRole('article').filter({ has: page.getByRole('heading', { name: title }) })
  await expect(tripCard.getByText('Paris, France', { exact: true })).toBeVisible()
  await expect(page.getByText(/May 8.*12, 2027/)).toBeVisible()
  await screenshot(page, 'dashboard-desktop')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('button', { name: 'Open navigation' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await screenshot(page, 'dashboard-mobile')
  const backendTimings = await page.evaluate(() => performance.getEntriesByType('resource')
    .filter((entry): entry is PerformanceResourceTiming => entry instanceof PerformanceResourceTiming)
    .map(entry => ({ path: new URL(entry.name).pathname, ms: Math.round(entry.duration) }))
    .filter(entry => ['/api/auth/login', '/api/auth/me', '/api/trips'].includes(entry.path)))
  await page.getByRole('link', { name: 'Open trip ' + title }).click()
  await expect(page).toHaveURL(tripURL)
  await screenshot(page, 'trip-mobile')
  await page.reload()
  await expect(page).toHaveURL(/\/sign-in$/)
  await signIn(page, owner, password)
  await expect(page).toHaveURL(tripURL)
  await expect(page.getByText('Paris, France', { exact: true }).first()).toBeVisible()
  await signOut(page)

  await register(page, other, password)
  console.info('Synthetic second account registered for ' + suffix)
  await expect(page.getByRole('heading', { name: 'No trips yet' })).toBeVisible()
  await expect(page.getByText(title)).toHaveCount(0)
  await page.goto(tripURL)
  await expect(page).toHaveURL(/\/sign-in$/)
  const denied = page.waitForResponse(res => res.url().includes('/api/trips/') && res.status() === 404)
  await signIn(page, other, password)
  await denied
  await expect(page.getByRole('heading', { name: 'Trip unavailable' })).toBeVisible()
  await expect(page.getByText(title)).toHaveCount(0)
  await signOut(page)
  console.info(JSON.stringify({ fixture: suffix, accountsCreated: 2, tripsCreated: 1,
    firstSignupAndDashboardMs: signupMs, loginAndOwnedListMs: loginMs, createAndWorkspaceMs: createMs, backendTimings }))
})
