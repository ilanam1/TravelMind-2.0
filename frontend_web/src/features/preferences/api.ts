
import { ApiError, requestResponse } from '../../api/client'
import type { Interest, Schema } from '../catalog/model'

export type PreferenceValues = Partial<Record<Interest, number>>
export type PreferenceRevision = { values: PreferenceValues; etag: string; onboardingComplete?: true }

export function isPreferenceTag(tag: unknown): tag is string {
  return typeof tag === 'string' && /^"[^"\r\n]+"$/.test(tag)
}

export function preferenceRevision(response: { data: Schema['StoredPreferences']; headers: Headers }): PreferenceRevision {
  const etag = response.headers.get('ETag')
  if (!isPreferenceTag(etag)) throw new ApiError('invalid-response')
  return { etag, values: response.data.interests,
    ...('onboarding_complete' in response.data && response.data.onboarding_complete === true ? { onboardingComplete: true as const } : {}) }
}

export async function savePreferencePatch(trip: string | undefined, token: string, signal: AbortSignal,
  ifMatch: string, body: Schema['TripPreferencePatch']) {
  const options = { token, signal, ifMatch, body }
  return preferenceRevision(trip
    ? await requestResponse('/trips/{trip_id}/preferences', 'PATCH', options, { tripId: trip })
    : await requestResponse('/preferences', 'PATCH', options))
}
