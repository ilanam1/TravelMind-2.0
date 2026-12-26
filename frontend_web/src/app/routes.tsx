import { Navigate, Outlet, useRouteError } from 'react-router'
import type { RouteObject } from 'react-router'
import { useSessionState } from '../auth/context'
import { Busy, LinkButton } from '../components/controls'
import { EmptyState } from '../components/states'
import { ProtectedShell } from './shell'

function Index() {
  const kind = useSessionState().kind
  if (kind === 'restoring') return <Pending />
  return <Navigate to={kind === 'authenticated' ? '/trips' : '/sign-in'} replace />
}

function Pending() {
  return <main className="standalone-state" role="status"><Busy>Loading TravelMind</Busy></main>
}

function Missing() {
  return <main className="standalone-state"><EmptyState title="Page not found" symbol="compass"
    description="This address does not lead to a TravelMind screen." action={<LinkButton to="/">Go to TravelMind</LinkButton>} /></main>
}

function RouteFailure() {
  useRouteError()
  return <main className="standalone-state" role="alert"><EmptyState title="This page could not open" symbol="compass"
    description="Return to your trips or reload and sign in again." action={<LinkButton to="/">Go to TravelMind</LinkButton>} /></main>
}

export const routes: RouteObject[] = [{
  element: <Outlet />,
  hydrateFallbackElement: <Pending />,
  errorElement: <RouteFailure />,
  children: [
    { index: true, Component: Index },
    { path: 'sign-in', lazy: async () => ({ Component: (await import('../features/auth/page')).SignIn }) },
    { path: 'register', lazy: async () => ({ Component: (await import('../features/auth/page')).Register }) },
    {
      Component: ProtectedShell,
      children: [
        { path: 'trips', lazy: () => import('../features/trips/dashboard') },
        { path: 'trips/new', lazy: () => import('../features/trips/create') },
        { path: 'trips/:tripId', lazy: () => import('../features/trips/workspace'), children: [
          { index: true, lazy: async () => ({ Component: (await import('../features/trips/workspace')).Overview }) },
          { path: 'onboarding', lazy: async () => ({ Component: (await import('../features/preferences/page')).TripOnboarding }) },
          { path: 'preferences', lazy: async () => ({ Component: (await import('../features/preferences/page')).TripPreferences }) },
          { path: 'discover', lazy: () => import('../features/catalog/discover') },
          { path: 'recommendations', lazy: () => import('../features/catalog/recommendations') },
          { path: 'memory', lazy: () => import('../features/memory/page') },
          { path: 'draft', lazy: () => import('../features/drafts/page') },
          { path: 'manual', lazy: () => import('../features/drafts/manual') },
          { path: 'planner', lazy: () => import('../features/planning/page') },
          { path: 'smart', lazy: async () => ({ Component: (await import('../features/planning/page')).SmartPlanner }) },
          { path: 'itinerary', lazy: () => import('../features/planning/versions') },
          { path: 'itinerary/:versionId', lazy: () => import('../features/planning/versions') },
          { path: 'assistant', lazy: () => import('../features/assistant/page') },
          { path: 'weather', lazy: () => import('../features/trips/weather') },
        ] },
        { path: 'account', lazy: () => import('../features/account/page') },
        { path: 'account/preferences', lazy: async () => ({ Component: (await import('../features/preferences/page')).GlobalPreferences }) },
      ],
    },
    { path: '*', Component: Missing },
  ],
}]
