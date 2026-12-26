import { ArrowRight, CalendarCheck, Compass, Eye, EyeOff, MailCheck, Sparkles } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, Navigate, useLocation } from 'react-router'
import { useSession, useSessionState } from '../../auth/context'
import { describeError } from '../../api/client'
import { Brand, Busy, Button, Field, Notice } from '../../components/controls'
import { nameError } from './names'

type Fields = Partial<Record<'first_name' | 'last_name' | 'email' | 'password' | 'confirm', string>>

function returnPath(value: unknown): string {
  if (value && typeof value === 'object' && 'returnTo' in value && typeof value.returnTo === 'string'
    && /^\/(?:account(?:\/preferences)?|trips(?:\/(?:new|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:\/(?:onboarding|preferences|discover|recommendations|memory|draft|manual|planner|smart|assistant|weather|itinerary(?:\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})?))?))?)$/i.test(value.returnTo))
    return value.returnTo
  return '/trips'
}

function AuthPage({ register }: { register: boolean }) {
  const session = useSession()
  const state = useSessionState()
  const location = useLocation()
  const [visible, setVisible] = useState(false)
  const [pending, setPending] = useState(false)
  const [fields, setFields] = useState<Fields>({})
  const [failure, setFailure] = useState('')
  const [confirmation, setConfirmation] = useState(false)
  const attempt = useRef<AbortController | null>(null)
  const form = useRef<HTMLFormElement>(null)
  useEffect(() => () => { attempt.current?.abort() }, [])
  const title = register ? 'Create your account' : 'Sign in'

  if (state.kind === 'restoring') return <main className="standalone-state" role="status"><Busy>Loading TravelMind</Busy></main>
  if (state.kind === 'authenticated') return <Navigate to={returnPath(location.state)} replace />

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (attempt.current) return
    const values = new FormData(event.currentTarget)
    const email = String(values.get('email') ?? '').trim()
    const password = String(values.get('password') ?? '')
    const firstName = String(values.get('first_name') ?? '').trim().replace(/\s+/g, ' ')
    const lastName = String(values.get('last_name') ?? '').trim().replace(/\s+/g, ' ')
    const confirm = String(values.get('confirm') ?? '')
    const errors: Fields = {}
    if (register) {
      errors.first_name = nameError(firstName)
      errors.last_name = nameError(lastName)
      if (confirm !== password) errors.confirm = 'The passwords do not match.'
    }
    if (email.length > 254 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) errors.email = 'Enter a valid email address.'
    if (!password || password.length > 1024 || (register && password.length < 6)) {
      errors.password = register ? 'Use at least six characters.' : 'Enter your password.'
    }
    setFields(Object.fromEntries(Object.entries(errors).filter(([, message]) => message)) as Fields)
    setFailure('')
    const first = (['first_name', 'last_name', 'email', 'password', 'confirm'] as const).find(key => errors[key]) ?? null
    if (first) {
      form.current?.querySelector<HTMLInputElement>('[name="' + first + '"]')?.focus()
      return
    }
    const controller = new AbortController()
    attempt.current = controller
    setPending(true)
    try {
      const result = await session.authenticate(register ? 'register' : 'sign-in',
        register ? { email, password, first_name: firstName, last_name: lastName } : { email, password }, controller.signal)
      if (result === 'confirmation-required') setConfirmation(true)
    } catch (error) {
      if (!controller.signal.aborted) setFailure(describeError(error))
    } finally {
      attempt.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return <main className="auth-stage">
    <div className="auth-backdrop" aria-hidden />
    <div className="auth-veil" aria-hidden />
    <svg className="auth-route" viewBox="0 0 1200 800" preserveAspectRatio="xMidYMid slice" aria-hidden focusable="false">
      <path className="trail" d="M-40 790 C 200 810, 420 770, 600 735 S 830 690, 940 655 S 1100 600, 1250 470" />
      {[[600, 735], [940, 655], [1160, 548]].map(([x, y]) => <g key={x}>
        <circle className="stop-ring" cx={x} cy={y} r="13" /><circle className="stop" cx={x} cy={y} r="5" />
      </g>)}
    </svg>
    <div className="auth-shell">
      <section className="auth-story" aria-label="About TravelMind">
        <Brand to="/sign-in" />
        <p className="overline">Adaptive trip planning</p>
        <p className="auth-headline">Your trip, planned around you.</p>
        <ul className="auth-points">
          <li><span className="point-icon"><Compass size={18} aria-hidden /></span>Recommendations shaped by your interests</li>
          <li><span className="point-icon"><CalendarCheck size={18} aria-hidden /></span>Day-by-day plans you review and approve</li>
          <li><span className="point-icon"><Sparkles size={18} aria-hidden /></span>Smart AI-powered itinerary planning</li>
        </ul>
      </section>
      <section className="auth-content">
        {confirmation ? <>
          <span className="icon-tile"><MailCheck size={23} aria-hidden /></span>
          <h1>Check your email</h1>
          <Notice kind="success">Open the confirmation email and follow its link. Then return here to sign in.</Notice>
          <Link className="button button--primary" to="/sign-in">Go to sign in <ArrowRight size={17} aria-hidden /></Link>
        </> : <>
          <h1>{title}</h1>
          <p className="page-description">{register ? 'Create an account to save trips in your personal workspace.' : 'Pick up where you left off with your trips.'}</p>
          {!register && state.reason === 'expired' && <Notice>Your session ended. Sign in again to continue.</Notice>}
          {!register && state.reason === 'signed-out' && <Notice kind="success">You’re signed out.</Notice>}
          {!register && state.reason === 'sign-out-unconfirmed' && <Notice>You’re signed out of this tab, but the server did not confirm revocation.</Notice>}
          <form className="stack auth-form" ref={form} noValidate onSubmit={event => void submit(event)} aria-busy={pending}>
            {failure && <Notice>{failure}</Notice>}
            {register && <div className="field-row">
              <Field id="first_name" label="First name" error={fields.first_name}>
                <input className="input" id="first_name" name="first_name" autoComplete="given-name" dir="auto" maxLength={60} required
                  aria-invalid={Boolean(fields.first_name)} aria-describedby={fields.first_name ? 'first_name-description' : undefined} />
              </Field>
              <Field id="last_name" label="Last name" error={fields.last_name}>
                <input className="input" id="last_name" name="last_name" autoComplete="family-name" dir="auto" maxLength={60} required
                  aria-invalid={Boolean(fields.last_name)} aria-describedby={fields.last_name ? 'last_name-description' : undefined} />
              </Field>
            </div>}
            <Field id="email" label="Email address" error={fields.email}>
              <input className="input" id="email" name="email" type="email" placeholder="you@example.com" autoComplete="email"
                dir="ltr" maxLength={254} required aria-invalid={Boolean(fields.email)} aria-describedby={fields.email ? 'email-description' : undefined} />
            </Field>
            <Field id="password" label="Password" error={fields.password} hint={register ? 'At least six characters.' : undefined}>
              <div className="password-input">
                <input className="input" id="password" name="password" type={visible ? 'text' : 'password'} dir="ltr"
                  autoComplete={register ? 'new-password' : 'current-password'} maxLength={1024} required
                  aria-invalid={Boolean(fields.password)} aria-describedby={fields.password || register ? 'password-description' : undefined} />
                <Button tone="quiet" className="icon-button password-toggle" aria-controls="password"
                  aria-label={visible ? 'Hide password' : 'Show password'} onClick={() => setVisible(value => !value)}>
                  {visible ? <EyeOff size={19} aria-hidden /> : <Eye size={19} aria-hidden />}
                </Button>
              </div>
            </Field>
            {register && <Field id="confirm" label="Confirm password" error={fields.confirm}>
              <input className="input" id="confirm" name="confirm" type={visible ? 'text' : 'password'} dir="ltr"
                autoComplete="new-password" maxLength={1024} required aria-invalid={Boolean(fields.confirm)}
                aria-describedby={fields.confirm ? 'confirm-description' : undefined} />
            </Field>}
            <Button type="submit" disabled={pending}>
              {pending ? <Busy>{register ? 'Creating account' : 'Signing in'}</Busy> : <>{title}<ArrowRight size={18} aria-hidden /></>}
            </Button>
          </form>
          <p className="auth-alt">{register ? 'Already have an account?' : 'New to TravelMind?'}{' '}
            <Link to={register ? '/sign-in' : '/register'} state={location.state}>{register ? 'Sign in' : 'Create an account'}</Link>
          </p>
        </>}
      </section>
    </div>
  </main>
}

export function SignIn() { return <AuthPage register={false} /> }
export function Register() { return <AuthPage register /> }
