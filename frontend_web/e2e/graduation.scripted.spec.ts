
import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'
import {
  capture, createTrip, jsonBody, localPassword, openTripTool, readResponse, register, runId, saveEvidence,
} from './stage611e-helpers'
import type { Contracts } from './stage611e-helpers'

const plusDays = (value: string, days: number) =>
  new Date(Date.parse(value + 'T00:00:00Z') + days * 86_400_000).toISOString().slice(0, 10)

test('continuous local product and seven-tool scripted assistant journey', async ({ page, request }, info) => {
  page.setDefaultTimeout(23_000)
  const health = await request.get('/api/health')
  expect(health.headers()['x-travelmind-scripted']).toBe('stage611e-local')
  const id = runId()
  const password = localPassword()
  const email = 'tm611e-script-' + id + '@example.test'
  console.info('Synthetic scripted browser fixture ' + id)
  const signup = readResponse<Contracts['SignupResponse']>(page, '/auth/signup', 'POST')
  await register(page, email, password)
  const tokens = (await signup).session
  expect(tokens).toBeTruthy()
  const headers = { Authorization: 'Bearer ' + tokens!.access_token }
  const read = async <T,>(path: string): Promise<T> => {
    const result = await request.get('/api' + path, { headers })
    expect(result.ok(), new URL(result.url()).pathname + ' ' + result.status()).toBe(true)
    return await result.json() as T
  }
  await page.getByRole('link', { name: 'Account', exact: true }).click()
  await page.getByRole('link', { name: 'Manage global preferences' }).click()
  await page.getByLabel('Museums & art').selectOption('4')
  await page.getByRole('button', { name: 'Save preferences' }).click()
  await expect(page.getByText('Preferences saved.')).toBeVisible({ timeout: 18_000 })

  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Paris', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date())
  const trip = await createTrip(page, 'Paris graduation journey · QA ' + id, today, plusDays(today, 4))
  const tripPath = '/trips/' + trip.id
  await page.getByRole('link', { name: 'Preferences', exact: true }).click()
  await page.getByLabel('Food', { exact: true }).selectOption('2')
  await page.getByRole('button', { name: 'Save preferences' }).click()
  await expect(page.getByText('Preferences saved.')).toBeVisible({ timeout: 18_000 })
  await openTripTool(page, 'Discover')
  await expect(page.getByRole('article').first()).toBeVisible()
  await capture(page, 'discovery')
  await openTripTool(page, 'Recommendations')
  await expect(page.getByText('Coverage and preference sources')).toBeVisible({ timeout: 18_000 })
  for (const category of ['Accommodation', 'Activities', 'Food & drink', 'Nature', 'Nightlife', 'Sightseeing', 'Visitor services'])
    await page.getByRole('checkbox', { name: category, exact: true }).check()
  await page.getByLabel('Result limit').fill('16')
  const narrowed = readResponse<Contracts['RecommendationResponse']>(page, '/recommendations', 'POST')
  await page.getByRole('button', { name: 'Apply filters' }).click()
  const initialRank = await narrowed
  expect(initialRank.preferences.interests).toContainEqual(expect.objectContaining({ interest: 'food', weight: 2, origin: 'trip' }))
  expect(initialRank.preferences.interests).toContainEqual(expect.objectContaining({ interest: 'museums_art', weight: 4, origin: 'global' }))
  const rated = initialRank.results.filter(item => item.feature_profile.features.some(feature => feature.interest === 'shopping')).slice(0, 2)
  expect(rated).toHaveLength(2)
  let finalRanking = initialRank
  let profile: Contracts['MemoryProfile'] | undefined
  for (const item of rated) {
    const card = page.locator('.catalog-card').filter({ has: page.getByRole('heading', { name: item.name, exact: true }) }).first()
    await card.getByRole('radio', { name: '5 out of 5' }).focus()
    await page.keyboard.press('Space')
    const write = page.waitForResponse(result => result.url().endsWith('/memory/feedback') && result.request().method() === 'PUT')
    const rerank = readResponse<Contracts['RecommendationResponse']>(page, '/recommendations', 'POST')
    await card.getByRole('button', { name: 'Save rating' }).click()
    const feedback = await write
    if (profile) expect(feedback.request().postDataJSON().revision).toBe(profile.revision)
    profile = await jsonBody<Contracts['MemoryProfile']>(feedback)
    expect(profile.feedback.some(row => row.catalog_id === item.poi_id && row.rating === 5)).toBe(true)
    finalRanking = await rerank
    await expect(card.getByText('Saved rating 5/5')).toBeVisible()
  }
  const learned = profile?.learned_interests.find(row => row.interest === 'shopping')
  expect(learned).toMatchObject({ feedback_count: 2 })
  expect(learned?.weight ?? 0).toBeGreaterThan(0)
  expect(finalRanking.preferences.interests).toContainEqual(expect.objectContaining({ interest: 'shopping', origin: 'learned' }))
  await openTripTool(page, 'Memory')
  await expect(page.getByText('2 saved ratings')).toBeVisible()
  await capture(page, 'memory')
  await openTripTool(page, 'Discover')
  const item = page.getByRole('article').first()
  const draftName = await item.getByRole('heading').innerText()
  await item.getByRole('button', { name: /^Add to draft:/ }).click()
  await expect(item.getByRole('button', { name: /^Saved to draft:/ })).toBeDisabled({ timeout: 20_000 })
  await openTripTool(page, 'Draft selections')
  await expect(page.getByRole('heading', { name: 'Saved draft selections' })).toBeVisible({ timeout: 20_000 })
  await expect(page.getByText(draftName, { exact: true })).toBeVisible()
  await openTripTool(page, 'Planner')
  await page.getByLabel('Number of days').fill('2')
  for (const field of await page.getByLabel('Maximum visits').all()) await field.fill('1')
  await page.getByText('Attractions and advanced settings', { exact: true }).click()
  await page.getByLabel('Planning mode').selectOption('selected_visits')
  await page.getByLabel('Candidate limit').fill('8')
  await page.getByRole('button', { name: 'Find nearby catalog places' }).click()
  for (const name of ['Shakespeare and Co.', 'Marché aux fleurs Reine-Elizabeth-II'])
    await page.getByLabel(name, { exact: true }).selectOption('required')
  const ordinary = readResponse<Contracts['ProposalResponse']>(page, '/planning/proposals', 'POST')
  await page.getByRole('button', { name: 'Generate itinerary proposal' }).click()
  const proposed = await ordinary
  expect(proposed.approvable).toBe(true)
  expect(proposed.proposal.selected_visit_count).toBe(2)
  await expect(page.getByRole('heading', { name: 'Itinerary proposal', exact: true })).toBeVisible()
  const draftVersions = await read<Contracts['VersionList']>(tripPath + '/itinerary/versions')
  expect(draftVersions.results.every(row => !row.is_current)).toBe(true)
  await capture(page, 'proposal', 'Itinerary proposal')
  async function approve() {
    await page.getByRole('button', { name: 'Review approval' }).click()
    const dialog = page.getByRole('dialog', { name: 'Approve this itinerary?' })
    if (await dialog.getByRole('checkbox').count()) {
      await expect(dialog.getByRole('button', { name: 'Approve and save' })).toBeDisabled()
      await dialog.getByRole('checkbox').check()
    }
    const receipt = page.waitForResponse(result => result.url().endsWith('/approve') && result.request().method() === 'POST', { timeout: 35_000 })
    await dialog.getByRole('button', { name: 'Approve and save' }).click()
    const actual = await receipt
    return { body: actual.request().postDataJSON() as Contracts['ApproveProposal'],
      saved: (await jsonBody<Contracts['ApprovalResponse']>(actual)).version }
  }
  const initial = await approve()
  expect(initial.body.input_sha256).toBe(proposed.proposal.input_sha256)
  expect(initial.saved.is_current).toBe(true)
  await page.getByRole('link', { name: 'View saved itinerary' }).click({ timeout: 17_000 })
  await expect(page.getByText('Current approved itinerary', { exact: true })).toBeVisible()

  await page.getByRole('link', { name: 'Assistant', exact: true }).click()
  await expect(page.getByText('Assistant available.')).toBeVisible()
  const seen: string[] = []
  async function chat(prompt: string, tool: string) {
    const answer = readResponse<Contracts['AgentResponse']>(page, '/agents/chat', 'POST')
    await page.getByLabel('Message the assistant').fill(prompt)
    await page.getByRole('button', { name: 'Send message' }).click()
    const result = await answer
    expect(result.evidence?.map(entry => entry.tool), result.outcome + ' ' + (result.code ?? '')).toEqual([tool])
    await expect(page.locator('.chat-turn').last().locator('.chat-message:visible, .chat-reply-text summary')).toBeVisible()
    seen.push(tool)
    return result
  }
  const russian = await chat('Покажи текущий маршрут', 'get_current_itinerary')
  expect(russian.language).toBe('ru')
  expect(russian.evidence?.[0]).toMatchObject({ version_id: initial.saved.id, status: 'ok' })
  await chat('Find a nearby catalog place', 'search_trip_pois')
  await chat('Recommend places for this trip', 'recommend_trip_pois')
  const weather = await chat('מה התחזית להיום בפריז?', 'get_trip_weather')
  expect(weather.language).toBe('he')
  expect(weather.evidence?.[0]).toMatchObject({ status: 'forecast', source: 'Open-Meteo' })
  await expect(page.locator('.chat-turn').last().getByRole('link', { name: 'Open-Meteo' })).toBeVisible()
  await chat('What can you verify about this destination?', 'get_trip_knowledge')
  await expect(page.locator('.chat-turn').last().getByText('geonames · 2988507', { exact: true })).toBeVisible()
  const before = await read<Contracts['StoredPreferences']>(tripPath + '/preferences')
  const preference = await chat('Save a preference for nature for this trip', 'propose_preference_changes')
  expect(preference.outcome).toBe('preview')
  expect(await read<Contracts['StoredPreferences']>(tripPath + '/preferences')).toEqual(before)
  const requestPatch = preference.evidence?.[0]
  if (requestPatch?.tool !== 'propose_preference_changes' || !requestPatch.proposal) throw new Error('Missing real preference proposal')
  await page.getByRole('button', { name: 'Review preference changes' }).click()
  const patch = page.waitForResponse(result => result.url().endsWith('/preferences') && result.request().method() === 'PATCH')
  await page.getByRole('button', { name: 'Confirm preference changes' }).click()
  const patched = await patch
  expect(patched.request().postDataJSON()).toEqual(requestPatch.proposal.patch)
  expect(patched.request().headers()['if-match']).toBe(requestPatch.proposal.revision)
  expect((await jsonBody<Contracts['StoredPreferences']>(patched)).interests.nature).toBe(3)
  const preview = await chat('End the second day by 16:00', 'preview_trip_changes')
  expect(preview.outcome).toBe('preview')
  const change = preview.evidence?.[0]
  if (change?.tool !== 'preview_trip_changes' || !change.preview?.approval) throw new Error('Missing real approvable replan')
  const current = (await read<Contracts['VersionList']>(tripPath + '/itinerary/versions')).results.find(row => row.is_current)
  expect(current?.id).toBe(initial.saved.id)
  await expect(page.locator('.chat-turn').last().getByText('Required visits preserved.')).toBeVisible()
  await capture(page, 'scripted-replan', 'Itinerary changes')
  const revised = await approve()
  expect(revised.body.input_sha256).toBe(change.preview.candidate.input_sha256)
  expect(revised.body.review_sha256).toBe(change.preview.approval.review_sha256)
  const version = await read<Contracts['SavedVersion']>(tripPath + '/itinerary/versions/' + revised.saved.id)
  expect(version.version_number).toBeGreaterThan(initial.saved.version_number)
  expect(version.plan_snapshot?.request.days[1]?.end.slice(0, 5)).toBe('16:00')
  expect(version.is_current).toBe(true)

  const unsupported = readResponse<Contracts['AgentResponse']>(page, '/agents/chat', 'POST')
  await page.getByLabel('Message the assistant').fill('Who designed the cathedral?')
  await page.getByRole('button', { name: 'Send message' }).click()
  expect((await unsupported).outcome).toBe('unsupported')
  await expect(page.locator('.chat-turn').last().getByText(/Unavailable/)).toBeVisible()
  for (const width of [768, 390]) {
    await page.setViewportSize({ width, height: 844 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  const accessibility = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze()
  expect(accessibility.violations.map(violation => ({ id: violation.id, nodes: violation.nodes.map(node => node.target) }))).toEqual([])
  await capture(page, 'scripted-mobile')
  await page.getByRole('button', { name: 'Account menu' }).click()
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible()
  const other = 'tm611e-script-' + id + '-other@example.test'
  await register(page, other, password)
  await page.goto(tripPath + '/assistant')
  await page.getByLabel('Email address').fill(other)
  await page.getByLabel('Password', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Trip unavailable' })).toBeVisible({ timeout: 20_000 })
  await expect(page.getByText('Покажи текущий маршрут')).toHaveCount(0)
  await saveEvidence('stage612a-scripted-journey', {
    fixture: id, accounts: 2, trips: 1, toolEvidence: seen, ratings: profile?.feedback.length, shopping: learned,
    rankingCandidatesBefore: initialRank.candidate_count, rankingCandidatesAfter: finalRanking.candidate_count,
    baselineVersion: initial.saved.version_number, replanVersion: version.version_number,
    replanEnd: version.plan_snapshot?.request.days[1]?.end, ownership: 'denied', scriptedProvider: true,
    unsupportedHistory: true, liveRequests: 0,
  }, info)
})
