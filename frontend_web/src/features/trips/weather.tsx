import { useQuery } from '@tanstack/react-query'
import { CloudSun } from 'lucide-react'
import { describeError, request } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Notice } from '../../components/controls'
import { localDate } from '../catalog/model'
import { useWorkspaceTrip } from './workspace'

export function Component() {
  const trip = useWorkspaceTrip()
  const session = useSession()
  const { account, epoch } = useAccount()
  const query = useQuery({
    queryKey: ['private', account.id, epoch, 'weather', trip.id], enabled: false,
    queryFn: ({ signal }) => session.owned((token, active) =>
      request('/trips/{trip_id}/weather', 'GET', { token, signal: active }, { tripId: trip.id }), signal),
  })
  const result = query.data
  return <section className="surface feature-panel stack">
    <h2>Trip weather</h2>
    <p>Forecasts cover up to seven days in the destination’s time zone.</p>
    <div><Button tone="secondary" disabled={query.isFetching} onClick={() => void query.refetch()}>
      {query.isFetching ? <Busy>Loading forecast</Busy> : 'Check forecast'}
    </Button></div>
    {query.isError && <Notice>{describeError(query.error)}</Notice>}
    {result && result.days.length === 0 && <Notice kind="info">
      {result.status === 'trip_dates_required' ? 'Set your trip dates to check its forecast.'
        : result.status === 'destination_required' ? 'Weather needs a saved destination.'
        : 'A forecast is unavailable for these dates.'}
    </Notice>}
    {!!result?.days.length && <>
      <ul className="weather-grid">{result.days.map(day => <li key={day.date} className="weather-day">
        <strong>{localDate(day.date)}</strong>
        <span className="weather-condition"><CloudSun size={18} aria-hidden /> {day.condition?.replaceAll('_', ' ') ?? 'Conditions unavailable'}</span>
        <span className="weather-temps"><span>High {day.temperature_max ?? '—'} °C</span><span>Low {day.temperature_min ?? '—'} °C</span></span>
      </li>)}</ul>
      {result.unavailable_periods.length > 0 && <p>Some trip dates fall outside the available forecast.</p>}
      <p>Forecast from <a href={result.source_url} target="_blank" rel="noopener noreferrer">{result.source}</a>.</p>
    </>}
  </section>
}
