import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import MarkdownMessage from './MarkdownMessage'

describe('MarkdownMessage', () => {
  it('renders paragraphs, escaped lists, emphasis, entities, and code', () => {
    const text = [
      String.raw`First paragraph.\n\nSecond paragraph.`,
      '',
      String.raw`1\. First item`,
      String.raw`2\. Second item`,
      '',
      String.raw`\- Bullet item`,
      '',
      String.raw`\*\*bold\*\* and \*italic\*.`,
      '',
      'Inline `x = 1`.',
      '',
      '```js',
      String.raw`const value = "\\n\\*\\*";`,
      '```',
      '',
      String.raw`    const indented = "\\n";`,
      '',
      'Entity: &#x20;',
    ].join('\n')
    const html = renderToStaticMarkup(<MarkdownMessage text={text} />)

    expect(html).toContain('<p>First paragraph.</p>')
    expect(html).toContain('<p>Second paragraph.</p>')
    expect(html).toMatch(/<ol>\s*<li>First item<\/li>\s*<li>Second item<\/li>\s*<\/ol>/)
    expect(html).toMatch(/<ul>\s*<li>Bullet item<\/li>\s*<\/ul>/)
    expect(html).toContain('<strong>bold</strong> and <em>italic</em>')
    expect(html).toContain('<code class="md-inline-code">x = 1</code>')
    expect(html).toContain('<div class="md-code-lang">js</div>')
    expect(html).toContain(String.raw`const value = &quot;\\n\\*\\*&quot;;`)
    expect(html).toContain(String.raw`const indented = &quot;\\n&quot;;`)
    expect(html).not.toContain('&#x20;')
  })

  it('keeps escaped syntax inside inline and fenced code unchanged', () => {
    const text = [
      'Inline `\\*\\*literal\\*\\*`.',
      '```text',
      String.raw`\\n\\*\\*`,
      '```',
    ].join('\n')
    const html = renderToStaticMarkup(<MarkdownMessage text={text} />)

    expect(html).toContain(String.raw`<code class="md-inline-code">\*\*literal\*\*</code>`)
    expect(html).toContain(String.raw`<code class="language-text">\\n\\*\\*`)
  })

  it('renders raw HTML as text rather than injecting markup', () => {
    const html = renderToStaticMarkup(<MarkdownMessage text={'<script>alert("x")</script>'} />)

    expect(html).not.toContain('<script>')
    expect(html).toContain('&lt;script&gt;')
  })
})
