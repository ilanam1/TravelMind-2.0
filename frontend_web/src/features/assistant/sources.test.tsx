// Stage 6.23D: source parsing and rendering. Sources are server-resolved metadata but are still treated as untrusted display data.
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { Sources } from './evidence'
import { safeSourceUrl, verifiedKnowledge, verifiedTurn } from './evidence-contracts'

const source = (extra = {}) => ({ ref: 'Pabcdef0123', refs: ['Pabcdef0123'], title: 'Rome', section: 'Understand > History',
  url: 'https://en.wikivoyage.org/wiki/Rome', revision: '4123', license: 'CC BY-SA 4.0', attribution: 'Wikivoyage contributors',
  kind: 'wikivoyage_snapshot', time_sensitivity: 'no_signal_detected', ...extra })
const answer = (extra = {}) => ({ evidence_status: 'supported', retrieval_strategy: 'dense', retrieval_mode: 'dense', degraded: false,
  sources: [source()], snapshot_notice: true, ...extra })

describe('safe source links', () => {
  it.each([
    ['https://en.wikivoyage.org/wiki/Rome', true], ['https://he.wikivoyage.org/wiki/x?oldid=1', true],
    ['http://en.wikivoyage.org/wiki/Rome', false], ['javascript:alert(1)', false], ['data:text/html,<script>alert(1)</script>', false],
    ['https://evil.example/wiki/Rome', false], ['https://en.wikivoyage.org.evil.example/', false],
    ['https://user:pw@en.wikivoyage.org/wiki/Rome', false], ['not a url', false], [42, false], [null, false],
  ])('%s', (value, safe) => expect(safeSourceUrl(value) !== null).toBe(safe))
})

describe('verified knowledge', () => {
  it('keeps validated sources for supported and partial answers only', () => {
    expect(verifiedKnowledge(answer())?.sources).toHaveLength(1)
    expect(verifiedKnowledge(answer({ evidence_status: 'partial' }))?.sources).toHaveLength(1)
    for (const status of ['insufficient', 'unverified', 'scope_unresolved', 'unavailable'])
      expect(verifiedKnowledge(answer({ evidence_status: status }))?.sources).toEqual([])
  })
  it('drops an unsafe link but keeps the title as text, and rejects malformed payloads', () => {
    const result = verifiedKnowledge(answer({ sources: [source({ url: 'javascript:alert(1)' })] }))
    expect(result?.sources[0]).toMatchObject({ title: 'Rome', url: null })
    expect(verifiedKnowledge(answer({ evidence_status: 'verified' }))).toBeUndefined()
    expect(verifiedKnowledge(answer({ sources: [{ title: 5 }] }))).toBeUndefined()
    expect(verifiedKnowledge(answer({ sources: 'x' }))).toBeUndefined()
    expect(verifiedKnowledge(null)).toBeUndefined()
  })
  it('bounds the number and length of sources', () => {
    const many = Array.from({ length: 30 }, (_, index) => source({ ref: 'P' + index, title: 'T'.repeat(900) }))
    const result = verifiedKnowledge(answer({ sources: many }))!
    expect(result.sources).toHaveLength(12)
    expect(result.sources[0]!.title.length).toBe(200)
  })
  it('is optional on a turn, so older and non-retrieval replies are unchanged', () => {
    const turn = verifiedTurn({ message: 'Hello', language: 'en', outcome: 'answered', evidence: [] })
    expect(turn.knowledge).toBeUndefined()
    expect(verifiedTurn({ message: 'שלום', language: 'he', outcome: 'answered', evidence: [], knowledge: answer() }).knowledge?.sources).toHaveLength(1)
  })
})

describe('Sources component', () => {
  it('renders a clickable, attributed source without raw HTML injection', () => {
    const knowledge = verifiedKnowledge(answer({ sources: [source({ title: '<img src=x onerror=alert(1)>Rome' })] }))!
    const { container } = render(<Sources knowledge={knowledge} />)
    const link = screen.getByRole('link')
    expect(link).toHaveAttribute('href', 'https://en.wikivoyage.org/wiki/Rome')
    expect(link).toHaveAttribute('rel', expect.stringContaining('noopener'))
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText(/CC BY-SA 4.0/)).toBeInTheDocument()
    expect(screen.getByText(/Wikivoyage contributors/)).toBeInTheDocument()
    expect(screen.getByText(/Archived Wikivoyage snapshot, not live-verified/)).toBeInTheDocument()
    expect(screen.queryByText(/Pabcdef0123/)).toBeNull()  // internal references are never labels
  })
  it('renders an unsafe link as plain text and marks possibly outdated snapshot facts', () => {
    const knowledge = verifiedKnowledge(answer({ sources: [source({ url: 'http://evil.example', time_sensitivity: 'possibly_time_sensitive' })] }))!
    render(<Sources knowledge={knowledge} />)
    expect(screen.queryByRole('link')).toBeNull()
    expect(screen.getByText(/may contain outdated prices or hours/)).toBeInTheDocument()
  })
  it.each([
    ['insufficient', /does not contain enough information/], ['unavailable', /temporarily unavailable/],
    ['unverified', /not shown as source-based/], ['scope_unresolved', /could not be matched to the knowledge source/],
  ])('shows a distinct, honest message for %s without sources', (status, pattern) => {
    render(<Sources knowledge={verifiedKnowledge(answer({ evidence_status: status }))!} />)
    expect(screen.getByText(pattern)).toBeInTheDocument()
    expect(screen.queryByRole('link')).toBeNull()
  })
  it('shows the partial-coverage message together with its sources', () => {
    render(<Sources knowledge={verifiedKnowledge(answer({ evidence_status: 'partial' }))!} />)
    expect(screen.getByText(/only part of this question/)).toBeInTheDocument()
    expect(screen.getByRole('link')).toBeInTheDocument()
  })
  it('labels degraded keyword-only retrieval and supports Hebrew and Russian titles', () => {
    const knowledge = verifiedKnowledge(answer({ degraded: true, retrieval_mode: 'lexical_only',
      sources: [source({ title: 'רומא', section: 'История', ref: 'P1' }), source({ title: 'Рим', ref: 'P2', url: null })] }))!
    render(<Sources knowledge={knowledge} />)
    expect(screen.getByText(/Keyword matching only/)).toBeInTheDocument()
    expect(screen.getByText('רומא').closest('span')).toHaveAttribute('dir', 'auto')
    expect(screen.getByText('Рим')).toBeInTheDocument()
  })
})

// Stage 6.23D-R1: freshness boundary and restored (persisted) sources.
describe('current-information boundary', () => {
  it('parses currency conservatively and defaults to not applicable', () => {
    expect(verifiedKnowledge(answer())?.currency).toBe('not_applicable')
    expect(verifiedKnowledge(answer({ currency: 'snapshot_only' }))?.currency).toBe('snapshot_only')
    expect(verifiedKnowledge(answer({ currency: 'verified_current_available' }))?.currency).toBe('verified_current_available')
    expect(verifiedKnowledge(answer({ currency: '<script>' }))?.currency).toBe('not_applicable')
  })
  it('shows the snapshot-only notice only when current information could not be verified', () => {
    const { unmount } = render(<Sources knowledge={verifiedKnowledge(answer({ currency: 'snapshot_only' }))!} />)
    expect(screen.getByRole('note').textContent).toMatch(/could not be verified/)
    unmount()
    render(<Sources knowledge={verifiedKnowledge(answer({ currency: 'verified_current_available' }))!} />)
    expect(screen.queryByRole('note')).toBeNull()
  })
  it('restores a stored source list through the same validation as a live reply', () => {
    const stored = { ...answer(), sources: [source({ url: 'https://evil.example/x' }), source({ ref: 'P2', title: 'Rome 2' })] }
    const restored = verifiedKnowledge(stored)!
    expect(restored.sources.map(item => item.url)).toEqual([null, 'https://en.wikivoyage.org/wiki/Rome'])
    expect(verifiedKnowledge(undefined)).toBeUndefined()
    expect(verifiedKnowledge({ evidence_status: 'supported', sources: [{ title: '' }] })).toBeUndefined()
  })
})

// Stage 6.23E-R1: numbered sources (the keys to the [n] citations in the answer) and localized panel text.
describe('numbered and localized sources', () => {
  const two = () => verifiedKnowledge(answer({ sources: [source({ title: 'Paris', ref: 'P1' }), source({ title: 'Louvre', ref: 'P2' })] }))!
  it('numbers sources in validated order, matching [n] in the answer', () => {
    render(<Sources knowledge={two()} />)
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(items[0]!.textContent).toMatch(/^\[1\]Paris/)
    expect(items[1]!.textContent).toMatch(/^\[2\]Louvre/)
    expect(screen.queryByText(/P1|P2/)).toBeNull()
  })
  it('is stable for the same stored message (restored sources number identically)', () => {
    const first = render(<Sources knowledge={two()} />)
    const before = first.container.textContent
    first.unmount()
    const again = render(<Sources knowledge={verifiedKnowledge(JSON.parse(JSON.stringify(two())))!} />)
    expect(again.container.textContent).toBe(before)
  })
  it.each([
    ['he', 'מקורות', /המקור הזמין מכסה רק חלק/], ['ru', 'Источники', /покрывает только часть/], ['en', 'Sources', /covers only part/],
    [undefined, 'Sources', /covers only part/], ['fr', 'Sources', /covers only part/],
  ])('localizes the panel for %s', (lang, heading, note) => {
    render(<Sources knowledge={verifiedKnowledge(answer({ evidence_status: 'partial' }))!} lang={lang} />)
    expect(screen.getByRole('heading', { name: heading })).toBeInTheDocument()
    expect(screen.getByText(note)).toBeInTheDocument()
  })
  it.each([['he', /אינו זמין זמנית/], ['ru', /временно недоступен/]])('localizes the unavailable message for %s', (lang, note) => {
    render(<Sources knowledge={verifiedKnowledge(answer({ evidence_status: 'unavailable' }))!} lang={lang} />)
    expect(screen.getByText(note)).toBeInTheDocument()
  })
})
