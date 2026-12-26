import { X } from 'lucide-react'
import { useEffect, useId, useRef } from 'react'
import type { ReactNode } from 'react'
import { Button } from './controls'

export function Dialog({ open, onClose, title, children, closeLabel = 'Close menu' }: {
  open: boolean; onClose: () => void; title: string; children: ReactNode; closeLabel?: string
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const id = useId()
  useEffect(() => {
    const element = dialog.current
    if (open && !element?.open) element?.showModal()
    if (!open && element?.open) element.close()
  }, [open])
  return <dialog ref={dialog} className="dialog" aria-labelledby={id}
    onCancel={event => { event.preventDefault(); onClose() }}>
    <div className="dialog-header">
      <h2 id={id}>{title}</h2>
      <Button tone="quiet" className="icon-button" aria-label={closeLabel} onClick={onClose}><X aria-hidden size={20} /></Button>
    </div>
    {children}
  </dialog>
}
