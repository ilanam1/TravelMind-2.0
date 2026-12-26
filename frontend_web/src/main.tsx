import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, RouterProvider } from 'react-router'
import { routes } from './app/routes'
import { SessionProvider } from './auth/context'
import { createSession } from './auth/session'
import './styles/index.css'

function safeStore() {
  try { return window.sessionStorage } catch { return undefined }
}

const root = document.getElementById('root')
if (!root) throw new Error('TravelMind root is missing.')
const router = createBrowserRouter(routes)
// Same-tab persistence only: the refresh token lives in sessionStorage (cleared when the tab closes and on sign-out).
const session = createSession(safeStore())

createRoot(root).render(<StrictMode><SessionProvider service={session}><RouterProvider router={router} /></SessionProvider></StrictMode>)
