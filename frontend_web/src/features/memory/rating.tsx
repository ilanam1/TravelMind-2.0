
import { Star } from 'lucide-react'
import { useId, useState } from 'react'
import { describeError, isConflict, isUncertainWrite } from '../../api/client'
import { Busy, Button, Notice } from '../../components/controls'
import type { Schema } from '../catalog/model'
import { useMemory, useWriteMemory } from './data'

export function RatingControl({ memory, trip, poi, name }: {
  memory: Schema['MemoryProfile']; trip: string; poi: string; name: string
}) {
  const id = useId()
  const saved = memory.feedback.find(item => item.catalog_id === poi)?.rating
  const [choice, setChoice] = useState<number>()
  const write = useWriteMemory()
  const selected = choice ?? saved
  if (!memory.writable || !poi) return saved ? <p>Saved rating {saved}/5</p> : null
  return <form className="rating" onSubmit={event => {
    event.preventDefault()
    if (selected !== undefined && selected !== saved) write.submit({ type: 'rating', trip, poi, rating: selected }, memory)
  }}>
    <fieldset disabled={write.busy}>
      <legend>Rate <bdi>{name}</bdi></legend>
      <div className="stars">
        {[1, 2, 3, 4, 5].map(value => <label key={value} className={value <= (selected ?? 0) ? 'star-on' : ''}>
          <input type="radio" className="sr-only" name={id} value={value} checked={selected === value}
            aria-label={value + ' out of 5'} onChange={() => { setChoice(value); write.reset() }} />
          <Star size={20} aria-hidden />
        </label>)}
      </div>
    </fieldset>
    <div className="feature-actions">
      <Button type="submit" tone="secondary" disabled={write.busy || selected === undefined || selected === saved}>
        {write.isPending ? <Busy>Saving rating</Busy> : 'Save rating'}
      </Button>
      {saved !== undefined && <span>Saved rating {saved}/5</span>}
    </div>
    {write.isSuccess && <p role="status">Rating saved.</p>}
    {write.isError && <Notice>{isConflict(write.error) ? 'Ratings changed. Review the refreshed profile and submit again if needed.'
      : isUncertainWrite(write.error) ? 'The rating could not be confirmed. Check the refreshed saved rating before trying again.'
        : describeError(write.error)}</Notice>}
  </form>
}

/** Compact rating entry for attraction cards in Manual and Smart planning and in saved itineraries. It reuses the single existing
 *  feedback endpoint and profile (`/memory`, `/trips/{id}/memory/feedback`); nothing is stored locally. */
export function PlaceRating({ trip, poi, name }: { trip: string; poi: string; name: string }) {
  const memory = useMemory()
  const [opened, setOpened] = useState(false)
  if (!memory.data || !poi) return null
  const saved = memory.data.feedback.find(item => item.catalog_id === poi)?.rating
  if (!memory.data.writable && saved === undefined) return null
  // The form is mounted the first time the card is opened, so long lists do not pay for one form per card.
  return <details className="reason place-rating" onToggle={event => { if (event.currentTarget.open) setOpened(true) }}>
    <summary>{saved !== undefined ? 'Your rating: ' + saved + '/5' : 'Rate this attraction'}</summary>
    {opened && <RatingControl memory={memory.data} trip={trip} poi={poi} name={name} />}
  </details>
}
