
import { mkdir } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'
import type { Page, Response } from '@playwright/test'
import type { components } from '../src/api/schema'
import { chooseParis, openTripTool } from './stage611e-helpers'

type Profile = components['schemas']['MemoryProfile']
type Ranking = components['schemas']['RecommendationResponse']
type ApiPath = { suffix: string; method?: string }

const responseFor = (page: Page, { suffix, method = 'GET' }: ApiPath) => page.waitForResponse(response =>
  new URL(response.url()).pathname.startsWith('/api/') &&
  new URL(response.url()).pathname.endsWith(suffix) && response.request().method() === method)

async function confirmed<T>(response: Response): Promise<T> {
  expect(response.ok(), new URL(response.url()).pathname + ' response').toBe(true)
  return await response.json() as T
}
async function register(page: Page, email: string, password: string) {
  await page.goto('/register')
  await page.getByLabel('Email address').fill(email)
  await page.getByLabel('Password', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Create your account' }).click()
  await expect(page.getByRole('heading', { name: 'My trips' })).toBeVisible()
}

async function capture(page: Page, name: string) {
  if (process.env.TRAVELMIND_QA_CAPTURE !== '1') return
  await mkdir('qa/screenshots', { recursive: true })
  await page.screenshot({ path: 'qa/screenshots/stage611c-' + name + '.jpg', type: 'jpeg', quality: 85 })
}

test('real catalog, revision writes, learning, saved draft and account isolation', async ({ page, browser }) => {
  test.setTimeout(115_000)
  const suffix = randomUUID().slice(0, 8)
  const password = 'SyntheticLocal-' + randomUUID()
  const title = 'Paris gallery weekend · QA ' + suffix
  console.info('Synthetic Stage 6.11C run ' + suffix)
  await register(page, 'tm611c-owner-' + suffix + '@example.test', password)
  await page.getByRole('link', { name: 'Account', exact: true }).click()
  await expect(page.getByText('tm611c-owner-' + suffix + '@example.test', { exact: true }).last()).toBeVisible()
  await page.getByRole('link', { name: 'Manage global preferences' }).click()
  const museum = page.getByLabel('Museums & art')
  await museum.selectOption('4')
  const globalWrite = responseFor(page, { suffix: '/preferences', method: 'PATCH' })
  await page.getByRole('button', { name: 'Save preferences' }).click()
  expect((await globalWrite).ok()).toBe(true)
  await expect(page.getByText('Preferences saved.')).toBeVisible()
  await capture(page, 'preferences-desktop')

  await page.getByRole('link', { name: 'My trips', exact: true }).click()
  await page.getByRole('link', { name: 'Create trip' }).click()
  await page.getByLabel('Trip name').fill(title)
  await chooseParis(page)
  await page.getByLabel('Start date (optional)').fill('2027-05-08')
  await page.getByLabel('End date (optional)').fill('2027-05-10')
  await page.getByRole('button', { name: 'Create trip' }).click()
  await page.getByRole('button', { name: 'Skip', exact: true }).click()
  await expect(page.getByRole('link', { name: 'Plan it myself' })).toBeVisible()
  await expect(page.getByRole('heading', { name: title })).toBeVisible()
  const tripUrl = page.url()
  await page.getByRole('link', { name: 'Preferences', exact: true }).click()
  await page.getByLabel('Museums & art').selectOption('0')
  await page.getByRole('button', { name: 'Save preferences' }).click()
  await expect(page.getByText('Preferences saved.')).toBeVisible()

  await openTripTool(page, 'Discover')
  await expect(page.getByRole('heading', { name: 'Paris', exact: true })).toBeVisible()
  await expect(page.getByRole('article').first()).toBeVisible()
  await capture(page, 'discovery-desktop')
  const item = page.getByRole('article').first()
  const name = await item.getByRole('heading').innerText()
  const selected = responseFor(page, { suffix: '/itinerary/selections', method: 'POST' })
  await item.getByRole('button', { name: /^Add to draft:/ }).click()
  expect((await selected).ok()).toBe(true)
  await expect(page.getByText('Selection saved for May 8, 2027.')).toBeVisible()
  await expect(item.getByRole('button', { name: /^Saved to draft:/ })).toBeDisabled()
  const displayRead = responseFor(page, { suffix: '/itinerary/items/display' })
  const versionRead = responseFor(page, { suffix: '/itinerary/versions' })
  await openTripTool(page, 'Draft selections')
  const display = await confirmed<components['schemas']['ItineraryDisplayResponse']>(await displayRead)
  const versions = await confirmed<components['schemas']['VersionList']>(await versionRead)
  expect(versions.results.some(version => version.status === 'draft' && display.results.some(item => item.version_id === version.id))).toBe(true)
  await expect(page.getByRole('heading', { name: 'Saved draft selections' })).toBeVisible({ timeout: 15_000 })
  await expect(page.getByText(name, { exact: true })).toBeVisible()
  await capture(page, 'draft-desktop')

  const initial = responseFor(page, { suffix: '/recommendations', method: 'POST' })
  await openTripTool(page, 'Recommendations')
  const before = await confirmed<Ranking>(await initial)
  expect(before.destination.geonameid).toBe('2988507')
  expect(before.destination_scope).toBe('trip')
  expect(before.preferences.interests.find(row => row.interest === 'museums_art')).toMatchObject({ origin: 'trip', weight: 0 })
  expect(before.results.length).toBeGreaterThan(0)
  await expect(page.getByRole('heading', { name: before.results[0]!.name }).first()).toBeVisible()

  for (const category of ['Accommodation', 'Activities', 'Food & drink', 'Nature', 'Nightlife', 'Sightseeing', 'Visitor services'])
    await page.getByRole('checkbox', { name: category, exact: true }).check()
  await page.getByLabel('Result limit').fill('16')
  const narrowedResponse = responseFor(page, { suffix: '/recommendations', method: 'POST' })
  await page.getByRole('button', { name: 'Apply filters' }).click()
  const narrowed = await confirmed<Ranking>(await narrowedResponse)
  const rated = narrowed.results.filter(row => row.feature_profile.features.some(feature => feature.interest === 'shopping')).slice(0, 2)
  expect(rated).toHaveLength(2)
  let profile: Profile | undefined
  let updatedRanking = narrowed
  for (const target of rated) {
    const form = page.locator('.catalog-card').filter({ has: page.getByRole('heading', { name: target.name, exact: true }) }).first()
    await form.getByRole('radio', { name: '5 out of 5' }).focus()
    await page.keyboard.press('Space')
    const save = responseFor(page, { suffix: '/memory/feedback', method: 'PUT' })
    const rerank = responseFor(page, { suffix: '/recommendations', method: 'POST' })
    await form.getByRole('button', { name: 'Save rating' }).click()
    const feedbackResponse = await save
    const sent = feedbackResponse.request().postDataJSON() as { revision: string; poi_id: string }
    expect(sent.poi_id).toBe(target.poi_id)
    if (profile) expect(sent.revision).toBe(profile.revision)
    profile = await confirmed<Profile>(feedbackResponse)
    expect(profile.revision).not.toBe(sent.revision)
    await expect(form.getByText('Saved rating 5/5')).toBeVisible()
    updatedRanking = await confirmed<Ranking>(await rerank)
  }
  expect(profile?.feedback).toHaveLength(2)
  const learned = profile?.learned_interests.find(row => row.interest === 'shopping')
  expect(learned?.feedback_count).toBe(2)
  expect(learned?.weight ?? 0).toBeGreaterThan(0)
  const summarize = (result: Ranking) => ({
    candidates: result.candidate_count, appliedMethod: result.applied_method, learned: result.learned_personalization_applied,
    shopping: result.preferences.interests.find(row => row.interest === 'shopping')?.origin,
    topThree: result.results.slice(0, 3).map(row => ({ name: row.name, score: row.final_score })),
  })
  console.info(JSON.stringify({ fixture: suffix, destination: before.destination.geonameid,
    initialResults: before.result_count, initialCandidates: before.candidate_count, shoppingFeedbacks: learned?.feedback_count,
    learnedShoppingWeight: learned?.weight, evidenceStrength: learned?.evidence_strength,
    beforeSameFilters: summarize(narrowed), afterSameFilters: summarize(updatedRanking) }))
  await page.getByText('Why this recommendation?', { exact: true }).first().click()
  await capture(page, 'recommendations-desktop')

  await openTripTool(page, 'Memory')
  await expect(page.getByText('2 saved ratings')).toBeVisible()
  await capture(page, 'memory-desktop')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('button', { name: 'Open navigation' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await capture(page, 'memory-mobile')
  await page.getByRole('button', { name: 'Disable personalization' }).click()
  await expect(page.getByText('Personalization disabled')).toBeVisible()
  await expect(page.getByText('2 saved ratings')).toBeVisible()
  await page.getByRole('button', { name: 'Reset learned memory' }).click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await page.getByRole('button', { name: 'Reset learned memory' }).click()
  await page.getByRole('button', { name: 'Clear ratings and learned interests' }).click()
  await expect(page.getByText('0 saved ratings')).toBeVisible()
  await expect(page.getByText('Personalization disabled')).toBeVisible()

  const other = await browser.newPage({ baseURL: new URL(tripUrl).origin })
  try {
    const email = 'tm611c-other-' + suffix + '@example.test'
    await register(other, email, password)
    await other.goto(tripUrl + '/discover')
    await other.getByLabel('Email address').fill(email)
    await other.getByLabel('Password', { exact: true }).fill(password)
    const denied = responseFor(other, { suffix: new URL(tripUrl).pathname })
    await other.getByRole('button', { name: 'Sign in', exact: true }).click()
    expect((await denied).status()).toBe(404)
    await expect(other.getByRole('heading', { name: 'Trip unavailable' })).toBeVisible()
    await expect(other.getByRole('heading', { name: 'Paris', exact: true })).toHaveCount(0)
  } finally { await other.close() }
  const timings = await page.evaluate(() => performance.getEntriesByType('resource')
    .filter((item): item is PerformanceResourceTiming => item instanceof PerformanceResourceTiming)
    .map(item => ({ path: new URL(item.name).pathname.replace(/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/g, ':trip'), ms: Math.round(item.duration) }))
    .filter(item => item.path.startsWith('/api/') && !item.path.startsWith('/api/auth/')))
  console.info(JSON.stringify({ fixture: suffix, accountsCreated: 2, tripsCreated: 1, draftItems: 1, timings }))
})
