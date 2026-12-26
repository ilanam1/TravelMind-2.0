
import { randomUUID } from 'node:crypto'
import { mkdir, writeFile } from 'node:fs/promises'
import { expect } from '@playwright/test'
import type { Page, Request, Response, TestInfo } from '@playwright/test'
import type { components } from '../src/api/schema'

export type Contracts = components['schemas']
export const runId = () => randomUUID().slice(0, 8)
export const localPassword = () => 'SyntheticQA-' + randomUUID()

export async function register(page: Page, email: string, password: string) {
  await page.goto('/register')
  await page.getByLabel('Email address').fill(email)
  await page.getByLabel('Password', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Create your account' }).click()
  await expect(page.getByRole('heading', { name: 'My trips' })).toBeVisible({ timeout: 20_000 })
}

export async function createTrip(page: Page, title: string, from = '2027-05-08', through = '2027-05-15') {
  await page.getByRole('link', { name: 'My trips', exact: true }).first().click()
  await page.getByRole('link', { name: 'Create trip' }).first().click()
  await page.getByLabel('Trip name').fill(title)
  await chooseParis(page)
  await page.getByLabel('Start date (optional)').fill(from)
  await page.getByLabel('End date (optional)').fill(through)
  const created = readResponse<Contracts['Trip']>(page, '/api/trips', 'POST')
  await page.getByRole('button', { name: 'Create trip' }).click()
  const trip = await created
  await expect(page.getByRole('heading', { name: title })).toBeVisible({ timeout: 20_000 })
  await page.getByRole('button', { name: 'Skip', exact: true }).click()
  await expect(page.getByRole('link', { name: 'Plan it myself' })).toBeVisible()
  return trip
}

export async function chooseParis(page: Page) {
  await page.getByRole('combobox', { name: 'Destination' }).fill('Paris')
  await page.getByRole('option', { name: /^Paris France/ }).click()
}

export async function openTripTool(page: Page, name: string) {
  const link = page.getByRole('link', { name, exact: true })
  if (await link.isVisible()) { await link.click(); return }
  // The secondary tools are no longer in the navigation (Stage 6.26); their routes remain for compatibility.
  const paths: Record<string, string> = { Discover: 'discover', Recommendations: 'recommendations', Memory: 'memory',
    'Draft selections': 'draft', Planner: 'planner' }
  const base = /^(.*\/trips\/[^/]+)/.exec(new URL(page.url()).pathname)?.[1]
  if (!base || !paths[name]) throw new Error('Unknown trip tool: ' + name)
  await page.goto(base + '/' + paths[name])
}

export async function readResponse<T>(page: Page, suffix: string, method = 'GET'): Promise<T> {
  const result = await page.waitForResponse(item => new URL(item.url()).pathname.endsWith(suffix)
    && item.request().method() === method, { timeout: 40_000 })
  return jsonBody<T>(result)
}

export async function jsonBody<T>(result: Response): Promise<T> {
  const data = await result.json() as T & { error?: { code?: string } }
  expect(result.ok(), result.status() + ' ' + (data.error?.code ?? '')).toBe(true)
  return data
}

export async function saveEvidence(name: string, evidence: unknown, info?: TestInfo) {
  const body = JSON.stringify(evidence, null, 2) + '\n'
  await mkdir('qa/evidence', { recursive: true })
  await writeFile('qa/evidence/' + name + '.json', body)
  if (info) await info.attach(name, { body, contentType: 'application/json' })
}

export async function capture(page: Page, name: string, anchor?: string) {
  if (process.env.TRAVELMIND_QA_CAPTURE !== '1') return
  if (anchor) await page.getByRole('heading', { name: anchor, exact: true }).evaluate(element =>
    element.scrollIntoView({ block: 'start' }))
  await mkdir('qa/screenshots', { recursive: true })
  await page.screenshot({ path: 'qa/screenshots/stage612a-' + name + '.jpg', type: 'jpeg', quality: 84 })
}

function endpoint(request: Request) {
  return new URL(request.url()).pathname.replace(/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/g, ':id')
}
export type Measurement = { name: string; ms: number; requests: { path: string; method: string; ms?: number; status?: number }[] }

export async function measure(page: Page, name: string, action: () => Promise<void>): Promise<Measurement> {
  const entries = new Map<Request, Measurement['requests'][number]>()
  const collect = (request: Request) => {
    const path = endpoint(request)
    if (path.startsWith('/api/')) entries.set(request, { path, method: request.method() })
  }
  const headers = (response: Response) => {
    const item = entries.get(response.request())
    if (item) item.status = response.status()
  }
  const finish = (request: Request) => {
    const item = entries.get(request)
    const end = request.timing().responseEnd
    if (item && end >= 0) item.ms = Math.round(end)
  }
  page.on('request', collect)
  page.on('response', headers)
  page.on('requestfinished', finish)
  const start = performance.now()
  try {
    await action()
    return { name, ms: Math.round(performance.now() - start), requests: [...entries.values()] }
  } finally {
    page.off('request', collect)
    page.off('response', headers)
    page.off('requestfinished', finish)
  }
}
