
import type { components } from '../../api/schema'

export type Schema = components['schemas']
export type Interest = Schema['Interest']
export type Destination = Schema['Destination']
export type TripDestination = NonNullable<Schema['Trip']['destination']>
export type DestinationCenter = Destination | TripDestination
export type Category = NonNullable<Schema['RecommendationRequest']['excluded_categories']>[number]

export const interests: Record<Interest, string> = {
  nature: 'Nature', beaches: 'Beaches', history_culture: 'History & culture', museums_art: 'Museums & art',
  food: 'Food', nightlife: 'Nightlife', adventure: 'Adventure', shopping: 'Shopping',
}
export const categories: Record<Category, string> = {
  accommodation: 'Accommodation', activities: 'Activities', food_drink: 'Food & drink', nature: 'Nature',
  nightlife: 'Nightlife', shopping: 'Shopping', sightseeing: 'Sightseeing', support: 'Visitor services',
}
export const categoryName = (key: string | null) => key && Object.hasOwn(categories, key)
  ? categories[key as Category] : key?.replaceAll('_', ' ') || 'Category unavailable'
export const rankingNames: Record<Schema['RankingMethod'], string> = {
  personalized: 'Personalized', unweighted: 'Unweighted interests', distance: 'Nearest first',
}
export const originNames: Record<Schema['ResolvedInterest']['origin'], string> = {
  temporary: 'Request', trip: 'Trip preference', global: 'Global preference', learned: 'Learned from ratings', unspecified: 'Default',
}
export const countryName = (code: string | null) => code
  ? new Intl.DisplayNames(['en'], { type: 'region', fallback: 'code' }).of(code) ?? code : 'Country unavailable'
export const distance = (km: number) => new Intl.NumberFormat('en', { maximumFractionDigits: 2 }).format(km) + ' km'
export const localDate = (value: string) => new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeZone: 'UTC' })
  .format(new Date(value + 'T00:00:00Z'))

export function catalogKeys(account: string, epoch: number) {
  const base = ['private', account, epoch] as const
  const recommendations = [...base, 'recommendations'] as const
  return {
    preferences: (trip?: string) => [...base, 'preferences', trip ?? 'global'] as const,
    memory: [...base, 'memory'] as const,
    destinations: (trip: string, query: string, country: string) => [...base, 'destinations', trip, query, country] as const,
    discovery: (trip: string, parameters: string) => [...base, 'discovery', trip, parameters] as const,
    ranking: (trip?: string) => trip ? [...recommendations, trip] as const : recommendations,
    recommendation: (trip: string, body: Schema['RecommendationRequest']) => [...recommendations, trip, body] as const,
    items: (trip: string) => [...base, 'items', trip] as const,
    draftLayout: (trip: string) => [...base, 'draft-layout', trip] as const,
  }
}

export function rankingFilter(account: string, epoch: number, trip?: string, learnedOnly = false) {
  return {
    queryKey: catalogKeys(account, epoch).ranking(trip),
    predicate: (query: { queryKey: readonly unknown[] }) => {
      const body = query.queryKey[5] as Schema['RecommendationRequest'] | undefined
      return body?.method === 'personalized' || (!learnedOnly && body?.method === 'unweighted')
    },
  }
}
