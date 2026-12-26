import type { Trip } from '../../api/contracts'
import { countryName } from '../catalog/model'

export const destinationLabel = (place: NonNullable<Trip['destination']>) =>
  place.name + ', ' + countryName(place.country_code)

const flexibleDate = (locale?: string) => new Intl.DateTimeFormat(locale || 'en', {
  timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric',
})

function utcDate(value: string): Date {
  return new Date(value + 'T00:00:00.000Z')
}

export function tripDates(trip: Pick<Trip, 'start_date' | 'end_date'>, locale?: string): string {
  const format = flexibleDate(locale)
  if (trip.start_date && trip.end_date) {
    return format.formatRange(utcDate(trip.start_date), utcDate(trip.end_date))
  }
  if (trip.start_date) return 'From ' + format.format(utcDate(trip.start_date))
  if (trip.end_date) return 'Ends ' + format.format(utcDate(trip.end_date))
  return 'Dates flexible'
}

export const travelerCount = (count: number) => String(count) + (count === 1 ? ' traveler' : ' travelers')

export const tripStatus: Record<Trip['status'], string> = {
  draft: 'Draft', planning: 'Planning', active: 'Active', completed: 'Completed', archived: 'Archived',
}
