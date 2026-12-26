import { ChevronDown, Luggage, Menu, UserRound, LogOut } from 'lucide-react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { Link, NavLink, Navigate, Outlet, useLocation } from 'react-router'
import { useAccount, useSession, useSessionState } from '../auth/context'
import { Brand, Busy, Button } from '../components/controls'
import { Dialog } from '../components/dialog'
import { CatalogSession } from '../features/catalog/context'
import { PlanningSession } from '../features/planning/session'

function Navigation({ close }: { close?: () => void }) {
  return <nav className="app-nav" aria-label="Workspace">
    <NavLink to="/trips" onClick={close}><Luggage size={20} aria-hidden /> My trips</NavLink>
    <NavLink to="/account" onClick={close}><UserRound size={20} aria-hidden /> Account</NavLink>
  </nav>
}

function AppShell() {
  const { account } = useAccount()
  const session = useSession()
  const [openMenu, setOpenMenu] = useState(false)
  const [openAccount, setOpenAccount] = useState(false)
  const accountButton = useRef<HTMLButtonElement>(null)
  const accountPanel = useId()
  const main = useRef<HTMLElement>(null)
  const location = useLocation()
  const name = account.display_name?.trim() || account.email || 'Account'
  const initial = Array.from(name)[0]?.toLocaleUpperCase() || 'T'
  useEffect(() => { main.current?.focus({ preventScroll: true }) }, [location.pathname])

  return <div className="shell">
    <a href="#main-content" className="skip-link">Skip to content</a>
    <div className="shell-body">
      <header className="topbar">
        <div className="topbar-left">
          <Button tone="quiet" className="icon-button nav-toggle" aria-label="Open navigation" aria-expanded={openMenu}
            onClick={() => setOpenMenu(true)}><Menu size={23} aria-hidden /></Button>
          <Brand to="/trips" />
          <div className="desktop-nav"><Navigation /></div>
        </div>
        <div className="account-menu" onKeyDown={event => {
          if (event.key === 'Escape' && openAccount) {
            setOpenAccount(false)
            accountButton.current?.focus()
          }
        }} onBlur={event => {
          if (!event.currentTarget.contains(event.relatedTarget)) setOpenAccount(false)
        }}>
          <button type="button" className="account-trigger" ref={accountButton} aria-label="Account menu"
            aria-expanded={openAccount} aria-controls={openAccount ? accountPanel : undefined}
            onClick={() => setOpenAccount(value => !value)}><span className="avatar" aria-hidden>{initial}</span>
            <bdi className="account-name">{name}</bdi><ChevronDown size={16} aria-hidden />
          </button>
          {openAccount && <div className="account-menu-panel" id={accountPanel}>
            <Link to="/account" onClick={() => setOpenAccount(false)}><UserRound size={17} aria-hidden /> View account</Link>
            <Button tone="quiet" onClick={() => void session.logout()}><LogOut size={17} aria-hidden /> Sign out</Button>
          </div>}
        </div>
      </header>
      <Dialog open={openMenu} onClose={() => setOpenMenu(false)} title="Navigation">
        <Navigation close={() => setOpenMenu(false)} />
      </Dialog>
      <main id="main-content" className="main-content" ref={main} tabIndex={-1}><Outlet /></main>
    </div>
  </div>
}

export function SessionQueries({ children }: { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({ defaultOptions: {
    queries: { retry: false, refetchOnWindowFocus: false, gcTime: 300_000 },
    mutations: { retry: false },
  }}))
  useEffect(() => () => {
    void client.cancelQueries()
    client.clear()
  }, [client])
  return <QueryClientProvider client={client}><CatalogSession><PlanningSession>{children}</PlanningSession></CatalogSession></QueryClientProvider>
}

export function ProtectedShell() {
  const state = useSessionState()
  const location = useLocation()
  if (state.kind === 'restoring') return <main className="standalone-state" role="status"><Busy>Loading TravelMind</Busy></main>
  if (state.kind !== 'authenticated') {
    return <Navigate to="/sign-in" replace state={state.reason ? undefined : { returnTo: location.pathname }} />
  }
  return <SessionQueries key={state.account.id + ':' + state.epoch}><AppShell /></SessionQueries>
}
