import { defineConfig, devices } from '@playwright/test'

const baseURL = 'http://127.0.0.1:5173'
const real = process.env.TRAVELMIND_REAL_LOCAL === '1'

export default defineConfig({
  testDir: './e2e',
  testMatch: real ? '**/*.local.spec.ts' : '**/*.mock.spec.ts',
  workers: 1,
  retries: 0,
  timeout: real ? 75_000 : 30_000,
  reporter: 'list',
  use: {
    ...devices['Desktop Edge'],
    channel: 'msedge',
    baseURL,
    viewport: { width: 1440, height: 960 },
    trace: 'off',
    video: 'off',
    screenshot: 'off',
  },
  webServer: {
    command: 'npm run dev',
    url: baseURL,
    timeout: 30_000,
    reuseExistingServer: process.env.TRAVELMIND_E2E_REUSE === '1',
  },
})
