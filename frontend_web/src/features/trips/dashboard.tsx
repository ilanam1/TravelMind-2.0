import { ArrowRight, CalendarDays, MapPin, Plus, Users } from 'lucide-react'
import { Link } from 'react-router'
import { describeError } from '../../api/client'
import type { Trip } from '../../api/contracts'
import { useAccount } from '../../auth/context'
import { Busy, Button, LinkButton, Notice } from '../../components/controls'
import { EmptyState, LoadingCards } from '../../components/states'
import { tripPath, useTrips } from './data'
import { destinationLabel, travelerCount, tripDates, tripStatus } from './format'

function TripCard({ trip }: { trip: Trip }) {
  const place = trip.destination ? destinationLabel(trip.destination) : null
  return <article className="trip-card">
    <div className="trip-card-band" aria-hidden>
      <span className="trip-card-place" dir="auto">{place ? place.split(',')[0] : 'Destination to choose'}</span>
    </div>
    <div className="trip-card-body">
      <div className="trip-card-top">
        <h3 dir="auto"><Link to={tripPath(trip.id)}>{trip.title}</Link></h3>
        <span className="status-pill" data-status={trip.status}>{tripStatus[trip.status]}</span>
      </div>
      <div className="trip-facts">
        {place && <span><MapPin size={16} aria-hidden /> <bdi>{place}</bdi></span>}
        <span><CalendarDays size={16} aria-hidden /> {tripDates(trip)}</span>
        <span><Users size={16} aria-hidden /> {travelerCount(trip.travelers_count)}</span>
      </div>
      <Link className="trip-card-link" to={tripPath(trip.id)} aria-label={'Open trip ' + trip.title}>
        Open trip <ArrowRight size={16} aria-hidden className="directional" />
      </Link>
    </div>
  </article>
}

export function Component() {
  const { account } = useAccount()
  const trips = useTrips()
  const records = [...new Map(trips.data?.pages.flat().map(trip => [trip.id, trip])).values()]
  const first = account.display_name?.trim().split(/\s+/)[0]
  return <>
    <section className="dashboard-hero">
      <div className="dashboard-hero-copy">
        <h1>{first ? <>Welcome, <bdi>{first}</bdi>.</> : 'Welcome to TravelMind.'}</h1>
        <p>Keep destinations, dates and plans together for every trip.</p>
        <LinkButton to="/trips/new" tone="secondary"><Plus size={18} aria-hidden /> Create trip</LinkButton>
      </div>
      <div className="dashboard-hero-art" aria-hidden />
    </section>
    <section className="trip-section" aria-labelledby="trips-heading">
      <header className="section-heading">
        <div><h2 id="trips-heading">My trips</h2><p>Your saved trips, newest first.</p></div>
        {trips.data && <Button tone="secondary" onClick={() => void trips.refetch()} disabled={trips.isFetching}>
          {trips.isFetching && !trips.isFetchingNextPage ? <Busy>Refreshing</Busy> : 'Refresh'}
        </Button>}
      </header>
      {trips.isPending ? <LoadingCards /> : null}
      {trips.isError && <Notice>{describeError(trips.error)}{' '}
        <Button tone="secondary" onClick={() => void trips.refetch()}>Try again</Button></Notice>}
      {trips.isSuccess && records.length === 0 && <EmptyState title="No trips yet" description="Create a trip to start planning your destination." />}
      {records.length > 0 && <div className="cards">{records.map(trip => <TripCard key={trip.id} trip={trip} />)}</div>}
      {trips.hasNextPage && <div className="section-footer">
        <Button tone="secondary" disabled={trips.isFetching} onClick={() => void trips.fetchNextPage()}>
          {trips.isFetchingNextPage ? <Busy>Loading more trips</Busy> : 'Load more trips'}
        </Button>
      </div>}
    </section>
  </>
}
