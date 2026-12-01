import React from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'

type SourceSegment = { code: boolean; text: string }

function splitCodeSegments(source: string): SourceSegment[] {
  const segments: SourceSegment[] = []
  let index = 0
  let proseStart = 0

  const pushProse = (end: number) => {
    if (end > proseStart) segments.push({ code: false, text: source.slice(proseStart, end) })
  }

  while (index < source.length) {
    if (index === 0 || source[index - 1] === '\n') {
      const lineEnd = source.indexOf('\n', index)
      if (lineEnd >= 0) {
        const openingLine = source.slice(index, lineEnd + 1)
        const openingFence = /^[ \t]{0,3}(`{3,}|~{3,})/.exec(openingLine)
        if (openingFence) {
          pushProse(index)
          const marker = openingFence[1]
          let closingStart = lineEnd + 1
          let codeEnd = source.length
          while (closingStart < source.length) {
            const closingLineEnd = source.indexOf('\n', closingStart)
            const end = closingLineEnd < 0 ? source.length : closingLineEnd
            const closingLine = source.slice(closingStart, end).replace(/\r$/, '')
            const closingFence = /^[ \t]{0,3}(`+|~+)[ \t]*$/.exec(closingLine)
            if (closingFence && closingFence[1][0] === marker[0] && closingFence[1].length >= marker.length) {
              codeEnd = closingLineEnd < 0 ? source.length : closingLineEnd + 1
              break
            }
            if (closingLineEnd < 0) break
            closingStart = closingLineEnd + 1
          }
          segments.push({ code: true, text: source.slice(index, codeEnd) })
          index = codeEnd
          proseStart = index
          continue
        }
      }

      const codeLineEnd = lineEnd < 0 ? source.length : lineEnd
      const codeLine = source.slice(index, codeLineEnd).replace(/\r$/, '')
      if (/^(?: {4}|\t)/.test(codeLine)) {
        pushProse(index)
        let codeEnd = lineEnd < 0 ? source.length : lineEnd + 1
        let nextLineStart = codeEnd
        while (nextLineStart < source.length) {
          const nextLineEnd = source.indexOf('\n', nextLineStart)
          const end = nextLineEnd < 0 ? source.length : nextLineEnd
          const nextLine = source.slice(nextLineStart, end).replace(/\r$/, '')
          if (nextLine.trim() && !/^(?: {4}|\t)/.test(nextLine)) break
          codeEnd = nextLineEnd < 0 ? source.length : nextLineEnd + 1
          nextLineStart = codeEnd
        }
        segments.push({ code: true, text: source.slice(index, codeEnd) })
        index = codeEnd
        proseStart = index
        continue
      }
    }

    if (source[index] === '`') {
      let runEnd = index + 1
      while (source[runEnd] === '`') runEnd += 1
      const delimiter = source.slice(index, runEnd)
      let closingStart = source.indexOf(delimiter, runEnd)
      while (
        closingStart >= 0
        && (source[closingStart - 1] === '`' || source[closingStart + delimiter.length] === '`')
      ) {
        closingStart = source.indexOf(delimiter, closingStart + delimiter.length)
      }
      if (closingStart >= 0) {
        pushProse(index)
        const codeEnd = closingStart + delimiter.length
        segments.push({ code: true, text: source.slice(index, codeEnd) })
        index = codeEnd
        proseStart = index
        continue
      }
      index = runEnd
      continue
    }

    index += 1
  }

  pushProse(source.length)
  return segments
}

function normalizeMarkdownProse(source: string): string {
  return source
    .replace(/\\r\\n|\\n/g, '\n')
    .replace(/(^[ \t]{0,3}\d+)\\\.(?=[ \t])/gm, '$1.')
    .replace(/(^[ \t]{0,3})\\([-+*])(?=[ \t])/gm, '$1$2')
    .replace(/\\\*\\\*([^*\r\n]+?)\\\*\\\*/g, '**$1**')
    .replace(/\\\*([^*\r\n]+?)\\\*/g, '*$1*')
    .replace(/\\{2,}(?=\r?\n)/g, '\\')
}

function normalizeMarkdownSource(source: string): string {
  return splitCodeSegments(source)
    .map(segment => segment.code ? segment.text : normalizeMarkdownProse(segment.text))
    .join('')
}

function MarkdownPre({ children }: React.ComponentProps<'pre'>) {
  const child = React.Children.toArray(children)[0]
  const className = React.isValidElement<{ className?: string }>(child) ? child.props.className : undefined
  const language = className?.match(/^language-([\w-]+)/)?.[1]

  return (
    <div className="md-code-block">
      {language && <div className="md-code-lang">{language}</div>}
      <pre>{children}</pre>
    </div>
  )
}

const components: Components = {
  a({ href, children }) {
    return href
      ? <a className="md-link" href={href} target="_blank" rel="noopener noreferrer">{children}</a>
      : <>{children}</>
  },
  code({ className, children, node: _node, ...props }) {
    void _node
    return <code className={className || 'md-inline-code'} {...props}>{children}</code>
  },
  pre: MarkdownPre,
}

export default function MarkdownMessage({ text }: { text: string }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
      {normalizeMarkdownSource(text)}
    </ReactMarkdown>
  )
}
