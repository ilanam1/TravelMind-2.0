import { CalendarDays } from 'lucide-react'
import { useRef, useState } from 'react'

/** Calendar dates are shown and typed as DD/MM/YYYY whatever the browser or operating-system language is (a native
 *  `<input type="date">` follows the browser UI language, so a Hebrew Windows shows a mixed Hebrew/English placeholder).
 *  The value exchanged with the application is always the ISO calendar date `YYYY-MM-DD`; no `Date` object or time zone is used. */
export function parseDisplayDate(text: string): string {
  const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text.trim())
  const local = /^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$/.exec(text.trim())
  const [year, month, day] = iso ? [iso[1], iso[2], iso[3]] : local ? [local[3], local[2]!.padStart(2, '0'), local[1]!.padStart(2, '0')] : []
  if (!year || !month || !day) return ''
  const probe = new Date(Date.UTC(Number(year), Number(month) - 1, Number(day)))
  const valid = probe.getUTCFullYear() === Number(year) && probe.getUTCMonth() === Number(month) - 1 && probe.getUTCDate() === Number(day)
  return valid ? `${year}-${month}-${day}` : ''
}

export function displayDate(value: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  return match ? `${match[3]}/${match[2]}/${match[1]}` : ''
}

function mask(raw: string): string {
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw.trim())) return displayDate(raw.trim())
  const digits = raw.replace(/\D/g, '').slice(0, 8)
  return [digits.slice(0, 2), digits.slice(2, 4), digits.slice(4)].filter(Boolean).join('/')
    + (digits.length === 2 || digits.length === 4 ? (raw.endsWith('/') ? '/' : '') : '')
}

export function DateInput({ id, name, value, defaultValue = '', min, max, required, disabled, onChange, className = 'input',
  'aria-invalid': invalid, 'aria-describedby': describedBy }: {
  id: string; name?: string; value?: string; defaultValue?: string; min?: string; max?: string; required?: boolean
  disabled?: boolean; onChange?: (iso: string) => void; className?: string
  'aria-invalid'?: boolean; 'aria-describedby'?: string
}) {
  const controlled = value !== undefined
  const [text, setText] = useState(displayDate(value ?? defaultValue))
  const picker = useRef<HTMLInputElement>(null)
  const iso = parseDisplayDate(text)
  // A change of the controlled value from outside (for example another day chosen elsewhere) replaces the text.
  const [seen, setSeen] = useState(value)
  if (controlled && value !== seen) {
    setSeen(value)
    if (value !== parseDisplayDate(text)) setText(displayDate(value))
  }
  const outside = !!iso && ((!!min && iso < min) || (!!max && iso > max))
  const wrong = (!!text && !iso) || outside
  const message = !!text && !iso ? 'Enter a date as DD/MM/YYYY.'
    : outside ? 'Choose a date between ' + displayDate(min ?? '') + ' and ' + displayDate(max ?? '') + '.' : ''
  function update(next: string) {
    setText(next)
    onChange?.(parseDisplayDate(next))
  }
  return <div className="date-input">
    <input id={id} className={className} type="text" inputMode="numeric" autoComplete="off" placeholder="DD/MM/YYYY" lang="en" dir="ltr"
      maxLength={10} value={text} required={required} disabled={disabled} data-date-invalid={wrong || undefined}
      aria-invalid={invalid || wrong || undefined} aria-describedby={describedBy}
      ref={element => element?.setCustomValidity(message)}
      onChange={event => update(mask(event.target.value))} />
    {name && <input type="hidden" name={name} value={iso} />}
    <button type="button" className="date-picker-button" aria-label="Open calendar" disabled={disabled}
      onClick={() => { try { picker.current?.showPicker() } catch { picker.current?.focus() } }}>
      <CalendarDays size={18} aria-hidden />
    </button>
    <input ref={picker} type="date" className="date-picker-native" tabIndex={-1} aria-hidden lang="en" min={min} max={max}
      value={iso} onChange={event => { if (event.target.value) update(displayDate(event.target.value)) }} />
  </div>
}
