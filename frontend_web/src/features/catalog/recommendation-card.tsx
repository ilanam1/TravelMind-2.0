
import { MapPin } from 'lucide-react'
import { AddToDraft } from '../drafts/selection'
import { RatingControl } from '../memory/rating'
import { Thumbnail } from './thumbnail'
import { categoryName, distance, interests, originNames } from './model'
import type { Schema } from './model'

function Explanation({ item }: { item: Schema['Recommendation'] }) {
  return <details className="reason"><summary>Why this recommendation?</summary>
    {item.matched_interests.length > 0 ? <ul>{item.matched_interests.map(match => <li key={match.interest}>
      <strong>{interests[match.interest]}</strong>{match.preference_origin && match.preference_origin !== 'unspecified'
        ? ' · ' + originNames[match.preference_origin] : ''}
      <span> · Catalog evidence ({match.evidence.provider === 'osm' ? 'OpenStreetMap' : match.evidence.provider})</span>
    </li>)}</ul> : <p>{item.ranking_method === 'distance' ? 'Ordered by proximity to the destination.' : 'The catalog reports no matched interest evidence for this place.'}</p>}
    {!!item.unestablished_interests.length && <p>Unverified interests: {item.unestablished_interests.map(key => interests[key]).join(', ')}.</p>}
    <p>Ranking score {item.final_score.toFixed(3)} · Distance score {item.distance_score.toFixed(3)}. Scores compare candidates within this search.</p>
  </details>
}

export function RecommendationCard({ item, position, trip, memory, allowDraft = true }: {
  item: Schema['Recommendation']; position: number; trip: string; memory?: Schema['MemoryProfile']; allowDraft?: boolean
}) {
  return <li className="surface catalog-card">
    <header className="with-thumb"><Thumbnail trip={trip} poi={item.poi_id} name={item.name} category={item.category} />
      <div><span className="overline">{categoryName(item.category)}</span><span className="result-rank">#{position}</span>
        <h3 dir="auto">{item.name}</h3>
        {item.local_name && <p className="subtle local-name" dir="auto" lang="und">{item.local_name}</p>}</div></header>
    <p className="catalog-distance"><MapPin size={16} aria-hidden />{distance(item.distance_km)} straight-line</p>
    <Explanation item={item} />
    {allowDraft && <AddToDraft poi={item.poi_id} name={item.name} />}
    {memory && <RatingControl memory={memory} trip={trip} poi={item.poi_id} name={item.name} />}
  </li>
}
