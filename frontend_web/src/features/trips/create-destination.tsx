import { useRef, useState } from 'react'
import { Busy, Button, Field, Notice } from '../../components/controls'
import { placeDetails, useDestinationSearch } from '../catalog/destination'
import type { Destination } from '../catalog/model'

const id = 'trip-destination'
const listId = id + '-results'
const optionId = (index: number) => listId + '-' + index
const canSelect = (place: Destination) => place.latitude !== null && place.longitude !== null
  && /^[A-Z]{2}$/.test(place.country_code ?? '')

export function CreateDestination({ value, onChange, error, disabled }: {
  value: Destination | null
  onChange: (place: Destination | null) => void
  error?: string
  disabled: boolean
}) {
  const [text, setText] = useState('')
  const [open, setOpen] = useState(false)
  const [highlighted, setHighlighted] = useState(-1)
  const field = useRef<HTMLInputElement>(null)
  const { query, enabled, searching } = useDestinationSearch('create-trip', text, '', open && !value && !disabled)
  const options = enabled && !query.isError ? (query.data?.results ?? []).filter(canSelect) : []
  const active = options[highlighted]

  function choose(place: Destination) {
    setText(place.name)
    setOpen(false)
    setHighlighted(-1)
    onChange(place)
  }

  return <div className="trip-destination-field" onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget)) {
      setOpen(false)
      setHighlighted(-1)
    }
  }}>
    <Field label="Destination" id={id} error={error} hint={value ? undefined : 'Search for a city and choose a result.'}>
      <input ref={field} id={id} name="destination" className="input" value={text} type="text" autoComplete="off"
        maxLength={100} placeholder="Search by city" role="combobox" aria-autocomplete="list"
        aria-expanded={options.length > 0} aria-controls={options.length ? listId : undefined}
        aria-activedescendant={active ? optionId(highlighted) : undefined}
        aria-required="true" aria-invalid={Boolean(error)} aria-describedby={error || !value ? id + '-description' : undefined}
        disabled={disabled} dir="auto" onFocus={() => setOpen(true)}
        onChange={event => {
          setText(event.target.value)
          setOpen(true)
          setHighlighted(-1)
          onChange(null)
        }}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing) return
          if (event.key === 'Escape' && open) {
            event.preventDefault()
            setOpen(false)
            setHighlighted(-1)
          }
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            if (value || !text.trim()) return
            event.preventDefault()
            setOpen(true)
            if (options.length) {
              const next = event.key === 'ArrowDown' ? (highlighted + 1) % options.length
                : highlighted <= 0 ? options.length - 1 : highlighted - 1
              setHighlighted(next)
              document.getElementById(optionId(next))?.scrollIntoView?.({ block: 'nearest' })
            }
          }
          if (event.key === 'Enter' && active) {
            event.preventDefault()
            choose(active)
          }
        }}
      />
    </Field>
    {value && <div className="feature-actions split">
      <span>{placeDetails(value)}</span>
      <Button tone="quiet" disabled={disabled} onClick={() => {
        setText('')
        onChange(null)
        field.current?.focus()
      }}>Clear destination</Button>
    </div>}
    {searching && <p role="status"><Busy>Searching destinations</Busy></p>}
    {enabled && query.isError && <Notice>Destination search is temporarily unavailable.{' '}
      <Button tone="secondary" onClick={() => void query.refetch()}>Retry search</Button>
    </Notice>}
    {enabled && query.isSuccess && !query.isFetching && options.length === 0 &&
      <p role="status">No usable destinations match this search.</p>}
    {options.length > 0 && <ul className="destination-results trip-destination-results" id={listId}
      role="listbox" aria-label="Matching destinations">
      {options.map((place, index) => <li key={place.geonameid} id={optionId(index)} role="option"
        aria-selected={highlighted === index} onMouseDown={event => event.preventDefault()} onClick={() => choose(place)}>
        <div><strong dir="auto">{place.name}</strong><p>{placeDetails(place)}</p></div>
      </li>)}
    </ul>}
  </div>
}
