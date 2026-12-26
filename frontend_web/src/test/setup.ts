import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll } from 'vitest'

// Attraction cards read the saved ratings profile; tests that care override this default.
export const server = setupServer(
  http.get('http://127.0.0.1:5173/api/memory', () => HttpResponse.json({
    enabled: false, writable: false, revision: '00000000-0000-4000-8000-000000000000', learned_interests: [], feedback: [] })),
)
const nativeFetch = globalThis.fetch

beforeAll(() => {
  server.listen({ onUnhandledRequest: 'error' })
  const intercept = globalThis.fetch
  globalThis.fetch = (input, init) => intercept(
    typeof input === 'string' ? new URL(input, window.location.href) : input, init,
  )
})
afterEach(() => { cleanup(); server.resetHandlers() })
afterAll(() => { server.close(); globalThis.fetch = nativeFetch })
