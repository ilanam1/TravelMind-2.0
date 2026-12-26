
import { defineConfig } from '@playwright/test'
import ordinary from './playwright.config'

const url = 'http://127.0.0.1:5181'
export default defineConfig({
  ...ordinary,
  testMatch: '**/*.scripted.spec.ts',
  timeout: 210_000,
  use: { ...ordinary.use, baseURL: url },
  webServer: { command: 'npm run dev -- --config qa/vite.scripted.config.ts', url, timeout: 30_000,
    reuseExistingServer: process.env.TRAVELMIND_E2E_REUSE === '1' },
})
