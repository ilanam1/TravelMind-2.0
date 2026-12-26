const namePattern = /^[\p{L}\p{M} '’.-]+$/u
export function nameError(raw: string): string | undefined {
  const value = raw.trim().replace(/\s+/g, ' ')
  if (!value) return 'This field is required.'
  if (value.length > 60) return 'Use at most 60 characters.'
  if (!/\p{L}/u.test(value) || !namePattern.test(value)) return 'Use letters, spaces, hyphens, apostrophes or periods only.'
}
