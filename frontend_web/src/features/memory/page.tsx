
import { useState } from 'react'
import { BrainCircuit } from 'lucide-react'
import { describeError, isConflict, isUncertainWrite } from '../../api/client'
import { Busy, Button, Notice } from '../../components/controls'
import { Dialog } from '../../components/dialog'
import { interests } from '../catalog/model'
import { useMemory, useWriteMemory } from './data'

export function Component() {
  const query = useMemory()
  const write = useWriteMemory()
  const [reset, setReset] = useState(false)
  const memory = query.data
  return <section className="surface feature-panel">
    <div className="destination-summary"><span className="icon-tile"><BrainCircuit size={22} aria-hidden /></span>
      <div><h2>Personalized memory</h2><p>Your feedback can inform recommendations across your trips.</p></div></div>
    {query.isPending && <p role="status"><Busy>Loading personalized memory</Busy></p>}
    {query.isError && <Notice>Memory could not be loaded. {describeError(query.error)}{' '}
      <Button tone="secondary" onClick={() => void query.refetch()}>Reload memory</Button></Notice>}
    {memory && <>
      <p><strong>{memory.enabled ? 'Personalization enabled' : 'Personalization disabled'}</strong>
        {' · '}<span>{memory.feedback.length} saved {memory.feedback.length === 1 ? 'rating' : 'ratings'}</span></p>
      <p>Explicit trip and global preferences take precedence. Disabling personalization keeps your ratings for when you enable it again.</p>
      {!memory.writable && <Notice kind="info">Memory is read-only. Ratings and controls are currently unavailable.</Notice>}
      <div className="feature-actions">
        <Button tone="secondary" disabled={!memory.writable || write.busy || query.isError} onClick={() => {
          write.submit({ type: 'settings', enabled: !memory.enabled }, memory)
        }}>{memory.enabled ? 'Disable personalization' : 'Enable personalization'}</Button>
        <Button tone="quiet" disabled={!memory.writable || write.busy || query.isError || memory.feedback.length === 0}
          onClick={() => setReset(true)}>Reset learned memory</Button>
        {write.isPending && <span role="status"><Busy>Updating memory</Busy></span>}
      </div>
      {write.isSuccess && <Notice kind="success">{write.variables.action.type === 'reset' ? 'Learned memory reset.' : 'Memory setting saved.'}</Notice>}
      {write.isError && <Notice>{isConflict(write.error) ? 'Memory changed. Review the refreshed profile before trying again.'
        : isUncertainWrite(write.error) ? 'The change could not be confirmed. Check the refreshed profile before trying again.' : describeError(write.error)}</Notice>}
      <Dialog title="Reset learned memory?" closeLabel="Close reset confirmation" open={reset}
        onClose={() => setReset(false)}>
        <p>This clears your recorded ratings and the interests learned from them. Explicit preferences and the personalization setting stay as they are.</p>
        <div className="feature-actions">
          <Button tone="secondary" onClick={() => setReset(false)}>Keep my ratings</Button>
          <Button disabled={write.busy || query.isError} onClick={() => {
            setReset(false); write.submit({ type: 'reset' }, memory)
          }}>Clear ratings and learned interests</Button>
        </div>
      </Dialog>
      <h3>Learned interests</h3>
      {memory.learned_interests.every(item => item.feedback_count === 0) && <p>Rate catalog recommendations to build a feedback history.</p>}
      <ul className="evidence-list">{memory.learned_interests.filter(item => item.feedback_count > 0).map(item => <li key={item.interest}>
        <strong>{interests[item.interest]}</strong>
        <span>{item.weight == null ? 'Insufficient evidence for a learned weight' : 'Learned weight ' + item.weight + '/5'}</span>
        <span>{item.feedback_count} supporting {item.feedback_count === 1 ? 'rating' : 'ratings'} · Evidence strength {item.evidence_strength.toFixed(2)}</span>
      </li>)}</ul>
      <h3>Recorded ratings</h3>
      {memory.feedback.length === 0 ? <p>No ratings saved yet.</p> : <ul className="evidence-list">
        {memory.feedback.map(item => <li key={item.poi_id}><strong dir="auto">{item.poi_name}</strong><span>{item.rating}/5 · Catalog rating</span></li>)}
      </ul>}
    </>}
  </section>
}
