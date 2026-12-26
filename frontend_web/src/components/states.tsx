import { Compass, Luggage } from 'lucide-react'
import type { ReactNode } from 'react'

export function EmptyState({ title, description, action, symbol = 'luggage' }: {
  title: string; description: string; action?: ReactNode; symbol?: 'luggage' | 'compass'
}) {
  const Icon = symbol === 'luggage' ? Luggage : Compass
  return <section className="empty-state">
    <span className="icon-tile"><Icon size={23} aria-hidden /></span>
    <h2>{title}</h2>
    <p>{description}</p>
    {action}
  </section>
}

export function LoadingCards({ label = 'Loading trips' }: { label?: string }) {
  return <div className="cards" role="status" aria-label={label}>
    {[1, 2, 3].map(n => <div className="skeleton-card" aria-hidden key={n}>
      <div className="skeleton skeleton-icon" /><div className="skeleton skeleton-title" />
      <div className="skeleton skeleton-line" /><div className="skeleton skeleton-line short" />
    </div>)}
  </div>
}
