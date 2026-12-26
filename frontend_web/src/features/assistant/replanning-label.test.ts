import { describe, expect, it } from 'vitest'
import { replanLabel } from './replanning'

describe('replan failure labels (Stage 6.24)', () => {
  it('explains a mandatory visit in plain language instead of showing internal codes', () => {
    const label = replanLabel('invalid_change', 'mandatory_poi')
    expect(label).toContain('mandatory')
    expect(label).not.toMatch(/_|invalid change|mandatory poi/)
  })
  it('never shows a raw snake_case status or reason', () => {
    for (const [status, reason] of [['infeasible_constraints', null], ['clarification_required', 'ambiguous_poi'], ['invalid_change', 'request_downgraded']] as const) {
      expect(replanLabel(status, reason)).not.toMatch(/_/)
    }
  })
  it('falls back to readable words for an unknown code and omits an absent reason', () => {
    expect(replanLabel('some_new_status')).toBe('some new status')
    expect(replanLabel('invalid_change')).toBe('The change could not be prepared')
  })
})
