// Stage 6.23F-R1: saved read-only cards. Validation of server-restored cards and their snapshot rendering (no network, no provider).
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'
import { draft } from '../../test/planning-fixtures'
import { Evidence } from './evidence'
import { evidenceFor, restoredCards } from './evidence-contracts'

const fact = (extra = {}) => ({ field: 'opening_hours', status: 'verified', summary: '09:00-17:00 | closed 25 December',
  source_urls: ['https://www.sainte-chapelle.fr/en/visite'], retrieved_at: '2026-12-05T09:36:00Z', valid_until: '2026-12-12T09:36:00Z',
  method: 'semantic', source_kind: 'operator', ...extra })
const attraction = (extra = {}) => ({ tool: 'get_attraction_details', status: 'ok', name: 'Sainte-Chapelle', enrichment: 'cached',
  limit_scope: null, facts: [fact(), fact({ field: 'price', status: 'stale', summary: null, valid_until: null })], choices: [], unverified_note: null, ...extra })
const weather = () => ({ tool: 'get_trip_weather', status: 'forecast', destination: 'Paris', timezone: 'Europe/Paris', source: 'Open-Meteo',
  source_url: 'https://open-meteo.com/', retrieved_at: '2026-12-05T09:00:00Z', forecast_window_start: '2026-12-05', forecast_window_end: '2026-12-06',
  units: { temperature: '°C', precipitation_probability: '%', precipitation: 'mm', wind_speed: 'km/h' },
  days: [{ date: '2026-12-05', temperature_min: 3, temperature_max: 7, precipitation_probability_max: 60, precipitation_sum: 1.2, wind_speed_max: 20,
    weather_code: 61, condition: 'Light rain', missing_fields: [], suggestions: [] }], unavailable_periods: [] })
const itinerary = () => ({ tool: 'get_current_itinerary', status: 'ok', version_id: '0a1b2c3d-1111-4222-8333-444455556666', version_number: 7,
  truncated: false, timezone: 'Europe/Paris', items: [{ id: 'x', poi_id: 'y', name: 'Louvre', date: '2026-12-05', position: 1,
    planned_start: '10:00:00', planned_end: '12:00:00' }], overview_complete: true })

function view(value: unknown, snapshot?: { savedAt?: string; lang?: string }) {
  return render(<MemoryRouter><Evidence value={value} trip={draft} allowActions={false} snapshot={snapshot} /></MemoryRouter>)
}

describe('restoredCards', () => {
  it('keeps only validated read-only informational cards, at most three', () => {
    const cards = restoredCards([attraction(), weather(), itinerary(), attraction()], draft.id)
    expect(cards.map(card => card.tool)).toEqual(['get_attraction_details', 'get_trip_weather', 'get_current_itinerary'])
  })
  it('never restores actionable, proposal or retrieval cards even when they are otherwise valid', () => {
    const search = { tool: 'search_trip_pois', status: 'ok', destination: 'Paris', items: [] }
    const knowledge = { tool: 'get_trip_knowledge', status: 'ok', entity: null, missing_properties: [], unverified_properties: [] }
    expect(evidenceFor(search, draft.id)).toBeDefined()
    expect(restoredCards([search, knowledge, { tool: 'preview_trip_changes', status: 'ok' }], draft.id)).toEqual([])
  })
  it('drops malformed cards and non-displayable statuses, and tolerates absent or wrong containers', () => {
    expect(restoredCards([attraction({ facts: 'bad' }), attraction({ status: 'attraction_not_found' }),
      { tool: 'get_trip_weather', status: 'forecast_unavailable', source: 'Open-Meteo', days: [], unavailable_periods: [] }, 42, null], draft.id)).toEqual([])
    expect(restoredCards(undefined, draft.id)).toEqual([])
    expect(restoredCards('x', draft.id)).toEqual([])
    expect(restoredCards({ tool: 'get_trip_weather' }, draft.id)).toEqual([])
  })
})

describe('saved card rendering', () => {
  it('labels visitor information as a saved copy with the original retrieval time and marks an expired fact', () => {
    const { container } = view(attraction(), { savedAt: '2026-12-05T10:00:00Z', lang: 'en' })
    expect(screen.getByRole('note')).toHaveTextContent(/Saved copy of the information shown with this answer/)
    expect(screen.getByRole('note')).toHaveTextContent(/not re-checked/)
    expect(screen.getByText(/saved as verified on/)).toBeInTheDocument()
    expect(screen.getByText(/expired: was due for re-checking on/)).toBeInTheDocument()
    expect(screen.getByText('Sainte-Chapelle')).toBeInTheDocument()
    expect(container.querySelector('button')).toBeNull()          // strictly read-only
    expect(container.querySelector('.evidence-snapshot')).not.toBeNull()
  })
  it('does not show a saved fact as newly verified: a not-yet-expired fact says "valid until", never "verified now"', () => {
    const future = new Date(Date.now() + 5 * 86_400_000).toISOString()
    view(attraction({ facts: [fact({ valid_until: future })] }), { savedAt: '2026-12-05T10:00:00Z', lang: 'en' })
    expect(screen.getByText(/valid until/)).toBeInTheDocument()
    expect(screen.queryByText(/expired/)).toBeNull()
    expect(screen.getByText(/saved as verified on/)).toBeInTheDocument()
  })
  it('keeps an unverified or stale saved status as it was', () => {
    view(attraction({ facts: [fact({ status: 'unknown', summary: null, valid_until: null })] }), { savedAt: '2026-12-05T10:00:00Z', lang: 'en' })
    expect(screen.getByText(/Not verified/)).toBeInTheDocument()
    expect(screen.queryByText(/saved as verified on/)).toBeNull()
  })
  it.each([['he', /עותק שמור/], ['ru', /Сохранённая копия/]])('shows the saved-copy note in %s', (lang, text) => {
    view(attraction(), { savedAt: '2026-12-05T10:00:00Z', lang })
    expect(screen.getByRole('note')).toHaveTextContent(text)
  })
  it('labels weather and the itinerary as saved snapshots and keeps the immutable version link', () => {
    view(weather(), { lang: 'en' })
    expect(screen.getByRole('note')).toBeInTheDocument()
    expect(screen.getByText(/Light rain/)).toBeInTheDocument()
  })
  it('renders the itinerary snapshot with a link to the saved version, not as the current itinerary', () => {
    view(itinerary(), { lang: 'en' })
    expect(screen.getByText('Itinerary at the time of this answer')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /View full version 7/ })).toBeInTheDocument()
    expect(screen.queryByText('Current itinerary')).toBeNull()
  })
  it('a live card is unchanged: no note and no snapshot class', () => {
    const { container } = view(attraction())
    expect(screen.queryByRole('note')).toBeNull()
    expect(container.querySelector('.evidence-snapshot')).toBeNull()
    expect(screen.queryByText(/saved as verified on/)).toBeNull()
  })
})
