
import { useState } from 'react'
import { Button, Field } from '../../components/controls'
import { categories, rankingNames } from './model'
import type { Category, Schema } from './model'

export type CatalogFilters = { radius: number; limit: number; categories: Category[]; method: Schema['RankingMethod'] }
export const defaultFilters: CatalogFilters = { radius: 10, limit: 20, categories: [], method: 'personalized' }

export function Filters({ mode, initial, apply }: {
  mode: 'discover' | 'recommendations'; initial: CatalogFilters; apply: (filters: CatalogFilters) => void
}) {
  const [radius, setRadius] = useState(String(initial.radius))
  const [limit, setLimit] = useState(String(initial.limit))
  const [selected, setSelected] = useState(initial.categories)
  const [method, setMethod] = useState(initial.method)
  const recommendations = mode === 'recommendations'
  return <form className="surface feature-panel" onSubmit={event => {
    event.preventDefault()
    apply({ radius: Number(radius), limit: Number(limit), categories: [...selected].sort(), method })
  }}>
    <h3>{recommendations ? 'Recommendation filters' : 'Discovery filters'}</h3>
    <div className="feature-fields">
      <Field label="Radius (km)" id="catalog-radius">
        <input className="input" id="catalog-radius" type="number" min="0.01" max="200" step="0.01" required
          value={radius} onChange={event => setRadius(event.target.value)} />
      </Field>
      <Field label="Result limit" id="catalog-limit">
        <input className="input" id="catalog-limit" type="number" min="1" max="100" required
          value={limit} onChange={event => setLimit(event.target.value)} />
      </Field>
      {recommendations && <Field label="Ranking" id="catalog-method">
        <select className="input" id="catalog-method" value={method} onChange={event => setMethod(event.target.value as Schema['RankingMethod'])}>
          <option value="personalized">{rankingNames.personalized}</option>
          <option value="unweighted">{rankingNames.unweighted}</option>
          <option value="distance">{rankingNames.distance}</option>
        </select>
      </Field>}
    </div>
    <fieldset className="category-filter">
      <legend>{recommendations ? 'Exclude categories' : 'Include categories'}</legend>
      <div className="category-options">{(Object.keys(categories) as Category[]).map(key => <label key={key}>
        <input type="checkbox" checked={selected.includes(key)}
          onChange={event => setSelected(event.target.checked ? [...selected, key] : selected.filter(value => key !== value))} />
        {categories[key]}
      </label>)}</div>
    </fieldset>
    <Button type="submit">Apply filters</Button>
  </form>
}
