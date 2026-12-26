
import { expect, test } from '@playwright/test'
import { createTrip, localPassword, measure, openTripTool, readResponse, register, runId, saveEvidence } from './stage611e-helpers'
import type { Contracts, Measurement } from './stage611e-helpers'

test('repeatable local request counts and browser action timings', async ({ page }, info) => {
  test.setTimeout(240_000)
  page.setDefaultTimeout(20_000)
  const phase = process.env.TRAVELMIND_PERF_PHASE
  test.skip(phase !== 'before' && phase !== 'after', 'Select an explicit before or after phase.')
  const id = runId()
  await register(page, 'tm611e-perf-' + id + '@example.test', localPassword())
  console.info('Synthetic performance fixture ' + id)
  const samples: Measurement[][] = []
  for (let index = 1; index <= 3; index++) {
    const sample: Measurement[] = []
    const trip = await createTrip(page, 'Paris timing ' + id + ' · ' + index)
    sample.push(await measure(page, 'openDiscoveryWithSavedDestination', async () => {
      await openTripTool(page, 'Discover')
      await expect(page.getByRole('article').first()).toBeVisible()
    }))
    const cards = page.getByRole('article')
    const savedName = await cards.first().getByRole('heading').innerText()
    for (const position of [0, 4]) {
      sample.push(await measure(page, position === 0 ? 'firstDraftWrite' : 'secondSameDayDraftWrite', async () => {
        const card = cards.nth(position)
        await card.getByRole('button', { name: /^Add to draft:/ }).click()
        await expect(card.getByRole('button', { name: /^Saved to draft:/ })).toBeDisabled({ timeout: 18_000 })
      }))
    }
    const list = readResponse<Contracts['VersionList']>(page, '/itinerary/versions')
    await openTripTool(page, 'Planner')
    await list
    sample.push(await measure(page, 'openDraftWithFreshVersionList', async () => {
      await openTripTool(page, 'Draft selections')
      await expect(page.getByRole('heading', { name: 'Saved draft selections' })).toBeVisible({ timeout: 24_000 })
      await expect(page.getByText(savedName, { exact: true })).toBeVisible()
    }))
    sample.push(await measure(page, 'warmDiscoveryNavigation', async () => {
      await openTripTool(page, 'Discover')
      await expect(page.getByRole('article').first()).toBeVisible()
    }))
    await openTripTool(page, 'Planner')
    await page.getByLabel('Maximum visits').fill('2')
    const proposalReady = page.getByRole('heading', { name: 'Itinerary proposal', exact: true })
    sample.push(await measure(page, 'generateOneDayProposal', async () => {
      await page.getByRole('button', { name: 'Generate itinerary proposal' }).click()
      await expect(proposalReady).toBeVisible({ timeout: 35_000 })
    }))
    await page.getByRole('button', { name: 'Review approval' }).click()
    const dialog = page.getByRole('dialog')
    if (await dialog.getByRole('checkbox').count()) await dialog.getByRole('checkbox').check()
    sample.push(await measure(page, 'ordinaryApproval', async () => {
      await dialog.getByRole('button', { name: 'Approve and save' }).click()
      await expect(page.getByRole('link', { name: 'View saved itinerary' })).toBeVisible({ timeout: 35_000 })
    }))
    sample.push(await measure(page, 'openItineraryFromReceipt', async () => {
      await page.getByRole('link', { name: 'View saved itinerary' }).click()
      await expect(page.getByRole('heading', { name: 'Version history' })).toBeVisible()
      await expect(page.getByText('Current approved itinerary', { exact: true })).toBeVisible()
      await expect(page.getByRole('link', { name: 'Version 2', exact: true })).toBeVisible({ timeout: 23_000 })
      await expect(page).toHaveURL(new RegExp(trip.id + '/itinerary/'))
    }))
    samples.push(sample)
  }
  await saveEvidence('stage612a-performance-' + phase, {
    phase, recordedAt: new Date().toISOString(), fixture: id, samples,
    environment: { platform: process.platform, node: process.version, frontend: 'loopback Vite development', browser: 'Edge 1440x960' },
  }, info)
})
