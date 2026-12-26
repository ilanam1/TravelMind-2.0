
import { randomUUID } from 'node:crypto'
import { mkdir } from 'node:fs/promises'
import { expect, test } from '@playwright/test'
import { chooseParis, openTripTool } from './stage611e-helpers'
import type { Page, Response } from '@playwright/test'
import type { components } from '../src/api/schema'

type Schema = components['schemas']
const response = (page: Page, suffix: string, method = 'GET') => page.waitForResponse(result =>
  new URL(result.url()).pathname.endsWith(suffix) && result.request().method() === method, { timeout: 40_000 })
async function read<T>(incoming: Promise<Response>): Promise<T> {
  const result = await incoming
  const data = await result.json() as T & { error?: { code?: string } }
  expect(result.ok(), new URL(result.url()).pathname + ' ' + result.status() + ' ' + (data.error?.code ?? '')).toBe(true)
  return data
}

async function capture(page: Page, name: string) {
  if (process.env.TRAVELMIND_QA_CAPTURE !== '1') return
  await mkdir('qa/screenshots', { recursive: true })
  await page.screenshot({ path: 'qa/screenshots/stage611d-' + name + '.jpg', type: 'jpeg', quality: 85 })
}

async function register(page: Page, email: string, password: string) {
  await page.goto('/register')
  await page.getByLabel('Email address').fill(email)
  await page.getByLabel('Password', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Create your account' }).click()
  await expect(page.getByRole('heading', { name: 'My trips' })).toBeVisible({ timeout: 15_000 })
}

test('real Paris optimizer, explicit approval replay, saved timeline and ownership', async ({ page, browser }) => {
  test.setTimeout(160_000)
  page.setDefaultTimeout(15_000)
  const suffix = randomUUID().slice(0, 8)
  const password = 'SyntheticPlanner-' + randomUUID()
  const title = 'Paris two-day walking plan · QA ' + suffix
  console.info('Synthetic Stage 6.11D run ' + suffix)
  await register(page, 'tm611d-owner-' + suffix + '@example.test', password)
  await page.getByRole('link', { name: 'Create trip' }).click()
  await page.getByLabel('Trip name').fill(title)
  await chooseParis(page)
  await page.getByLabel('Start date (optional)').fill('2027-05-08')
  await page.getByLabel('End date (optional)').fill('2027-05-10')
  await page.getByRole('button', { name: 'Create trip' }).click()
  await page.getByRole('button', { name: 'Skip', exact: true }).click()
  await expect(page.getByRole('link', { name: 'Plan it myself' })).toBeVisible()
  await expect(page.getByRole('heading', { name: title })).toBeVisible({ timeout: 15_000 })
  const tripUrl = page.url()

  await page.getByRole('link', { name: 'Preferences', exact: true }).click()
  await page.getByLabel('Museums & art').selectOption('4')
  const preference = response(page, '/preferences', 'PATCH')
  await page.getByRole('button', { name: 'Save preferences' }).click()
  await read<Schema['StoredPreferences']>(preference)
  await expect(page.getByText('Preferences saved.')).toBeVisible()

  const recommendation = response(page, '/recommendations', 'POST')
  await openTripTool(page, 'Recommendations')
  const recommendations = await read<Schema['RecommendationResponse']>(recommendation)
  expect(recommendations.preferences.interests).toContainEqual(expect.objectContaining({ interest: 'museums_art', origin: 'trip', weight: 4 }))
  expect(recommendations.results.length).toBeGreaterThan(0)

  await openTripTool(page, 'Planner')
  await expect(page.getByRole('heading', { name: 'Paris', exact: true })).toBeVisible()
  await page.getByLabel('Number of days').fill('2')
  for (const cap of await page.getByLabel('Maximum visits').all()) await cap.fill('1')
  await page.getByText('Attractions and advanced settings', { exact: true }).click()
  await page.getByLabel('Planning mode').selectOption('selected_visits')
  await page.getByLabel('Candidate limit').fill('8')
  const catalog = response(page, '/pois/search')
  await page.getByRole('button', { name: 'Find nearby catalog places' }).click()
  const places = await read<Schema['POISearchResponse']>(catalog)
  const expected = ['Shakespeare and Co.', 'Marché aux fleurs Reine-Elizabeth-II']
    .map(name => places.results.find(place => place.name === name))
  expect(expected.every(Boolean)).toBe(true)
  for (const item of expected) await page.getByLabel(item!.name, { exact: true }).selectOption('required')
  await page.getByRole('heading', { name: 'Plan your days' }).scrollIntoViewIfNeeded()
  await capture(page, 'planner-inputs')

  const proposed = response(page, '/planning/proposals', 'POST')
  const generateTime = performance.now()
  await page.getByRole('button', { name: 'Generate itinerary proposal' }).click()
  const proposal = await read<Schema['ProposalResponse']>(proposed)
  expect(proposal.approvable, proposal.proposal.outcome).toBe(true)
  expect(proposal.proposal.schedules.map(day => day.date)).toEqual(['2027-05-08', '2027-05-09'])
  expect(proposal.proposal.checks.some(check => check.status === 'violated')).toBe(false)
  expect(proposal.proposal.selected_visit_count).toBe(2)
  await expect(page.getByRole('heading', { name: 'Itinerary proposal', exact: true })).toBeVisible()
  await page.getByRole('button', { name: /Day 2.*May 9/ }).click()
  await expect(page.getByRole('heading', { name: 'May 9, 2027' }).last()).toBeVisible()
  await capture(page, 'proposal-preview')
  const generationMs = Math.round(performance.now() - generateTime)
  await page.getByRole('button', { name: 'Review approval' }).click({ timeout: 18_000 })
  const dialog = page.getByRole('dialog', { name: 'Approve this itinerary?' })
  if (proposal.acknowledgment_required) {
    await expect(dialog.getByRole('button', { name: 'Approve and save' })).toBeDisabled()
    await dialog.getByRole('checkbox').check()
  }
  await capture(page, 'approval-review')
  let firstBody: Schema['ApproveProposal'] | undefined
  let backendFirst = 0
  let attempts = 0
  await page.route('**/api/trips/*/planning/proposals/*/approve', async route => {
    attempts += 1
    const body = route.request().postDataJSON() as Schema['ApproveProposal']
    if (attempts === 1) {
      firstBody = body
      backendFirst = (await route.fetch({ timeout: 30_000, maxRetries: 0 })).status()
      await route.abort('failed')
    } else {
      expect(body).toEqual(firstBody)
      await route.continue()
    }
  })
  const approveTime = performance.now()
  await dialog.getByRole('button', { name: 'Approve and save' }).click()
  await expect(page.getByRole('button', { name: 'Retry same approval' })).toBeVisible({ timeout: 32_000 })
  expect(backendFirst).toBe(200)
  expect(firstBody?.input_sha256).toBe(proposal.proposal.input_sha256)
  const firstApprovalMs = Math.round(performance.now() - approveTime)
  expect(attempts).toBe(1)
  const savedPromise = response(page, '/approve', 'POST')
  const replayStarted = performance.now()
  await page.getByRole('button', { name: 'Retry same approval' }).click()
  const receipt = await read<Schema['ApprovalResponse']>(savedPromise)
  expect(receipt.replayed).toBe(true)
  expect(receipt.version.is_current).toBe(true)
  expect(receipt.version.version_number).toBe(1)
  expect(attempts).toBe(2)
  const replayMs = Math.round(performance.now() - replayStarted)
  await page.getByRole('link', { name: 'View saved itinerary' }).click({ timeout: 15_000 })
  await expect(page.getByText('Current approved itinerary', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Version history' })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Version 1', exact: true })).toBeVisible({ timeout: 20_000 })
  await capture(page, 'saved-itinerary')
  await page.getByRole('heading', { name: 'Version history' }).scrollIntoViewIfNeeded()
  await capture(page, 'version-history')
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.getByRole('heading', { name: 'Version 1', exact: true }).scrollIntoViewIfNeeded()
  await capture(page, 'itinerary-mobile')

  const status = response(page, '/agents/status')
  await page.getByRole('link', { name: 'Assistant', exact: true }).click()
  expect((await read<Schema['AgentAvailability']>(status)).status).toBe('disabled')
  await expect(page.getByRole('button', { name: 'Send message' })).toBeDisabled()
  await capture(page, 'assistant-disabled')
  const foreign = await browser.newPage({ baseURL: new URL(tripUrl).origin })
  try {
    const email = 'tm611d-other-' + suffix + '@example.test'
    await register(foreign, email, password)
    await foreign.goto(tripUrl + '/itinerary/' + receipt.version.id)
    await foreign.getByLabel('Email address').fill(email)
    await foreign.getByLabel('Password', { exact: true }).fill(password)
    await foreign.getByRole('button', { name: 'Sign in', exact: true }).click()
    await expect(foreign.getByRole('heading', { name: 'Trip unavailable' })).toBeVisible({ timeout: 15_000 })
    await expect(foreign.getByText('Current approved itinerary')).toHaveCount(0)
  } finally { await foreign.close() }

  console.info(JSON.stringify({ suffix, outcome: proposal.proposal.outcome, solver: proposal.proposal.solver_outcome,
    visits: proposal.proposal.selected_visit_count, travelMinutes: proposal.proposal.travel_minutes, generationMs,
    firstApprovalMs, replayMs, version: receipt.version.version_number, ownership: 'denied', provider: 'disabled' }))
})
