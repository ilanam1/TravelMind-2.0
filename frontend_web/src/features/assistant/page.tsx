import { useQuery, useQueryClient } from '@tanstack/react-query'
import { MessageSquarePlus, RotateCw, Send, Sparkles } from 'lucide-react'
import { Fragment, useEffect, useId, useRef, useState } from 'react'
import { ApiError, describeError, isUncertainWrite, request, retryRead } from '../../api/client'
import { useAccount, useSession } from '../../auth/context'
import { Busy, Button, Field, Notice } from '../../components/controls'
import { chatDeadline } from '../planning/contracts'
import { useTripWork } from '../planning/session'
import type { Turn } from '../planning/session'
import { useWorkspaceTrip } from '../trips/workspace'
import { useMessages, useThreads } from './conversations'
import type { StoredMessage } from './conversations'
import { Evidence, Sources } from './evidence'
import { evidenceFor, restoredCards, verifiedKnowledge, verifiedTurn } from './evidence-contracts'
import { Markdown } from './markdown'

const turnLimit = 16
const recoveryChecks = 20 // one read every 4 s: the server stops a request after 75 s, so a saved reply appears well within this
const recoveryDelay = 4_000
const maxMessage = 2000
const labels = { answered: 'Answer', preview: 'For review', clarification: 'Clarification needed', unsupported: 'Unavailable', failed: 'Request failed' }
const stamp = (iso: string) => new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(iso))
const outcomeOf = (message: StoredMessage) => {
  const value = message.metadata?.outcome
  return typeof value === 'string' && Object.hasOwn(labels, value) ? value as keyof typeof labels : undefined
}
const requestOf = (message: StoredMessage) => typeof message.metadata?.request_id === 'string' ? message.metadata.request_id : undefined

export function Component() {
  const trip = useWorkspaceTrip()
  return <Assistant key={trip.id} />
}

function Assistant() {
  const trip = useWorkspaceTrip()
  const { account, epoch } = useAccount()
  const session = useSession()
  const queryClient = useQueryClient()
  const { work, update, lock } = useTripWork(trip.id)
  const [message, setMessage] = useState('')
  const [selected, setSelected] = useState<string | 'new'>()
  const [checks, setChecks] = useState(0)
  const threadsAtSend = useRef(0)
  const input = useId()
  const end = useRef<HTMLDivElement>(null)
  const characters = Array.from(message.trim()).length
  const status = useQuery({
    queryKey: ['private', account.id, epoch, 'assistant-status', trip.id], staleTime: 10_000, retry: retryRead,
    queryFn: ({ signal }) => session.owned((token, active) => request('/trips/{trip_id}/agents/status', 'GET', {
      token, signal: active,
    }, { tripId: trip.id }), signal),
  })
  const threads = useThreads(trip.id)
  const activeThread = selected === 'new' ? null : selected ?? threads.data?.[0]?.id ?? null
  const history = useMessages(trip.id, activeThread)
  const availability = status.data?.status
  const remaining = status.data?.remaining_chat_turns
  const available = !status.isError && (availability === 'available' || availability === 'live_demo')
    && (remaining == null || remaining > 0)
  const ready = available && !threads.isPending && !(activeThread && history.query.isPending)
  const live = (work.turns ?? []).filter(turn => turn.thread === activeThread || (activeThread === null && turn.thread === null)
    || turn.reply?.thread_id === activeThread)
  const savedRequests = new Set(history.messages.filter(item => item.role === 'user').map(requestOf))
  const savedReplies = new Set(history.messages.filter(item => item.role === 'assistant').map(requestOf))
  const evidenceFor_ = new Map(live.filter(turn => turn.reply?.message_id).map(turn => [turn.reply!.message_id!, turn]))
  const liveByRequest = new Map(live.map(turn => [turn.requestId, turn]))
  // Only turns whose question is not saved yet belong after the saved history; an unanswered saved question keeps its own place.
  const tail = live.filter(turn => !savedRequests.has(turn.requestId) && !savedReplies.has(turn.requestId))
  // A timeout or lost connection does not mean the assistant failed: the server may still finish and save the reply.
  const unsettled = (work.turns ?? []).filter(turn => turn.error !== undefined && isUncertainWrite(turn.error) && !savedReplies.has(turn.requestId))
  const waiting = unsettled.length > 0 && checks < recoveryChecks && !work.chatPending
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['private', account.id, epoch, 'assistant-threads', trip.id] })
    void queryClient.invalidateQueries({ queryKey: ['private', account.id, epoch, 'assistant-messages', trip.id] })
  }
  useEffect(() => {
    if (!waiting) return
    const timer = setTimeout(() => { setChecks(count => count + 1); refresh() }, recoveryDelay)
    return () => clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [waiting, checks])
  useEffect(() => {
    // A first message in a new conversation: follow the conversation the server created once it is listed.
    if (selected === 'new' && unsettled.length > 0 && (threads.data?.length ?? 0) > threadsAtSend.current && threads.data?.[0]) {
      setSelected(threads.data[0].id)
    }
  }, [selected, unsettled.length, threads.data])

  async function send(prompt: string, retry?: Turn) {
    if (!ready || work.chatPending || Array.from(prompt).length === 0 || Array.from(prompt).length > maxMessage) return
    const unlock = lock('chat')
    if (!unlock) return
    setChecks(0)
    threadsAtSend.current = threads.data?.length ?? 0
    const id = retry?.id ?? (work.turns?.at(-1)?.id ?? 0) + 1
    const requestId = retry?.requestId ?? crypto.randomUUID()
    const thread = retry ? retry.thread : activeThread
    if (!retry) setMessage('')
    update(previous => ({ ...previous, chatPending: true, turns: [
      ...(previous.turns ?? []).filter(turn => turn.id !== id),
      { id, prompt, requestId, thread },
    ].slice(-turnLimit) }))
    const replace = (change: { reply: ReturnType<typeof verifiedTurn> } | { error: unknown }) =>
      update(previous => ({ ...previous, chatPending: false,
        turns: previous.turns?.map(turn => turn.id === id ? { ...turn, reply: undefined, error: undefined, ...change } : turn),
      }))
    try {
      const result = await session.owned((token, signal) => request('/trips/{trip_id}/agents/chat', 'POST', {
        token, signal, body: { message: prompt, client_request_id: requestId, ...(thread ? { thread_id: thread } : {}) },
        timeoutMs: chatDeadline,
      }, { tripId: trip.id }), undefined, 'write')
      const reply = verifiedTurn(result)
      replace({ reply })
      if (reply.thread_id) setSelected(reply.thread_id)
    } catch (error) { replace({ error }) }
    finally {
      unlock()
      void status.refetch()
      void queryClient.invalidateQueries({ queryKey: ['private', account.id, epoch, 'assistant-threads', trip.id] })
      void queryClient.invalidateQueries({ queryKey: ['private', account.id, epoch, 'assistant-messages', trip.id] })
      setTimeout(() => end.current?.scrollIntoView?.({ block: 'end' }), 50)
    }
  }

  const response = (turn: Turn) => {
    const reply = turn.reply
    return <div className="surface chat-response">
      <p className="chat-label">TravelMind{reply && ' · ' + labels[reply.outcome]}</p>
      {reply && <>
        <div dir="auto"><Markdown text={reply.message} lang={reply.language} /></div>
        {reply.knowledge_basis === 'general' || reply.knowledge_basis === 'mixed'
          ? <p className="chat-basis">Includes general background that was not independently verified.</p> : null}
        {reply.knowledge && <Sources knowledge={reply.knowledge} lang={reply.language} />}
        {reply.evidence.map((value, index) => <Evidence key={index} value={value} trip={trip}
          snapshot={reply.replayed ? { lang: reply.language } : undefined}
          allowActions={reply.outcome === 'answered' || (reply.outcome === 'preview' && (reply.action_state ?? 'proposal_ready') === 'proposal_ready')} />)}
        {reply.outcome === 'failed' && <div className="feature-actions"><Button tone="secondary" onClick={() => void send(turn.prompt, turn)}>
          <RotateCw size={15} aria-hidden /> Retry this message</Button></div>}
      </>}
      {turn.error !== undefined && isUncertainWrite(turn.error) && !(turn.error instanceof ApiError && turn.error.status === 503) && <Notice kind="info">
        {waiting
          ? 'The reply is taking longer than expected. Your message was sent, so nothing needs to be repeated. Checking for the saved reply…'
          : 'No saved reply was found yet. Your message was sent, so retrying will not create a duplicate request. Nothing in your itinerary was changed.'}{' '}
        <Button tone="secondary" onClick={() => { setChecks(0); refresh() }} disabled={waiting && work.chatPending}>Check now</Button>{' '}
        {!waiting && <Button tone="secondary" onClick={() => void send(turn.prompt, turn)}>
          <RotateCw size={15} aria-hidden /> Retry this message</Button>}
      </Notice>}
      {turn.error !== undefined && !(isUncertainWrite(turn.error) && !(turn.error instanceof ApiError && turn.error.status === 503)) && <Notice>{turn.error instanceof ApiError && turn.error.status === 503
        ? 'The assistant is temporarily unavailable. Check status before submitting a new request.'
        : describeError(turn.error)}{' '}
        <Button tone="secondary" onClick={() => void send(turn.prompt, turn)}>
          <RotateCw size={15} aria-hidden /> Retry this message</Button>
      </Notice>}
      {!reply && turn.error === undefined && <p role="status"><Busy>Working on your request</Busy></p>}
    </div>
  }

  const empty = !history.messages.length && !tail.length
  return <div className="feature-stack">
    <section className="surface feature-panel assistant-intro">
      <span className="icon-tile"><Sparkles size={21} aria-hidden /></span>
      <div><h2>Trip assistant</h2>
        <p>Ask about your trip in Hebrew, English or Russian: your saved itinerary, weather, attractions, opening hours or a change to preview.
          Changes are only proposals until you approve them.</p></div>
      {status.isPending && <p role="status"><Busy>Checking assistant availability</Busy></p>}
      {status.isError && <Notice>{describeError(status.error)}{' '}
        <Button tone="secondary" onClick={() => void status.refetch()}>Retry availability</Button></Notice>}
      {!status.isError && availability === 'disabled' && <Notice kind="info">The assistant is disabled on this server.</Notice>}
      {!status.isError && availability === 'provider_unavailable' && <Notice kind="info">The assistant provider is currently unavailable.</Notice>}
      {!status.isError && remaining === 0 && <Notice kind="info">{status.data?.scope === 'session' ? 'No demo chat turns remain for this session.' : 'No demo chat turns remain for this trip.'}</Notice>}
      {available && <p className="assistant-ready" role="status">Assistant available{remaining != null && ' · ' + remaining + ' demo turns remaining'}
      {status.data?.spend_cap_usd != null && ' · estimated spend up to $' + (status.data.estimated_spend_usd ?? 0).toFixed(3) + ' of $' + status.data.spend_cap_usd.toFixed(2)}
      {status.data?.attraction_spend_cap_usd != null && ' · attraction information today $' + (status.data.attraction_spend_usd ?? 0).toFixed(3) + ' of $' + status.data.attraction_spend_cap_usd.toFixed(2)}.</p>}
    </section>
    <div className="assistant-shell">
      <nav className="surface feature-panel assistant-threads" aria-label="Conversations">
        <div className="assistant-threads-head"><h3>Conversations</h3>
          <Button tone="secondary" onClick={() => setSelected('new')} disabled={work.chatPending}>
            <MessageSquarePlus size={15} aria-hidden /> New conversation</Button></div>
        {threads.isError && <Notice>Saved conversations could not be loaded.{' '}
          <Button tone="secondary" onClick={() => void threads.refetch()}>Retry</Button></Notice>}
        {!threads.isPending && !threads.isError && !threads.data?.length && <p className="chat-muted">No saved conversations yet.</p>}
        <ul className="thread-list">{threads.data?.map(thread => <li key={thread.id}>
          <button type="button" className="thread-item" aria-current={thread.id === activeThread ? 'true' : undefined}
            onClick={() => setSelected(thread.id)}>
            <span dir="auto" className="thread-title">{thread.title}</span>
            <bdi className="thread-time">{stamp(thread.updated_at)}</bdi>
          </button></li>)}</ul>
      </nav>
      <div className="assistant-main">
        {empty && ready && <section className="surface feature-panel"><h3>Try a question</h3>
          <div className="feature-actions">
            {['Show my current itinerary', 'Check tomorrow\'s weather and, if it will rain, propose indoor alternatives', 'What are the opening hours of the main attraction?'].map(prompt =>
              <Button key={prompt} tone="secondary" onClick={() => setMessage(prompt)}>{prompt}</Button>)}
          </div>
        </section>}
        {history.query.isError && <Notice>This conversation could not be loaded.{' '}
          <Button tone="secondary" onClick={() => void history.query.refetch()}>Retry</Button></Notice>}
        {!empty && <div className="chat-transcript" aria-label="Trip conversation">
          {history.query.hasNextPage && <Button tone="secondary" onClick={() => void history.query.fetchNextPage()}
            disabled={history.query.isFetchingNextPage}>Load earlier messages</Button>}
          {history.messages.map(item => {
            if (item.role === 'user') {
              const request_ = requestOf(item)
              const unanswered = request_ !== undefined && !savedReplies.has(request_)
              const pending = unanswered ? liveByRequest.get(request_) : undefined
              return <Fragment key={item.id}>
                <div className="chat-user"><p className="chat-label">You · <bdi><time dateTime={item.created_at}>{stamp(item.created_at)}</time></bdi></p>
                  <p dir="auto">{item.content}</p></div>
                {pending && <section className="chat-turn">{response(pending)}</section>}
                {unanswered && !pending && <section className="chat-turn"><div className="surface chat-response">
                  <p className="chat-label">TravelMind</p>
                  <p role="status">No reply was saved for this message.</p>
                  <div className="feature-actions"><Button tone="secondary" disabled={work.chatPending} onClick={() => void send(item.content,
                    { id: (work.turns?.at(-1)?.id ?? 0) + 1, prompt: item.content, requestId: request_!, thread: activeThread })}>
                    <RotateCw size={15} aria-hidden /> Retry this message</Button></div>
                </div></section>}
              </Fragment>
            }
            return <section key={item.id} className="chat-turn"><div className="surface chat-response">
              <p className="chat-label">TravelMind{outcomeOf(item) && ' · ' + labels[outcomeOf(item)!]} · <bdi><time dateTime={item.created_at}>{stamp(item.created_at)}</time></bdi></p>
              <div dir="auto"><Markdown text={item.content} lang={typeof item.metadata?.language === 'string' ? item.metadata.language : undefined} /></div>
              {outcomeOf(item) === 'preview' && !evidenceFor_.get(item.id) && <Notice kind="info">
                This proposal is not kept after the page is reloaded or the proposal expires, and nothing has been changed. To review or approve a change,
                ask the assistant to prepare it again.</Notice>}
              {(item.metadata?.knowledge_basis === 'general' || item.metadata?.knowledge_basis === 'mixed') &&
                <p className="chat-basis">Includes general background that was not independently verified.</p>}
              {(() => {
                // Live turn first; after a reload or recovery the server-verified stored sources are restored from the saved message.
                const knowledge = evidenceFor_.get(item.id)?.reply?.knowledge ?? verifiedKnowledge(item.metadata?.knowledge)
                return knowledge && <Sources knowledge={knowledge} lang={typeof item.metadata?.language === 'string' ? item.metadata.language : undefined} />
              })()}
              {evidenceFor_.get(item.id)?.reply?.evidence.map((value, index) => <Evidence key={index} value={value} trip={trip}
                allowActions={evidenceFor(value, trip.id) !== undefined} />)}
              {/* Saved read-only cards of a stored message (visitor information, weather, itinerary): never when the live reply is shown */}
              {!evidenceFor_.get(item.id) && item.role === 'assistant' && restoredCards(item.metadata?.evidence, trip.id).map((value, index) =>
                <Evidence key={'saved-' + index} value={value} trip={trip} allowActions={false}
                  snapshot={{ savedAt: item.created_at, lang: typeof item.metadata?.language === 'string' ? item.metadata.language : undefined }} />)}
            </div></section>
          })}
          {tail.map(turn => <section key={turn.id} className="chat-turn">
            <div className="chat-user"><p className="chat-label">You</p><p dir="auto">{turn.prompt}</p></div>
            {response(turn)}
          </section>)}
          <div ref={end} />
        </div>}
      </div>
    </div>
    <form className="surface feature-panel assistant-composer" onSubmit={event => { event.preventDefault(); void send(message.trim()) }}>
      <Field label="Message the assistant" id={input} hint={characters + ' / ' + maxMessage + ' characters'}>
        <textarea className="input" rows={3} dir="auto" id={input} value={message} disabled={!available}
          aria-describedby={input + '-description'} onChange={event => setMessage(event.target.value)} />
      </Field>
      <div className="feature-actions"><Button type="submit" disabled={!ready || work.chatPending || characters === 0 || characters > maxMessage}>
        <Send size={16} aria-hidden /> Send message
      </Button></div>
    </form>
  </div>
}
