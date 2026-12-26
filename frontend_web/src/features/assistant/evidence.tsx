
import { useState } from 'react'
import { Link } from 'react-router'
import type { Trip } from '../../api/contracts'
import { Notice } from '../../components/controls'
import { categoryName, countryName, distance, interests, localDate, rankingNames } from '../catalog/model'
import type { Schema } from '../catalog/model'
import { RecommendationCard } from '../catalog/recommendation-card'
import { AddToDraft, SelectionPanel } from '../drafts/selection'
import { useMemory } from '../memory/data'
import { calendarDate, timestamp, words } from '../planning/contracts'
import { tripPath } from '../trips/data'
import { evidenceFor } from './evidence-contracts'
import { PreferenceEvidence } from './preferences'
import { ReplanEvidence } from './replanning'

function Itinerary({ data, trip, snapshot }: { data: Schema['ItineraryResult']; trip: string; snapshot?: Snapshot }) {
  const base = tripPath(trip) + '/itinerary'
  return <section className={'evidence-section' + (snapshot ? ' evidence-snapshot' : '')}><h3>{snapshot ? 'Itinerary at the time of this answer' : 'Current itinerary'}</h3>
    {snapshot && <SnapshotNote snapshot={snapshot} />}
    {data.status === 'no_active_itinerary' ? <p>There is no approved itinerary for this trip.</p> : <>
      <p><Link to={base + '/' + data.version_id}>View full version {data.version_number}</Link></p>
      {data.truncated && <p>This is a partial list. Open the saved version for all visits.</p>}
      <ol className="evidence-list">{data.items?.map((visit, index) => <li key={index}>
        <strong dir="auto">{visit.name}</strong><span>{localDate(visit.date)}{visit.planned_start &&
          ' · ' + visit.planned_start.slice(0, 5)}{visit.planned_end && '–' + visit.planned_end.slice(0, 5)}</span>
      </li>)}</ol>
    </>}
  </section>
}

function Search({ data, trip, allowActions }: { data: Schema['POIResult']; trip: Trip; allowActions: boolean }) {
  const items = data.status === 'ok' ? data.items : undefined
  const results = <ul className="catalog-grid">{items?.map(place => <li className="surface catalog-card" key={place.poi_id}>
    <h3 dir="auto">{place.name}</h3><p>{categoryName(place.category)} · {distance(place.distance_km)} straight-line</p>
    {allowActions && <AddToDraft poi={place.poi_id} name={place.name} />}
  </li>)}</ul>
  return <section className="evidence-section"><h3>Catalog places</h3>
    {data.destination && <p dir="auto">{data.destination}</p>}
    {items?.length ? <>
      <p>{items.length} catalog results. Opening hours and availability are unverified here.</p>
      {allowActions ? <SelectionPanel trip={trip} trustSelectedDestination={false}>{results}</SelectionPanel> : results}
    </> : <p>{data.status === 'destination_required' ? 'A verified destination is required.' : 'No catalog results matched.'}</p>}
  </section>
}

function Recommendations({ data, trip, allowActions }: { data: Schema['RecommendationResult']; trip: Trip; allowActions: boolean }) {
  const ranking = data.ranking
  const memory = useMemory(allowActions && data.status === 'ok' && !!ranking?.results.length)
  const cards = <ol className="catalog-grid">{ranking?.results.map((item, index) => <RecommendationCard
    key={item.poi_id} item={item} position={index + 1} trip={trip.id} allowDraft={allowActions}
    memory={allowActions && !memory.isError ? memory.data : undefined} />)}</ol>
  return <section className="evidence-section"><h3>Recommendations</h3>
    {data.destination && <p dir="auto">{data.destination}</p>}
    {data.status === 'destination_required' && <p>A verified destination is required.</p>}
    {data.status === 'no_matches' && <p>No catalog recommendations matched.</p>}
    {ranking && <>
      <p>{rankingNames[ranking.applied_method]} · {ranking.result_count} results from {ranking.candidate_count} candidates.</p>
      {ranking.learned_personalization_applied && <p>Learned interests contributed to the ranking.</p>}
      {ranking.learned_ranking_adjusted && <p>Results were balanced by interest. Display order can differ from score order.</p>}
      {!!ranking.unsupported_interests.length && <p>Candidate evidence unavailable for {ranking.unsupported_interests.map(key => interests[key] ?? words(key)).join(', ')}.</p>}
      {ranking.results.length > 0 && allowActions
        ? <SelectionPanel trip={trip} trustSelectedDestination={false}>{cards}</SelectionPanel> : cards}
      {memory.isError && <p>Ratings are temporarily unavailable.</p>}
    </>}
    {!!data.unavailable_facts.length && <p>Unverified here: {data.unavailable_facts.map(words).join(', ')}.</p>}
  </section>
}

function Weather({ data, snapshot }: { data: Schema['WeatherResult']; snapshot?: Snapshot }) {
  const hasForecast = data.status === 'forecast' || data.status === 'partial_forecast'
  const metric = (value: number | null, unit?: string) => value === null || !unit ? 'Unavailable' : value + ' ' + unit
  return <section className={'evidence-section' + (snapshot ? ' evidence-snapshot' : '')}><h3>Trip weather</h3>
    {snapshot && <SnapshotNote snapshot={snapshot} />}
    {data.destination && <p><bdi>{data.destination}</bdi>{data.timezone && ' · ' + data.timezone}</p>}
    <p>{words(data.status)} · <a href="https://open-meteo.com/" target="_blank" rel="noreferrer">Open-Meteo</a></p>
    {calendarDate(data.forecast_window_start) && calendarDate(data.forecast_window_end) &&
      <p>Forecast window {localDate(data.forecast_window_start)}–{localDate(data.forecast_window_end)} (destination time).</p>}
    {timestamp(data.retrieved_at) && <p>Retrieved {new Intl.DateTimeFormat('en', {
      dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
    }).format(new Date(data.retrieved_at))} UTC.</p>}
    {hasForecast && <ul className="evidence-list weather-days">{data.days.map(day => <li key={day.date}><div>
      <h4>{localDate(day.date)} · {day.condition ?? 'Conditions unavailable'}</h4>
      <p>Low {metric(day.temperature_min, data.units?.temperature)} · High {metric(day.temperature_max, data.units?.temperature)}</p>
      <p>Precipitation chance {metric(day.precipitation_probability_max, data.units?.precipitation_probability)}
        {' · '}Expected {metric(day.precipitation_sum, data.units?.precipitation)} · Wind {metric(day.wind_speed_max, data.units?.wind_speed)}</p>
      {day.suggestions.includes('consider_indoor') && <p>Consider indoor options.</p>}
      {day.suggestions.includes('consider_shade_and_breaks') && <p>Consider shade and breaks.</p>}
    </div></li>)}</ul>}
    {data.unavailable_periods.map(period => <p key={period.start + period.reason}>
      {localDate(period.start)}{period.end !== period.start && '–' + localDate(period.end)} · {words(period.reason)}
    </p>)}
  </section>
}

const retrievalStatuses = ['evidence_retrieved', 'evidence_insufficient', 'retrieval_unavailable']

type SourceText = {
  title: string; label: string; keyword: string; snapshot: string; outdated: string; currency: string; revision: string
  notes: Record<Schema['KnowledgeAnswer']['evidence_status'], string>
}

// Stage 6.23E-R1: the Sources panel follows the reply language (he/en/ru); anything else falls back to English.
const sourceText: Record<'en' | 'he' | 'ru', SourceText> = {
  en: {
    title: 'Sources', label: 'Knowledge sources', revision: 'revision',
    keyword: 'Keyword matching only: semantic search was unavailable for this question.',
    snapshot: 'Archived Wikivoyage snapshot, not live-verified. Check current hours, prices and availability separately.',
    outdated: ' · may contain outdated prices or hours',
    currency: 'Current opening hours, prices, booking or accessibility could not be verified for this question; do not rely on the archived snapshot for them.',
    notes: {
      supported: 'Answer based on the archived Wikivoyage passages listed below.',
      partial: 'The available source covers only part of this question.',
      insufficient: 'The available knowledge source does not contain enough information to answer this.',
      unverified: 'The sources could not be matched to this answer, so it is not shown as source-based.',
      scope_unresolved: 'The trip destination could not be matched to the knowledge source.',
      unavailable: 'The destination knowledge source is temporarily unavailable. You can ask again in a moment.',
    },
  },
  he: {
    title: 'מקורות', label: 'מקורות מידע', revision: 'גרסה',
    keyword: 'התאמת מילות מפתח בלבד: החיפוש הסמנטי לא היה זמין לשאלה זו.',
    snapshot: 'תמונת מצב ארכיונית של Wikivoyage, לא אומתה בזמן אמת. יש לבדוק בנפרד שעות פתיחה, מחירים וזמינות עדכניים.',
    outdated: ' · ייתכן שכולל מחירים או שעות לא עדכניים',
    currency: 'לא ניתן היה לאמת עבור שאלה זו שעות פתיחה, מחירים, הזמנה או נגישות עדכניים; אין להסתמך עליהם בתמונת המצב הארכיונית.',
    notes: {
      supported: 'התשובה מבוססת על קטעי Wikivoyage הארכיוניים המפורטים להלן.',
      partial: 'המקור הזמין מכסה רק חלק מהשאלה.',
      insufficient: 'מקור הידע הזמין אינו מכיל מספיק מידע כדי לענות על כך.',
      unverified: 'לא ניתן היה להתאים את המקורות לתשובה, ולכן היא לא מוצגת כמבוססת מקורות.',
      scope_unresolved: 'לא ניתן היה להתאים את יעד הטיול למקור הידע.',
      unavailable: 'מקור הידע של היעד אינו זמין זמנית. אפשר לשאול שוב בעוד רגע.',
    },
  },
  ru: {
    title: 'Источники', label: 'Источники знаний', revision: 'версия',
    keyword: 'Только поиск по ключевым словам: семантический поиск для этого вопроса был недоступен.',
    snapshot: 'Архивный снимок Wikivoyage, не проверен в реальном времени. Актуальные часы работы, цены и доступность проверьте отдельно.',
    outdated: ' · может содержать устаревшие цены или часы работы',
    currency: 'Актуальные часы работы, цены, бронирование или доступность для этого вопроса проверить не удалось; не полагайтесь на архивный снимок.',
    notes: {
      supported: 'Ответ основан на архивных фрагментах Wikivoyage, перечисленных ниже.',
      partial: 'Доступный источник покрывает только часть вопроса.',
      insufficient: 'В доступном источнике знаний недостаточно информации для ответа.',
      unverified: 'Источники не удалось сопоставить с ответом, поэтому он не показан как основанный на источниках.',
      scope_unresolved: 'Направление поездки не удалось сопоставить с источником знаний.',
      unavailable: 'Источник знаний о направлении временно недоступен. Можно спросить ещё раз через минуту.',
    },
  },
}

// Stage 6.23D: retrieved passages are model input, never displayed raw. What the user sees is the validated source list below the answer.
// Stage 6.23E-R1: sources are numbered in the order the server validated them; the server rewrites the answer's passage references to the
// same [n] numbers, so the list is the key to the citations in the text (also after a reload, because both come from the stored message).
export function Sources({ knowledge, lang }: { knowledge: Schema['KnowledgeAnswer']; lang?: string }) {
  const text = sourceText[(lang === 'he' || lang === 'ru' ? lang : 'en')]
  return <section className="evidence-section chat-sources" aria-label={text.label}>
    <h3>{text.title}</h3>
    <p>{text.notes[knowledge.evidence_status]}</p>
    {knowledge.degraded && <p className="chat-basis">{text.keyword}</p>}
    {!!knowledge.sources.length && <ol className="evidence-list chat-source-list">{knowledge.sources.map((source, index) => <li key={source.ref}>
      <span className="chat-source-number" aria-hidden="true">[{index + 1}]</span>
      <span dir="auto">{source.url
        ? <a href={source.url} target="_blank" rel="noopener noreferrer nofollow"><bdi>{source.title}</bdi></a>
        : <bdi>{source.title}</bdi>}{source.section && <> · <bdi>{source.section}</bdi></>}</span>
      <span className="chat-muted"><bdi>{source.attribution}</bdi> · <bdi>{source.license}</bdi> · {text.revision} <bdi>{source.revision}</bdi>
        {source.time_sensitivity === 'possibly_time_sensitive' && text.outdated}</span>
    </li>)}</ol>}
    {knowledge.snapshot_notice && !!knowledge.sources.length && <p className="chat-basis">{text.snapshot}</p>}
    {knowledge.currency === 'snapshot_only' && <p className="chat-basis" role="note">{text.currency}</p>}
  </section>
}

function Knowledge({ data }: { data: Schema['KnowledgeResult'] }) {
  if (retrievalStatuses.includes(data.status)) return null
  const entity = data.status === 'grounded' ? data.entity : undefined
  return <section className="evidence-section"><h3>Grounded knowledge</h3>
    {entity ? <>
      <h4 dir="auto">{entity.name}</h4><dl className="knowledge-grid">
        {entity.country_code && <div><dt>Country</dt><dd>{countryName(entity.country_code)}</dd></div>}
        {entity.timezone && <div><dt>Timezone</dt><dd>{entity.timezone}</dd></div>}
        {entity.category && <div><dt>Category</dt><dd>{categoryName(entity.category)}</dd></div>}
        <div><dt>Source</dt><dd>{words(entity.source.kind)}{entity.source.reference && <> · <bdi>{entity.source.reference}</bdi></>}</dd></div>
      </dl>
    </> : <p>{data.status === 'unsupported_knowledge'
      ? 'The available sources cannot verify this information.' : words(data.status)}</p>}
    {!!data.choices.length && <ul className="evidence-list">{data.choices.map((choice, index) => <li key={index}>
      <bdi>{choice.name}</bdi><span>{distance(choice.distance_km)}</span>
    </li>)}</ul>}
    {!!data.missing_properties.length && <p>Missing: {data.missing_properties.map(words).join(', ')}.</p>}
    {!!data.unverified_properties.length && <p>Unverified: {data.unverified_properties.map(words).join(', ')}.</p>}
  </section>
}

const factNames: Record<string, string> = {
  opening_hours: 'Opening hours', price: 'Admission', accessibility: 'Accessibility', booking: 'Booking',
  official_website: 'Official website', restrictions: 'Restrictions',
}

const hostOf = (url: string) => { try { return new URL(url).hostname } catch { return 'source' } }

// Stage 6.23F-R1: a card restored after a reload is a frozen copy of what was shown with the answer. It is labelled as such, keeps its
// original retrieval times and statuses, shows when a fact was due for re-checking and never looks newly verified.
export type Snapshot = { savedAt?: string; lang?: string }

const snapshotText = {
  en: { note: 'Saved copy of the information shown with this answer', at: 'saved', verifiedOn: 'saved as verified on', expired: 'expired: was due for re-checking on',
    until: 'valid until', notChecked: 'It was not re-checked when this page was loaded and may be out of date. Ask again for current information.' },
  he: { note: 'עותק שמור של המידע שהוצג עם תשובה זו', at: 'נשמר', verifiedOn: 'נשמר כמאומת ב־', expired: 'פג תוקף: היה אמור להיבדק מחדש ב־',
    until: 'תקף עד', notChecked: 'המידע לא נבדק מחדש בעת טעינת הדף וייתכן שאינו עדכני. אפשר לשאול שוב כדי לקבל מידע עדכני.' },
  ru: { note: 'Сохранённая копия информации, показанной с этим ответом', at: 'сохранено', verifiedOn: 'сохранено как проверенное', expired: 'устарело: требовалась повторная проверка',
    until: 'действительно до', notChecked: 'При загрузке страницы информация не перепроверялась и может быть устаревшей. Спросите ещё раз, чтобы получить актуальные данные.' },
}
const snapshotWords = (lang?: string) => snapshotText[lang === 'he' || lang === 'ru' ? lang : 'en']
const when = (value: string, lang?: string) => new Intl.DateTimeFormat(lang === 'he' || lang === 'ru' ? lang : 'en',
  { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value))

function SnapshotNote({ snapshot }: { snapshot: Snapshot }) {
  const text = snapshotWords(snapshot.lang)
  return <p className="chat-basis snapshot-note" role="note" dir="auto">{text.note}
    {snapshot.savedAt && timestamp(snapshot.savedAt) && <> ({text.at} <bdi>{when(snapshot.savedAt, snapshot.lang)}</bdi>)</>}. {text.notChecked}</p>
}

function AttractionFacts({ data, snapshot }: { data: Schema['AttractionInfoResult']; snapshot?: Snapshot }) {
  const text = snapshotWords(snapshot?.lang)
  const [now] = useState(() => Date.now())   // fixed when the card is shown: expiry is judged against the time of viewing, not re-verified
  return <section className={'evidence-section' + (snapshot ? ' evidence-snapshot' : '')}><h3>Visitor information</h3>
    {snapshot && <SnapshotNote snapshot={snapshot} />}
    {data.name && <h4 dir="auto">{data.name}</h4>}
    {data.status !== 'ok' ? <p>{words(data.status)}</p> : <>
      <dl className="knowledge-grid">{data.facts?.map(fact => {
        const expired = !!snapshot && !!fact.valid_until && timestamp(fact.valid_until) && Date.parse(fact.valid_until) <= now
        return <div key={fact.field}>
          <dt>{factNames[fact.field] ?? words(fact.field)}</dt>
          <dd><bdi>{fact.summary ?? 'Not verified'}</bdi> · {snapshot && fact.status === 'verified' && fact.retrieved_at && timestamp(fact.retrieved_at)
            ? <>{text.verifiedOn} <bdi>{when(fact.retrieved_at, snapshot.lang)}</bdi></> : words(fact.status)}
            {fact.source_urls?.[0] && <> · <bdi>{hostOf(fact.source_urls[0])}</bdi></>}
            {snapshot && fact.valid_until && timestamp(fact.valid_until) && <span className={'chat-muted' + (expired ? ' snapshot-expired' : '')}>
              {' · '}{expired ? text.expired : text.until} <bdi>{when(fact.valid_until, snapshot.lang)}</bdi></span>}</dd>
        </div>
      })}</dl>
      <p>Unknown means not verified, not closed or free. Check the official source before you go.</p>
    </>}
  </section>
}

export function Evidence({ value, trip, allowActions, snapshot }: { value: unknown; trip: Trip; allowActions: boolean; snapshot?: Snapshot }) {
  const data = evidenceFor(value, trip.id)
  switch (data?.tool) {
    case 'get_current_itinerary': return <Itinerary data={data} trip={trip.id} snapshot={snapshot} />
    case 'search_trip_pois': return <Search data={data} trip={trip} allowActions={allowActions} />
    case 'recommend_trip_pois': return <Recommendations data={data} trip={trip} allowActions={allowActions} />
    case 'propose_preference_changes': return <PreferenceEvidence evidence={data} trip={trip} allowActions={allowActions} />
    case 'preview_trip_changes': return <ReplanEvidence evidence={data} trip={trip.id} allowActions={allowActions} />
    case 'get_trip_weather': return <Weather data={data} snapshot={snapshot} />
    case 'get_trip_knowledge': return <Knowledge data={data} />
    case 'get_attraction_details': return <AttractionFacts data={data} snapshot={snapshot} />
    default: return <Notice kind="info">Some assistant evidence is unavailable to display.</Notice>
  }
}
