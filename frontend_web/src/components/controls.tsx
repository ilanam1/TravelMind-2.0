import { AlertCircle, Compass, LoaderCircle } from 'lucide-react'
import type { ComponentPropsWithoutRef, ReactNode } from 'react'
import { Link } from 'react-router'

type Tone = 'primary' | 'secondary' | 'quiet'

export function Button({ tone = 'primary', className, ...props }: ComponentPropsWithoutRef<'button'> & { tone?: Tone }) {
  return <button type="button" {...props} className={['button', 'button--' + tone, className].filter(Boolean).join(' ')} />
}

export function LinkButton({ to, children, tone = 'primary' }: { to: string; children: ReactNode; tone?: Tone }) {
  return <Link to={to} className={'button button--' + tone}>{children}</Link>
}

export function Brand({ to }: { to: string }) {
  return (
    <Link className="brand" to={to} aria-label="TravelMind home">
      <span className="brand-mark"><Compass size={22} strokeWidth={1.65} aria-hidden /></span>
      <span>TravelMind<span className="brand-dot">.</span></span>
    </Link>
  )
}

export function Notice({ children, kind = 'error' }: { children: ReactNode; kind?: 'error' | 'info' | 'success' }) {
  return <div className={'notice notice--' + kind} role={kind === 'error' ? 'alert' : 'status'}>
    <AlertCircle size={18} aria-hidden /> <div>{children}</div>
  </div>
}

export function Busy({ children }: { children: ReactNode }) {
  return <span className="busy"><LoaderCircle size={16} aria-hidden />{children}</span>
}

export function Field({ label, hint, error, id, children }: { label: string; hint?: string; error?: string; id: string; children: ReactNode }) {
  return <div className="field">
    <label htmlFor={id}>{label}</label>
    {children}
    {(error || hint) && <span id={id + '-description'} className={error ? 'field-error' : 'field-hint'}>{error || hint}</span>}
  </div>
}

export function PageHeading({ title, children }: { title: string; children?: ReactNode }) {
  return <header className="page-heading">
    <h1 dir="auto">{title}</h1>
    {children}
  </header>
}
