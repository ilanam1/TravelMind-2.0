import type { ReactNode } from 'react'

// A deliberately small, safe renderer for assistant text: paragraphs, bullet/numbered lists, **bold** and `code`.
// It never injects HTML and never turns text into links.
function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).filter(Boolean).map((part, index) => {
    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) return <strong key={index}>{part.slice(2, -2)}</strong>
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) return <code key={index}>{part.slice(1, -1)}</code>
    return part
  })
}

export function Markdown({ text, lang }: { text: string; lang?: string }) {
  const blocks: ReactNode[] = []
  let list: { ordered: boolean; items: string[] } | undefined
  let paragraph: string[] = []
  const flush = () => {
    if (paragraph.length) blocks.push(<p key={blocks.length} dir="auto">{inline(paragraph.join(' '))}</p>)
    paragraph = []
    if (list) {
      const items = list.items.map((item, index) => <li key={index} dir="auto">{inline(item)}</li>)
      blocks.push(list.ordered ? <ol key={blocks.length}>{items}</ol> : <ul key={blocks.length}>{items}</ul>)
      list = undefined
    }
  }
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim()
    const bullet = /^[-*•]\s+(.*)$/.exec(line)
    const numbered = /^\d+[.)]\s+(.*)$/.exec(line)
    const heading = /^#{1,4}\s+(.*)$/.exec(line)
    if (!line) flush()
    else if (bullet || numbered) {
      if (paragraph.length || (list && list.ordered !== !!numbered)) flush()
      list ??= { ordered: !!numbered, items: [] }
      list.items.push((bullet ?? numbered)![1]!)
    } else if (heading) { flush(); blocks.push(<p key={blocks.length} dir="auto"><strong>{inline(heading[1]!)}</strong></p>) }
    else { if (list) flush(); paragraph.push(line) }
  }
  flush()
  return <div className="chat-markdown" lang={lang}>{blocks}</div>
}
