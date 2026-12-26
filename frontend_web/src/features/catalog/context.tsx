
import { createContext, useContext, useState } from 'react'
import type { ReactNode } from 'react'
import type { Trip } from '../../api/contracts'
import type { Destination, Schema } from './model'

type Selected = { catalogId: string; name: string; destinationId?: string; draft: Schema['DraftItinerary']; item: Schema['ItineraryItem'] }
type CatalogContext = {
  destinations: Record<string, Destination>
  selectDestination: (trip: string, destination: Destination) => void
  selections: Record<string, Selected[]>
  rememberSelection: (trip: string, selected: Selected) => void
  forgetSelection: (trip: string, item: string) => void
}
const Catalog = createContext<CatalogContext | null>(null)

export function CatalogSession({ children }: { children: ReactNode }) {
  const [destinations, setDestinations] = useState<Record<string, Destination>>({})
  const [selections, setSelections] = useState<Record<string, Selected[]>>({})
  return <Catalog.Provider value={{
    destinations, selections,
    selectDestination: (trip, destination) => setDestinations(previous => ({ ...previous, [trip]: destination })),
    rememberSelection: (trip, selected) => setSelections(previous => ({
      ...previous, [trip]: [...(previous[trip] ?? []).filter(row => row.item.id !== selected.item.id), selected],
    })),
    forgetSelection: (trip, item) => setSelections(previous => ({
      ...previous, [trip]: (previous[trip] ?? []).filter(row => row.item.id !== item),
    })),
  }}>{children}</Catalog.Provider>
}

export function useCatalog() {
  const context = useContext(Catalog)
  if (!context) throw new Error('Catalog session unavailable')
  return context
}

export function useTripDestination(trip: Trip) {
  const { destinations } = useCatalog()
  return trip.destination ?? destinations[trip.id]
}
