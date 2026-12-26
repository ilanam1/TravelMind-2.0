import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button } from '../../components/controls'
import type { Schema } from './model'
import { ImageAttribution } from './thumbnail'

const path = '/trips/{trip_id}/attraction-intelligence' as const
const labels = {
  opening_hours: 'Opening hours', price: 'Admission information', accessibility: 'Accessibility information',
  booking: 'Advance booking information', official_website: 'Official website', restrictions: 'Visitor restrictions',
} as const
const weekdays = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

function clock(minute: number): string {
  return String(Math.floor(minute % 1440 / 60)).padStart(2, '0') + ':' + String(minute % 60).padStart(2, '0')
}

function spans(intervals: Schema['OpeningInterval'][]): string {
  return intervals.map(slot =>
    clock(slot.start) + '–' + (slot.end === 1440 ? '24:00' : clock(slot.end) + (slot.end > 1440 ? ' next day' : '')),
  ).join(', ')
}

function Hours({ hours, date }: { hours: Schema['OpeningHours']; date?: string }) {
  const weekday = date ? (new Date(date + 'T00:00:00Z').getUTCDay() + 6) % 7 + 1 : undefined
  const dayException = date ? hours.exceptions?.[date] : undefined
  const previous = date ? new Date(Date.parse(date + 'T00:00:00Z') - 86_400_000).toISOString().slice(0, 10) : undefined
  const preceding = (previous && hours.exceptions?.[previous]) || hours.weekly?.filter(row => row.weekday === ((weekday ?? 1) + 5) % 7 + 1)
  const overnight = (preceding ?? []).filter(row => row.end > 1440).map(row => ({ start: 0, end: row.end - 1440 }))
  const closed = !!weekday && hours.closed_weekdays?.includes(weekday)
  const selected = dayException ?? (closed ? [] : [...overnight, ...(hours.weekly?.filter(row => row.weekday === weekday) ?? [])])
  if (hours.closed) return <p>Closed</p>
  return <>
    {date && <p>{dayException || closed ? (!selected.length ? 'Closed on selected day' : spans(selected))
      : selected.length ? spans(selected) : 'Opening hours unavailable for selected day'}</p>}
    <ul>{weekdays.map((day, index) => {
      const intervals = hours.weekly?.filter(row => row.weekday === index + 1) ?? []
      if (!intervals.length && !hours.closed_weekdays?.includes(index + 1)) return null
      return <li key={day}>{day} · {intervals.length ? spans(intervals) : 'Closed'}</li>
    })}</ul>
    {(!date ? Object.entries(hours.exceptions ?? {}).slice(0, 3) : []).map(([day, intervals]) =>
      <p key={day}>{day} · {intervals.length ? spans(intervals) : 'Closed'}</p>)}
    {!date && Object.keys(hours.exceptions ?? {}).length > 3 && <p>Hours vary by date.</p>}
    <small>Local time · {hours.timezone}</small>
  </>
}

function SourceLink({ url, children }: { url: string; children: string }) {
  if (!URL.canParse(url) || new URL(url).protocol !== 'https:') return null
  return <a href={url} target="_blank" rel="noopener noreferrer">{children}</a>
}

function FieldValue({ field, value, date }: {
  field: keyof typeof labels; value: Schema['VerifiedValue']['value']; date?: string
}) {
  if (typeof value === 'string') {
    if (field === 'official_website') return <SourceLink url={value}>Visit official website</SourceLink>
    if (field === 'accessibility') return <p>{value === 'mobility_access' ? 'Accessible to visitors with reduced mobility'
      : value === 'yes' ? 'Wheelchair access available'
      : value === 'partial' ? 'Partial wheelchair access' : 'No wheelchair access'}</p>
    if (field === 'booking') return <p>Advance booking {value}</p>
    return <p>{value}</p>
  }
  if ('timezone' in value) return <Hours hours={value} date={date} />
  // A free category (for example "under 18") is not free admission for everyone; unlabelled prices are the standard price.
  return <p>{value.status === 'free'
    ? (value.audience ? 'Free · ' + value.audience : 'Free admission')
    : String(value.amount) + ' ' + value.currency + ' · ' + (value.audience ?? 'Standard admission')}</p>
}

const reasons: Record<string, string> = {
  missing_credential: 'Live visitor information needs a server credential.',
  provider_failed: 'The live information provider did not respond.',
  provider_auth_failed: 'Live visitor research is unavailable because the research provider rejected the server credential.',
  provider_rate_limited: 'The research provider is busy. Try again in a few minutes.',
  response_incomplete: 'The provider returned an incomplete answer.',
  parse_failed: 'The provider answer could not be read.',
}
/** Causes that all mean "nothing could honestly be verified": one short, useful message instead of a technical one. */
const unverifiable = new Set(['no_usable_sources', 'source_blocked', 'source_rejected', 'identity_mismatch', 'no_verified_facts'])
const unverifiedMessage = 'Opening hours, prices and accessibility could not be verified automatically. Please check the official website before visiting.'
const limitNotices = {
  global: 'Fresh visitor information is paused for today because the shared research budget is used up. Saved information is still shown.',
  user: 'You have reached your daily limit for refreshing visitor information. Saved information is still shown.',
  attraction: 'This attraction was refreshed recently. Check again later.',
} as const
const sourceNames = {
  operator: 'Official source', tourism_authority: 'Tourism authority source',
  ticketing: 'Ticketing partner linked from the official site',
} as const

type Details = Schema['AttractionDetails']

/** A refresh may take up to the backend bound (30-50 s, see `refresh` in the backend); the client waits longer than that. */
export const refreshDeadlineMs = 60_000
/** Following a refresh that is still running: cheap reads every few seconds, for a bounded time only. */
export const followIntervalMs = 2_500
export const followLimitMs = 75_000

/** One status message for the whole panel: a limit, a temporary refresh problem or a blocked source, never several. */
function notice(data: Details | undefined, failed: boolean): string | null {
  if (!data) return failed ? 'Visitor information could not be refreshed right now.' : null
  const kept = Object.values(data.fields).some(info => info.status === 'verified')
  switch (data.status) {
    case 'disabled': return 'Live visitor information is disabled.'
    case 'provider_unconfigured': return 'The live information provider needs server configuration.'
    case 'busy': return 'Visitor information is still being checked. It will appear here when ready.'
    case 'limit_reached': return limitNotices[data.limit_scope ?? 'global']
    case 'source_inaccessible': return kept ? 'Some details could not be checked right now. Verified information is shown below.' : unverifiedMessage
    default: break
  }
  if (data.reason && unverifiable.has(data.reason)) return kept ? 'Some details could not be verified. Verified information is shown below.' : unverifiedMessage
  const reason = data.reason ? reasons[data.reason] : undefined
  if (reason) return kept ? reason + ' Verified information is shown below.' : reason
  return failed || data.status === 'unavailable' ? 'Visitor information could not be refreshed right now.' : null
}

function pageSources(data: Details) {
  const pages = new Map<string, { kind: keyof typeof sourceNames; fields: string[]; retrieved: string }>()
  for (const field of Object.keys(labels) as (keyof typeof labels)[]) {
    const info = data.fields[field]
    if (!info || info.status === 'unknown') continue
    for (const source of info.sources ?? []) {
      const page = pages.get(source.source_url) ?? { kind: source.source_kind ?? 'operator', fields: [], retrieved: source.retrieved_at }
      if (!page.fields.includes(labels[field])) page.fields.push(labels[field])
      if (source.retrieved_at > page.retrieved) page.retrieved = source.retrieved_at
      pages.set(source.source_url, page)
    }
  }
  return Array.from(pages, ([url, page]) => ({ url, ...page }))
}

export function AttractionDetails({ trip, poi, date, saved = false }: {
  trip: string; poi: string; date?: string; saved?: boolean
}) {
  const [open, setOpen] = useState(false)
  const { account, epoch } = useAccount()
  const session = useSession()
  const cache = useQueryClient()
  const key = ['private', account.id, epoch, 'attraction-intelligence', trip, poi] as const
  const query = new URLSearchParams({ poi_id: poi })
  const following = useRef(0)
  const status = useQuery<Details>({
    queryKey: key, enabled: open, retry: retryRead, staleTime: 30_000,
    // While a refresh is running (started here, in another tab or by another user) read the saved result every
    // few seconds, at most `followLimitMs`; no further paid request is made by reading.
    refetchInterval: query => {
      if (query.state.data?.status !== 'busy') { following.current = 0; return false }
      following.current ||= Date.now()
      return Date.now() - following.current < followLimitMs ? followIntervalMs : false
    },
    queryFn: ({ signal }) => session.owned((token, active) =>
      request(path, 'GET', { token, signal: active, query }, { tripId: trip }), signal),
  })
  const refresh = useMutation({
    mutationFn: () => session.owned((token, signal) =>
      request(path, 'POST', { token, signal, query, timeoutMs: refreshDeadlineMs }, { tripId: trip }), undefined, 'write'),
    onSuccess: data => cache.setQueryData(key, data),
    // The server keeps working after a lost or timed-out request and stores what it verified: read it back
    // (status 'busy' while it runs) instead of reporting a failure.
    onError: () => { void status.refetch() },
  })
  const { mutate } = refresh
  const attempted = useRef<string>(undefined)
  const refreshRecommended = status.data?.refresh_recommended
  const missing = (Object.keys(labels) as (keyof typeof labels)[]).filter(field =>
    !status.data?.fields[field] || status.data.fields[field].status === 'unknown')
  const phase = status.data?.status
  // While a running refresh is followed, the steady 'still being checked' message replaces the spinner (no flicker per read).
  const checking = refresh.isPending || (status.isFetching && phase !== 'busy')
  // A failed request only matters until the saved state has been read again afterwards.
  const failed = refresh.isError && status.dataUpdatedAt < refresh.submittedAt
  const message = notice(status.data, failed)
  const canRetry = failed || phase === 'unavailable' || phase === 'source_inaccessible'
  const sources = status.data ? pageSources(status.data) : []
  useEffect(() => {
    // The local demo sets auto_refresh=false: a paid refresh then starts only from the button below, never from opening the panel.
    if (open && status.data?.enabled && status.data.auto_refresh !== false && refreshRecommended && phase !== 'busy' && attempted.current !== poi) {
      attempted.current = poi
      mutate()
    }
  }, [open, status.data?.enabled, status.data?.auto_refresh, refreshRecommended, phase, mutate, poi])
  return <details className="reason" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Attraction details</summary>
    {open && <>
      <ImageAttribution trip={trip} poi={poi} />
      {saved && <p className="subtle">Current visitor information. Your saved schedule is unchanged.</p>}
      {checking && <p role="status"><Busy>Checking visitor information</Busy></p>}
      {!checking && message && <p className="subtle" role="status">{message}</p>}
      {status.isError && <p>Visitor information unavailable. <Button tone="secondary" onClick={() => void status.refetch()}>Try again</Button></p>}
      {!checking && !canRetry && status.data?.enabled && status.data.auto_refresh === false && refreshRecommended && phase !== 'busy' && <p>
        <Button tone="secondary" disabled={refresh.isPending} onClick={() => mutate()}>Check visitor information</Button>{' '}
        <span className="subtle">This may use the AI budget of the demo session.</span></p>}
      {!checking && canRetry && <p>
        <Button tone="secondary" disabled={refresh.isPending} onClick={() => mutate()}>Check again</Button></p>}
      {status.data && <dl className="stack">{(Object.keys(labels) as (keyof typeof labels)[]).map(field => {
        const info = status.data.fields[field]
        if (!info || info.status === 'unknown') return null
        const fieldSources = info.sources ?? []
        const newest = fieldSources.map(source => source.retrieved_at).sort().at(-1) ?? ''
        const values = new Map(info.sources?.flatMap(source => source.values
          .map(({ value }) => [JSON.stringify(value), value] as const)))
        return <div key={field}>
          <dt><strong>{labels[field]}</strong></dt>
          <dd>
            {info.status === 'verified' && values.size > 0 ? Array.from(values, ([key, value]) =>
              <FieldValue key={key} field={field} value={value} date={date} />)
              : <p>{labels[field]} {info.status === 'stale' ? 'has expired' : 'differs between sources'}</p>}
            {fieldSources.length > 0 && <p className="subtle">
              {Array.from(new Set(fieldSources.map(source => sourceNames[source.source_kind ?? 'operator']))).join(' · ')}
              {info.status === 'stale' ? ' · Previously checked ' : ' · Retrieved '}
              <time dateTime={newest}>{new Date(newest).toLocaleDateString('en')}</time>
              {fieldSources.some(source => source.method === 'semantic') && ' · Read from the page by AI; every value was matched to the page text'}
            </p>}
          </dd>
        </div>
      })}</dl>}
      {sources.length > 0 && <div className="subtle">
        <strong>Sources</strong>
        <ul>{sources.map(page => <li key={page.url}>
          <SourceLink url={page.url}>{sourceNames[page.kind]}</SourceLink> · {page.fields.join(', ')}
        </li>)}</ul>
      </div>}
      {status.data && !checking && missing.length > 0 &&
        <p className="subtle">Unavailable · {missing.map(field => labels[field]).join(', ')}</p>}
      {status.data?.listed_website && !checking && <p className="subtle">Website named in the catalog (not verified):{' '}
        <a href={status.data.listed_website} target="_blank" rel="noopener noreferrer">{new URL(status.data.listed_website).hostname.replace(/^www\./, '')}</a></p>}
      {status.isSuccess && <small>Visitor information may change.</small>}
    </>}
  </details>
}
