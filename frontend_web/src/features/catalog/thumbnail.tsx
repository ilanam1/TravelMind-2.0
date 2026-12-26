import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Bed, Camera, Landmark, Moon, ShoppingBag, TreePine, Ticket, Utensils, Wrench } from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { request } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import type { Schema } from './model'
import { categoryName } from './model'

type Image = Schema['AttractionImage']
const BATCH_DELAY_MS = 40
const BATCH_SIZE = 24
const none: Image = { status: 'unavailable' }
const icons: Record<string, LucideIcon> = {
  accommodation: Bed, activities: Ticket, food_drink: Utensils, nature: TreePine,
  nightlife: Moon, shopping: ShoppingBag, sightseeing: Landmark, support: Wrench,
}

type Owned = ReturnType<typeof useSession>
type Pending = { entries: Map<string, Array<(value: Image) => void>>; timer?: ReturnType<typeof setTimeout> }
const pending = new Map<string, Pending>()

/** Coalesces every thumbnail requested in one render burst (across cards) into bounded requests per trip. */
function enqueue(session: Owned, trip: string, poi: string): Promise<Image> {
  const batch: Pending = pending.get(trip) ?? { entries: new Map() }
  pending.set(trip, batch)
  return new Promise(resolve => {
    batch.entries.set(poi, [...(batch.entries.get(poi) ?? []), resolve])
    batch.timer ??= setTimeout(() => {
      pending.delete(trip)
      const entries = [...batch.entries.entries()]
      for (let start = 0; start < entries.length; start += BATCH_SIZE) {
        const chunk = entries.slice(start, start + BATCH_SIZE)
        void session.owned((token, signal) => request('/trips/{trip_id}/attraction-images', 'POST',
          { token, signal, body: { poi_ids: chunk.map(([id]) => id) }, timeoutMs: 20_000 }, { tripId: trip }))
          .then(data => chunk.forEach(([id, waiting]) => waiting.forEach(done => done(data.images[id] ?? none))))
          .catch(() => chunk.forEach(([, waiting]) => waiting.forEach(done => done(none))))
      }
    }, BATCH_DELAY_MS)
  })
}

export function useAttractionImage(trip: string, poi: string, enabled: boolean) {
  const { account, epoch } = useAccount()
  const cache = useQueryClient()
  const session = useSession()
  return useQuery({
    queryKey: ['private', account.id, epoch, 'attraction-image', poi] as const,
    enabled, staleTime: 6 * 3_600_000, gcTime: 6 * 3_600_000, retry: false,
    queryFn: async () => {
      const image = await enqueue(session, trip, poi)
      // A transient provider failure is not remembered by the browser for long.
      if (image.status === 'unavailable') setTimeout(() => cache.removeQueries({ queryKey: ['private', account.id, epoch, 'attraction-image', poi] }), 60_000)
      return image
    },
  })
}

function useVisible() {
  const node = useRef<HTMLDivElement>(null)
  const [visible, setVisible] = useState(typeof IntersectionObserver === 'undefined')
  useEffect(() => {
    const element = node.current
    if (!element || visible) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setVisible(true); observer.disconnect() }
    }, { rootMargin: '200px' })
    observer.observe(element)
    return () => observer.disconnect()
  }, [visible])
  return [node, visible] as const
}

export function Thumbnail({ trip, poi, name, category, size = 'card' }: {
  trip: string; poi: string; name: string; category: string | null; size?: 'card' | 'detail'
}) {
  const [node, visible] = useVisible()
  const [broken, setBroken] = useState<string>()
  const image = useAttractionImage(trip, poi, visible).data
  const Icon = (category && icons[category]) || Landmark
  const url = image?.status === 'resolved' && image.thumbnail_url && broken !== image.thumbnail_url ? image.thumbnail_url : undefined
  return <div ref={node} className={'thumb thumb-' + size + (url ? ' thumb-photo' : ' thumb-placeholder')}
    data-thumb={url ? 'photo' : 'placeholder'}>
    {url
      ? <img src={url} alt={'Photo of ' + name} loading="lazy" decoding="async" referrerPolicy="no-referrer"
        width={320} height={240} onError={() => setBroken(url)} />
      : <span role="img" aria-label={categoryName(category) + ' category icon. No photo available.'}><Icon size={size === 'card' ? 22 : 34} aria-hidden /></span>}
  </div>
}

export function ImageAttribution({ trip, poi }: { trip: string; poi: string }) {
  const image = useAttractionImage(trip, poi, true).data
  if (image?.status !== 'resolved' || !image.page_url) return null
  return <p className="subtle thumb-credit"><Camera size={14} aria-hidden /> Photo: {image.author ?? 'Unknown author'} ·{' '}
    <a href={image.page_url} target="_blank" rel="noreferrer noopener">{image.provider ?? 'Wikimedia Commons'}</a>
    {image.license && <> · {image.license_url
      ? <a href={image.license_url} target="_blank" rel="noreferrer noopener">{image.license}</a> : image.license}</>}
  </p>
}
