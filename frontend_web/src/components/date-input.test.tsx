import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { DateInput, displayDate, parseDisplayDate } from './date-input'

describe('DD/MM/YYYY date input', () => {
  it('parses and formats calendar dates without time zones', () => {
    expect(parseDisplayDate('24/12/2026')).toBe('2026-12-24')
    expect(parseDisplayDate('4.1.2027')).toBe('2027-01-04')
    expect(parseDisplayDate('2026-12-24')).toBe('2026-12-24')
    expect(parseDisplayDate('31/02/2026')).toBe('')
    expect(parseDisplayDate('24/12/26')).toBe('')
    expect(displayDate('2026-03-09')).toBe('09/03/2026')
    expect(displayDate('')).toBe('')
  })

  it('always shows the English placeholder and submits the ISO date', async () => {
    const seen = vi.fn()
    render(<form onSubmit={event => { event.preventDefault(); seen(new FormData(event.currentTarget).get('start')) }}>
      <label htmlFor="d">Start</label><DateInput id="d" name="start" /><button>Go</button></form>)
    const field = screen.getByLabelText('Start')
    expect(field).toHaveAttribute('placeholder', 'DD/MM/YYYY')
    await userEvent.type(field, '24122026')
    expect(field).toHaveValue('24/12/2026')
    await userEvent.click(screen.getByText('Go'))
    expect(seen).toHaveBeenCalledWith('2026-12-24')
  })

  it('flags impossible and out-of-range dates and keeps the value empty', async () => {
    const changed = vi.fn()
    render(<><label htmlFor="d">Day</label><DateInput id="d" name="day" min="2026-12-20" max="2026-12-26" onChange={changed} /></>)
    const field = screen.getByLabelText('Day')
    await userEvent.type(field, '31022026')
    expect(field).toHaveAttribute('aria-invalid', 'true')
    expect(changed).toHaveBeenLastCalledWith('')
    await userEvent.clear(field)
    await userEvent.type(field, '01012027')
    expect(field).toHaveAttribute('aria-invalid', 'true')
    await userEvent.clear(field)
    fireEvent.change(field, { target: { value: '2026-12-24' } })
    expect(field).toHaveValue('24/12/2026')
    expect(field).not.toHaveAttribute('aria-invalid')
  })
})
