import type { paths } from './schema'

type Method = 'GET' | 'POST' | 'PATCH' | 'PUT'
type ErrorKind = 'http' | 'network' | 'timeout' | 'invalid-response' | 'session'
type JsonContent<T> = T extends { content: { 'application/json': infer Content } } ? Content : never
type Operation<Path extends keyof paths, Verb extends Method> = paths[Path][Lowercase<Verb> & keyof paths[Path]]
type Success<Op> = Op extends { responses: infer Responses }
  ? 200 extends keyof Responses ? JsonContent<Responses[200]>
    : 201 extends keyof Responses ? JsonContent<Responses[201]>
    : 204 extends keyof Responses ? void : never
  : never
type Options<Op> = {
  signal?: AbortSignal
  token?: string
  timeoutMs?: number
  query?: URLSearchParams
  ifMatch?: string
} & (Op extends { requestBody: infer Body } ? { body: JsonContent<Body> } : { body?: never })
type Parameters<Path> = Path extends `${string}{thread_id}${string}` ? [parameters: { tripId: string; threadId: string }]
  : Path extends `${string}{proposal_id}${string}` ? [parameters: { tripId: string; proposalId: string }]
  : Path extends `${string}{version_id}${string}` ? [parameters: { tripId: string; versionId: string }]
    : Path extends `${string}{trip_id}${string}` ? [parameters: { tripId: string }] : []

export class ApiError extends Error {
  constructor(
    readonly kind: ErrorKind,
    readonly status?: number,
    readonly code?: string,
  ) {
    super(kind)
  }
}

const messages: Record<string, string> = {
  invalid_credentials: 'That email and password did not match. Check them and try again.',
  signup_rejected: 'We could not create this account. Check the email or try signing in.',
  signup_unavailable: 'Registration is unavailable right now.',
  weak_password: 'Use a password with at least six characters.',
  invalid_current_password: 'The current password is not correct.',
  password_unavailable: 'This account has no password that can be changed here.',
  profile_required: 'This account needs a profile before it can create a trip.',
  invalid_trip_destination: 'This destination is unavailable. Search for a destination and choose a result.',
  trip_destination_mismatch: 'Use the saved destination for this trip.',
  trip_dates_already_set: 'This trip already has both dates or is no longer a draft.',
  trip_dates_conflict: 'The trip changed while you saved its dates. Reopen it and review the current dates.',
  draft_conflict: 'The draft changed or this attraction is locked. Review the current itinerary before editing.',
  draft_duplicate: 'That day already contains this attraction.',
  draft_capacity: 'This draft exceeds the supported editor size.',
  auth_retry_required: 'Your session was renewed. Submit the form again to continue.',
  trip_not_draft: 'This action is only available for a draft trip.',
  itinerary_not_draft: 'This itinerary version can no longer be edited.',
  poi_not_found: 'This attraction is no longer available in the catalog.',
}

export function describeError(error: unknown): string {
  if (!(error instanceof ApiError)) return 'Something went wrong. Please try again.'
  if (error.code && Object.hasOwn(messages, error.code)) return messages[error.code]!
  if (error.kind === 'timeout') return 'The request took too long. Check your connection and try again.'
  if (error.kind === 'network') return 'TravelMind could not connect to the server.'
  if (error.kind === 'session' || error.status === 401) return 'Your session ended. Please sign in again.'
  if (error.status === 404) return 'This trip is unavailable.'
  if (error.status === 422) return 'Check the information you entered and try again.'
  if (error.status && error.status >= 500) return 'The TravelMind service is temporarily unavailable.'
  return 'TravelMind could not complete your request.'
}

function errorCode(payload: unknown): string | undefined {
  if (typeof payload !== 'object' || payload === null || !('error' in payload)) return
  const detail = payload.error
  if (typeof detail === 'object' && detail !== null && 'code' in detail && typeof detail.code === 'string'
    && /^[a-z][a-z0-9_]{1,79}$/.test(detail.code)) {
    return detail.code
  }
}

export async function request<Path extends keyof paths, Verb extends Method>(
  endpoint: Path,
  method: Verb,
  options: Options<Operation<Path, Verb>>,
  ...parameters: Parameters<Path>
): Promise<Success<Operation<Path, Verb>>> {
  return (await requestResponse(endpoint, method, options, ...parameters)).data
}

export async function requestResponse<Path extends keyof paths, Verb extends Method>(
  endpoint: Path,
  method: Verb,
  options: Options<Operation<Path, Verb>>,
  ...[parameters]: Parameters<Path>
): Promise<{ data: Success<Operation<Path, Verb>>; headers: Headers }> {
  let path: string = parameters ? endpoint.replace('{trip_id}', encodeURIComponent(parameters.tripId)) : endpoint
  if (parameters && 'proposalId' in parameters) path = path.replace('{proposal_id}', encodeURIComponent(parameters.proposalId))
  if (parameters && 'threadId' in parameters) path = path.replace('{thread_id}', encodeURIComponent(parameters.threadId))
  if (parameters && 'versionId' in parameters) path = path.replace('{version_id}', encodeURIComponent(parameters.versionId))
  const suffix = options.query?.size ? '?' + options.query.toString() : ''
  const deadline = AbortSignal.timeout(options.timeoutMs ?? (endpoint.startsWith('/auth/') ? 8_000 : 12_000))
  const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline
  const headers = new Headers({ Accept: 'application/json' })
  if (options.token) headers.set('Authorization', 'Bearer ' + options.token)
  if (options.ifMatch !== undefined) headers.set('If-Match', options.ifMatch)
  if (options.body !== undefined) headers.set('Content-Type', 'application/json')
  const init: RequestInit = { method, signal, headers, cache: 'no-store', credentials: 'omit', redirect: 'error' }
  if (options.body !== undefined) init.body = JSON.stringify(options.body)
  let response: Response
  let payload: unknown
  try {
    response = await fetch('/api' + path + suffix, init)
    signal.throwIfAborted()
    if (response.status === 204) {
      if (endpoint === '/auth/logout' || endpoint === '/auth/password' || endpoint === '/trips/{trip_id}/itinerary/draft')
        return { data: undefined as Success<Operation<Path, Verb>>, headers: response.headers }
      throw new ApiError('invalid-response', 204)
    }
    try {
      payload = await response.json()
    } catch {
      signal.throwIfAborted()
      if (response.ok) throw new ApiError('invalid-response', response.status)
    }
  } catch (error) {
    if (options.signal?.aborted) throw options.signal.reason
    if (deadline.aborted) throw new ApiError('timeout')
    if (error instanceof ApiError) throw error
    throw new ApiError('network')
  }
  if (!response.ok) throw new ApiError('http', response.status, errorCode(payload))
  if (!payload || typeof payload !== 'object') throw new ApiError('invalid-response', response.status)
  return { data: payload as Success<Operation<Path, Verb>>, headers: response.headers }
}

export const isConflict = (error: unknown) => error instanceof ApiError && (error.status === 409 || error.status === 412)
export const isUncertainWrite = (error: unknown) => error instanceof ApiError && (
  ['network', 'timeout', 'invalid-response'].includes(error.kind) || (error.status ?? 0) >= 500
)

export function retryRead(failures: number, error: unknown): boolean {
  return failures < 1 && error instanceof ApiError
    && (error.kind === 'network' || error.kind === 'timeout' || error.status === 503)
}
