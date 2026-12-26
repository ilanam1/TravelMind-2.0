import { KeyRound, Mail, UserRound } from 'lucide-react'
import { useState } from 'react'
import type { FormEvent } from 'react'
import { describeError, request } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, LinkButton, Notice, PageHeading } from '../../components/controls'
import { nameError } from '../auth/names'

function initials(first?: string | null, last?: string | null, fallback?: string | null) {
  const letters = [first, last].map(part => part?.trim().match(/\p{L}/u)?.[0]).filter(Boolean)
  return (letters.length ? letters.join('') : fallback?.trim().match(/\p{L}/u)?.[0] ?? '?').toUpperCase()
}

function ProfileForm() {
  const { account } = useAccount()
  const session = useSession()
  const [pending, setPending] = useState(false)
  const [errors, setErrors] = useState<Record<string, string | undefined>>({})
  const [outcome, setOutcome] = useState<{ ok: boolean; text: string }>()

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending) return
    const values = new FormData(event.currentTarget)
    const first = String(values.get('first_name') ?? '').trim().replace(/\s+/g, ' ')
    const last = String(values.get('last_name') ?? '').trim().replace(/\s+/g, ' ')
    const next = { first_name: nameError(first), last_name: nameError(last) }
    setErrors(next)
    setOutcome(undefined)
    if (next.first_name || next.last_name) return
    setPending(true)
    try {
      const updated = await session.owned((token, signal) => request('/auth/me', 'PATCH',
        { token, signal, body: { first_name: first, last_name: last } }), undefined, 'write')
      session.updateAccount(updated)
      setOutcome({ ok: true, text: 'Profile saved.' })
    } catch (error) {
      setOutcome({ ok: false, text: describeError(error) })
    } finally {
      setPending(false)
    }
  }

  const missing = !account.first_name && !account.last_name
  return <section className="surface account-details">
    <header>
      <span className="profile-avatar" aria-hidden>{initials(account.first_name, account.last_name, account.display_name ?? account.email)}</span>
      <h2>Profile</h2>
    </header>
    {missing && <Notice kind="info">Your account has no name yet. Add it below to complete your profile.</Notice>}
    {outcome && <Notice kind={outcome.ok ? 'success' : 'error'}>{outcome.text}</Notice>}
    <form className="stack" noValidate onSubmit={event => void save(event)} aria-busy={pending}
      key={(account.first_name ?? '') + '|' + (account.last_name ?? '')}>
      <div className="field-row">
        <Field id="profile-first" label="First name" error={errors.first_name}>
          <input className="input" id="profile-first" name="first_name" dir="auto" maxLength={60} autoComplete="given-name"
            defaultValue={account.first_name ?? ''} aria-invalid={Boolean(errors.first_name)}
            aria-describedby={errors.first_name ? 'profile-first-description' : undefined} />
        </Field>
        <Field id="profile-last" label="Last name" error={errors.last_name}>
          <input className="input" id="profile-last" name="last_name" dir="auto" maxLength={60} autoComplete="family-name"
            defaultValue={account.last_name ?? ''} aria-invalid={Boolean(errors.last_name)}
            aria-describedby={errors.last_name ? 'profile-last-description' : undefined} />
        </Field>
      </div>
      <dl className="account-fields">
        <div><dt><Mail size={17} aria-hidden /> Email address</dt><dd dir="auto">{account.email || 'Not provided'}</dd>
          <dd className="subtle">Email cannot be changed here.</dd></div>
      </dl>
      <div><Button type="submit" disabled={pending}>{pending ? <Busy>Saving</Busy> : 'Save profile'}</Button></div>
    </form>
  </section>
}

function PasswordForm() {
  const session = useSession()
  const [pending, setPending] = useState(false)
  const [errors, setErrors] = useState<Record<string, string | undefined>>({})
  const [outcome, setOutcome] = useState<{ ok: boolean; text: string }>()
  const [revision, setRevision] = useState(0)

  async function change(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending) return
    const values = new FormData(event.currentTarget)
    const current = String(values.get('current') ?? '')
    const next = String(values.get('next') ?? '')
    const confirm = String(values.get('confirm') ?? '')
    const found = {
      current: current ? undefined : 'Enter your current password.',
      next: next.length < 6 || next.length > 1024 ? 'Use at least six characters.' : next === current ? 'Choose a password different from the current one.' : undefined,
      confirm: confirm === next ? undefined : 'The passwords do not match.',
    }
    setErrors(found)
    setOutcome(undefined)
    if (found.current || found.next || found.confirm) return
    setPending(true)
    try {
      await session.owned((token, signal) => request('/auth/password', 'POST',
        { token, signal, body: { current_password: current, new_password: next } }), undefined, 'write')
      setRevision(value => value + 1) // clears the typed passwords
      setOutcome({ ok: true, text: 'Password changed. You stay signed in on this device.' })
    } catch (error) {
      setOutcome({ ok: false, text: describeError(error) })
    } finally {
      setPending(false)
    }
  }

  return <section className="surface account-details">
    <header><span className="icon-tile"><KeyRound size={23} aria-hidden /></span><h2>Change password</h2></header>
    {outcome && <Notice kind={outcome.ok ? 'success' : 'error'}>{outcome.text}</Notice>}
    <form className="stack" noValidate key={revision} onSubmit={event => void change(event)} aria-busy={pending}>
      <Field id="pw-current" label="Current password" error={errors.current}>
        <input className="input" id="pw-current" name="current" type="password" dir="ltr" autoComplete="current-password" maxLength={1024}
          aria-invalid={Boolean(errors.current)} aria-describedby={errors.current ? 'pw-current-description' : undefined} />
      </Field>
      <Field id="pw-next" label="New password" error={errors.next} hint="At least six characters.">
        <input className="input" id="pw-next" name="next" type="password" dir="ltr" autoComplete="new-password" maxLength={1024}
          aria-invalid={Boolean(errors.next)} aria-describedby="pw-next-description" />
      </Field>
      <Field id="pw-confirm" label="Confirm new password" error={errors.confirm}>
        <input className="input" id="pw-confirm" name="confirm" type="password" dir="ltr" autoComplete="new-password" maxLength={1024}
          aria-invalid={Boolean(errors.confirm)} aria-describedby={errors.confirm ? 'pw-confirm-description' : undefined} />
      </Field>
      <div><Button type="submit" disabled={pending}>{pending ? <Busy>Changing password</Busy> : 'Change password'}</Button></div>
    </form>
  </section>
}

export function Component() {
  return <div className="narrow-page">
    <PageHeading title="Account"><p>Manage the profile and security settings used to access your trips.</p></PageHeading>
    <ProfileForm />
    <PasswordForm />
    <section className="surface feature-panel">
      <h2 className="icon-heading"><UserRound size={20} aria-hidden /> Global preferences</h2>
      <p>Set the interests used for recommendations across your trips.</p>
      <LinkButton to="/account/preferences" tone="secondary">Manage global preferences</LinkButton>
    </section>
  </div>
}
