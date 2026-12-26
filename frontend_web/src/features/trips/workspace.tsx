import { ArrowLeft, CalendarDays, ArrowRight, CloudSun, Luggage, MapPin, MessageCircle, PenLine, Route, SlidersHorizontal, Sparkles, Users } from 'lucide-react'
import { Link, NavLink, Outlet, useMatch, useOutletContext, useParams } from 'react-router'
import type { Trip } from '../../api/contracts'
import { ApiError, describeError } from '../../api/client'
import { Button, LinkButton, Notice } from '../../components/controls'
import { EmptyState, LoadingCards } from '../../components/states'
import { isTripId, useTrip } from './data'
import { destinationLabel, travelerCount, tripDates, tripStatus } from './format'

export function Component() {
  const id = useParams().tripId ?? ''
  const trip = useTrip(id)
  const onboarding = useMatch('/trips/:tripId/onboarding')
  return <>
    <Link className="back-link" to="/trips"><ArrowLeft size={16} aria-hidden className="directional" /> My trips</Link>
    {!isTripId(id) || (trip.error instanceof ApiError && trip.error.status === 404) ?
      <EmptyState symbol="compass" title="Trip unavailable" description="This trip could not be found for your account."
        action={<LinkButton to="/trips">Return to My trips</LinkButton>} /> :
      trip.isPending ? <LoadingCards label="Loading trip" /> :
      trip.data ? <>
        <header className="trip-hero">
          <div className="trip-hero-copy">
            <p className="overline"><MapPin size={13} aria-hidden />{trip.data.destination ? <bdi>{destinationLabel(trip.data.destination)}</bdi> : 'No saved destination'}</p>
            <h1 dir="auto">{trip.data.title}</h1>
            <ul className="trip-meta" aria-label="Trip summary">
              <li><CalendarDays size={16} aria-hidden /> {tripDates(trip.data)}</li>
              <li><Users size={16} aria-hidden /> {travelerCount(trip.data.travelers_count)}</li>
              <li><span className="status-pill" data-status={trip.data.status}>{tripStatus[trip.data.status]}</span></li>
            </ul>
          </div>
        </header>
        {trip.isError && <Notice>Could not refresh the trip. <Button tone="secondary" onClick={() => void trip.refetch()}>Try again</Button></Notice>}
        {!onboarding && <nav className="trip-tabs" aria-label="Trip workspace">
          <NavLink to="." end><Luggage size={16} aria-hidden /> Overview</NavLink>
          {trip.data.destination && <>
            <NavLink to="manual"><PenLine size={16} aria-hidden /> Manual</NavLink>
            <NavLink to="smart"><Sparkles size={16} aria-hidden /> Smart</NavLink></>}
          {!trip.data.destination && <>
          <NavLink to="discover">Discover</NavLink><NavLink to="recommendations">Recommendations</NavLink>
          <NavLink to="memory">Memory</NavLink><NavLink to="draft">Draft selections</NavLink>
          <NavLink to="planner">Planner</NavLink></>}
          <NavLink to="itinerary"><Route size={16} aria-hidden /> Itinerary</NavLink>
          <NavLink to="assistant"><MessageCircle size={16} aria-hidden /> Assistant</NavLink>
          <NavLink to="weather"><CloudSun size={16} aria-hidden /> Weather</NavLink>
          <NavLink to="preferences"><SlidersHorizontal size={16} aria-hidden /> Preferences</NavLink>
        </nav>}
        <Outlet context={trip.data} />
      </> : <Notice>{describeError(trip.error)} <Button tone="secondary" onClick={() => void trip.refetch()}>Try again</Button></Notice>}
  </>
}

export function useWorkspaceTrip() { return useOutletContext<Trip>() }

export function Overview() {
  const trip = useWorkspaceTrip()
  return <>
        <section className="workspace-next" aria-labelledby="plan-choice">
          <h2 id="plan-choice">How would you like to plan?</h2>
          <div className="plan-choices">
            <article className="plan-choice">
              <span className="icon-tile"><PenLine size={22} aria-hidden /></span>
              <p className="overline">You are in control</p>
              <p>Browse recommended attractions with photos and details, then build your itinerary day by day.</p>
              <LinkButton to={trip.destination ? 'manual' : 'discover'}>Plan it myself <ArrowRight size={17} aria-hidden className="directional" /></LinkButton>
            </article>
            <article className="plan-choice plan-choice--smart">
              <span className="icon-tile"><Sparkles size={22} aria-hidden /></span>
              <p className="overline">Generated, then yours to approve</p>
              <p>Generate a personalized itinerary automatically and adjust it before approval.</p>
              <LinkButton to={trip.destination ? 'smart' : 'planner'}>Smart AI Planning <ArrowRight size={17} aria-hidden className="directional" /></LinkButton>
            </article>
          </div>
        </section>
  </>
}
