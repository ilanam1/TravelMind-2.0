
import { mkdir } from 'node:fs/promises'
import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import {
  alice, baselineId, draft, evidenceFixtures, expiration, inputDigest, paris, plan, preferenceEvidence, proposal, replanEvidence, reviewDigest, saved, savedId,
} from '../src/test/planning-fixtures'

async function capture(page: Page, name: string) {
  if (process.env.TRAVELMIND_QA_CAPTURE !== '1') return
  await mkdir('qa/screenshots', { recursive: true })
  await page.screenshot({ path: 'qa/screenshots/stage611d-scripted-' + name + '.jpg', type: 'jpeg', quality: 85 })
}
const tripPath = '/trips/' + draft.id
async function signIn(page: Page, initial: string) {
  await page.goto(initial)
  await page.getByLabel('Email address').fill(alice.email!)
  await page.getByLabel('Password', { exact: true }).fill('fixture-only')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
}

test('scripted assistant renders all seven tools and requires explicit preference and replan approval', async ({ page }) => {
  test.setTimeout(45_000)
  const prompts = ['Покажи мой маршрут', 'Find places', 'Recommend places', 'More museums for this trip',
    'End the first day by 16:00', 'מה מזג האוויר בפריז?', 'What is verified about Paris?', 'Who designed it?', 'Unsupported evidence']
  const messages = ['Текущий маршрут доступен.', 'Catalog places are available.', 'Recommendations for your trip.',
    'Review the preference change.', 'Review the revised plan.', 'תחזית חלקית בלבד.', 'Paris is a verified destination.',
    'This history cannot be verified.', 'Some evidence could not load.']
  const evidence = [...evidenceFixtures.slice(0, 4), replanEvidence(), ...evidenceFixtures.slice(5),
    { tool: 'get_trip_knowledge', status: 'unsupported_knowledge', choices: [], missing_properties: [], unverified_properties: ['history'] },
    { tool: 'mutate_trip', proposal: preferenceEvidence.proposal }]
  let turn = 0
  let patches = 0
  let approvals = 0
  let current = saved(true)
  const versionRead = new Set<string>()
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path.endsWith('/auth/login')) return route.fulfill({ json: { access_token: 'mock-only', refresh_token: 'mock-only', expires_in: 3600 } })
    if (path.endsWith('/auth/me')) return route.fulfill({ json: alice })
    expect(req.headers().authorization).toBe('Bearer mock-only')
    if (path === '/api' + tripPath) return route.fulfill({ json: draft })
    if (path.endsWith('/agents/status')) return route.fulfill({ json: { status: 'available' } })
    if (path.endsWith('/agents/chat')) {
      expect(req.postDataJSON()).toEqual({ message: prompts[turn] })
      const index = turn++
      return route.fulfill({ json: { language: index === 0 ? 'ru' : index === 5 ? 'he' : 'en', message: messages[index],
        outcome: index === 3 || index === 4 ? 'preview' : index === 7 ? 'unsupported' : 'answered', evidence: [evidence[index]] } })
    }
    if (path.endsWith('/memory')) return route.fulfill({ json: {
      enabled: true, writable: false, revision: '92401268-bc23-4c7c-bbbb-ebfd72f77c6a', feedback: [], learned_interests: [],
    } })
    if (path.endsWith('/preferences') && req.method() === 'PATCH') {
      patches += 1
      expect(req.headers()['if-match']).toBe(preferenceEvidence.proposal?.revision)
      expect(req.postDataJSON()).toEqual(preferenceEvidence.proposal?.patch)
      return route.fulfill({ json: { interests: { museums_art: 3 }, updated_at: '2026-12-17T12:05:00Z' },
        headers: { etag: '"2026-12-17T12:05:00Z"' } })
    }
    if (path.endsWith('/itinerary/versions')) return route.fulfill({ json: { results: [current] } })
    if (path.endsWith('/itinerary/versions/' + baselineId)) {
      versionRead.add(baselineId)
      return route.fulfill({ json: current.id === baselineId ? current : { ...saved(true), status: 'superseded', is_current: false } })
    }
    if (path.endsWith('/itinerary/versions/' + savedId)) return route.fulfill({ json: current })
    if (path.endsWith('/approve')) {
      approvals += 1
      expect(path).toContain(plan.proposal_id)
      expect(req.postDataJSON()).toMatchObject({ input_sha256: inputDigest, review_sha256: reviewDigest, acknowledge_assumptions: true })
      current = saved()
      return route.fulfill({ json: { version: current, replayed: false } })
    }
    if (path.includes('/planning/proposals/')) throw new Error('Chat preview must not use the ordinary proposal read')
    return route.abort()
  })
  await signIn(page, tripPath + '/assistant')
  const composer = page.getByLabel('Message the assistant')
  const send = page.getByRole('button', { name: 'Send message' })
  await expect(page.getByText('Assistant available.')).toBeVisible()
  await capture(page, 'assistant')
  for (const [index, prompt] of prompts.entries()) {
    await composer.fill(prompt)
    await send.click()
    const reply = page.getByText(messages[index]!, { exact: true })
    await expect(reply).toBeVisible()
    if (index === 0) await expect(reply).toHaveAttribute('lang', 'ru')
    if (index === 1) await expect(page.getByRole('heading', { name: 'Catalog places' })).toBeVisible()
    if (index === 2) {
      await page.getByText('Why this recommendation?', { exact: true }).click()
      await expect(page.getByText(/Trip preference.*Catalog evidence/)).toBeVisible()
    }
    if (index === 3) {
      expect(patches).toBe(0)
      await page.getByRole('button', { name: 'Review preference changes' }).click()
      await page.getByRole('button', { name: 'Confirm preference changes' }).click()
      await expect(page.getByText('Preferences saved.')).toBeVisible()
      expect(patches).toBe(1)
    }
    if (index === 4) {
      await expect(page.getByRole('link', { name: 'version 1', exact: true })).toBeVisible()
      expect(approvals).toBe(0)
      await page.getByRole('heading', { name: 'Itinerary changes' }).evaluate(heading => heading.scrollIntoView({ block: 'start' }))
      await capture(page, 'replanning')
      await page.getByRole('button', { name: 'Review approval' }).click()
      const dialog = page.getByRole('dialog', { name: 'Approve this itinerary?' })
      await expect(dialog.getByRole('button', { name: 'Approve and save' })).toBeDisabled()
      await dialog.getByRole('checkbox').check()
      await dialog.getByRole('button', { name: 'Approve and save' }).click()
      await expect(page.getByText(/Version 2 saved/)).toBeVisible()
      expect(approvals).toBe(1)
      expect(versionRead.has(baselineId)).toBe(true)
    }
    if (index === 5) {
      await expect(reply).toHaveAttribute('dir', 'rtl')
      await expect(page.getByRole('link', { name: 'Open-Meteo' })).toBeVisible()
      await expect(page.getByText(/outside forecast/)).toBeVisible()
      await page.getByRole('heading', { name: 'Trip weather' }).evaluate(heading => heading.scrollIntoView({ block: 'start' }))
      await capture(page, 'weather-evidence')
    }
    if (index === 7) await expect(page.getByText('The available sources cannot verify this information.')).toBeVisible()
  }
  await expect(page.getByText('Some assistant evidence is unavailable to display.')).toBeVisible()
  expect(turn).toBe(prompts.length)
  expect(patches).toBe(1)
  expect(approvals).toBe(1)
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  const scan = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze()
  expect(scan.violations.map(item => ({ id: item.id, nodes: item.nodes.map(node => node.target) }))).toEqual([])
})

test('ordinary planner reports infeasible and expired results without approval', async ({ page }) => {
  let calls = 0
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path.endsWith('/auth/login')) return route.fulfill({ json: { access_token: 'mock-only', refresh_token: 'mock-only', expires_in: 3600 } })
    if (path.endsWith('/auth/me')) return route.fulfill({ json: alice })
    if (path === '/api' + tripPath) return route.fulfill({ json: draft })
    if (path.endsWith('/itinerary/versions')) return route.fulfill({ json: { results: [saved(true)] } })
    if (path.endsWith('/destinations/search')) return route.fulfill({ json: { results: [paris] } })
    if (path.endsWith('/planning/proposals')) {
      calls += 1
      expect(req.postDataJSON()).toMatchObject({ geonameid: paris.geonameid,
        days: [{ date: draft.start_date, start: '09:00', end: '17:00' }], mandatory_poi_ids: [], opening_policy: 'allow_unknown' })
      const value = calls === 1 ? proposal({ proposal: { ...plan, outcome: 'infeasible', schedules: [] },
        approvable: false, expires_at: null }) : proposal({ expires_at: new Date(Date.parse(expiration()) - 3_600_000).toISOString() })
      return route.fulfill({ json: value })
    }
    return route.abort()
  })
  await signIn(page, tripPath + '/planner')
  await page.getByLabel('Destination name').fill('Paris')
  await page.getByRole('button', { name: /Select Paris,/ }).click()
  const generate = page.getByRole('button', { name: 'Generate itinerary proposal' })
  await generate.dblclick()
  await expect(page.getByText(/Planning result: infeasible/)).toBeVisible()
  expect(calls).toBe(1)
  await expect(page.getByRole('button', { name: 'Review approval' })).toHaveCount(0)
  await generate.click()
  await expect(page.getByText('This proposal has expired.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Review approval' })).toHaveCount(0)
  await expect(page.getByRole('link', { name: /View current itinerary/ })).toBeVisible()
})
