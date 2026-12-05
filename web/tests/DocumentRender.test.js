// Issue #702: a document a worker wrote, rendered in the viewer. Markdown.vue's
// document shape with the real highlighter, under jsdom so DOMPurify runs. Every
// input here is hostile; nothing in the result may be live or fetch anything.
import { afterEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js/lib/core'
import Markdown from '../src/components/Markdown.vue'
import { highlight, languageFor } from '../src/documentHighlight.js'
import { mountPane, stretch } from './mount.js'

let wrapper

afterEach(() => {
  vi.restoreAllMocks()
  wrapper?.unmount()
  document.body.innerHTML = ''
})

// What the sanitiser let through: the copy buttons Markdown.vue mounts after
// rendering are the app's own components, so they are taken back out first.
function sanitised(element) {
  const root = (element.querySelector('.markdown') || element).cloneNode(true)
  root.querySelectorAll('.code-copy').forEach((host) => host.remove())
  root.querySelectorAll('.code-block').forEach((block) => block.replaceWith(...block.childNodes))
  return root
}

async function render(text, props = {}) {
  wrapper = mountPane(Markdown, { text, document: true, highlight, ...props })
  await flushPromises()
  return sanitised(wrapper.element)
}

const HOSTILE = [
  '<script>alert(1)</script>',
  '<img src=x onerror=alert(1)>',
  '<iframe src="https://elsewhere.invalid"></iframe>',
  '<svg onload=alert(1)><circle r=4 /></svg>',
  '<style>body{display:none}</style>',
  '<a href="javascript:alert(1)">raw link</a>',
  '[click](javascript:alert(1))',
  '[click](JaVaScRiPt:alert(1))',
  '[click](vbscript:alert(1))',
  '[click](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)',
  '<javascript:alert(1)>',
  '![beacon](https://elsewhere.invalid/pixel.png)',
  '<p onmouseover="alert(1)">hover</p>',
  '<form action="https://elsewhere.invalid"><input name=x></form>',
  '<object data="x.swf"></object><embed src="x.swf">',
  '```html\n<script>alert(1)</script>\n```',
  '```python" onmouseover="alert(1)\nprint(1)\n```',
  '<span class="v-overlay hljs-keyword">x</span>',
]

it('nothing a hostile document holds survives as live markup', async () => {
  const root = await render(HOSTILE.join('\n\n'))
  for (const tag of ['script', 'iframe', 'img', 'svg', 'style', 'form', 'input', 'object', 'embed']) {
    expect(root.querySelector(tag), tag).toBeNull()
  }
  for (const element of root.querySelectorAll('*')) {
    for (const attribute of element.attributes) {
      expect(attribute.name.startsWith('on'), `${element.tagName} ${attribute.name}`).toBe(false)
      expect(attribute.name).not.toBe('style')
      expect(attribute.name).not.toBe('src')
    }
  }
  for (const anchor of root.querySelectorAll('a[href]')) {
    expect(anchor.getAttribute('href')).toMatch(/^(https?|mailto):/i)
  }
  expect(root.textContent).toContain('<script>alert(1)</script>')
})

it('a class is kept only when it is a highlighter name on a span or code', async () => {
  const root = await render('```python\ndef f():\n    return "x"\n```\n\n<span class="v-overlay">x</span>')
  expect(root.querySelector('.hljs-keyword')).not.toBeNull()
  for (const element of root.querySelectorAll('[class]')) {
    if (element === root) continue
    expect(['SPAN', 'CODE'], element.tagName).toContain(element.tagName)
    for (const name of element.classList) {
      expect(name).toMatch(/^(hljs(-[a-z0-9_]+)*|language-[a-z0-9_+-]+|[a-z]+_{1,3})$/)
    }
  }
  expect(root.querySelector('.v-overlay')).toBeNull()
})

it('a remote image is not fetched: no img is ever built', async () => {
  const root = await render('![x](https://elsewhere.invalid/a.png) <img src="https://elsewhere.invalid/b.png">')
  expect(root.querySelector('img')).toBeNull()
})

it('code that tries to close its fence stays inside it, as text', async () => {
  const text = 'x = 1\n```\n</code></pre><script>alert(1)</script>\n'
  // What DocumentViewer builds: one fence longer than any backtick run inside.
  const longest = Math.max(...text.match(/`+/g).map((run) => run.length))
  const fence = '`'.repeat(Math.max(3, longest + 1))
  const root = await render(`${fence}python\n${text}${fence}`)
  expect(root.querySelectorAll('pre').length).toBe(1)
  expect(root.querySelector('script')).toBeNull()
  expect(root.querySelector('pre').textContent).toContain('</code></pre><script>alert(1)</script>')
})

it('links leave the page and cannot reach back into it', async () => {
  const root = await render('[the issue](https://forge.test/issues/702)')
  const anchor = root.querySelector('a')
  expect(anchor.getAttribute('target')).toBe('_blank')
  expect(anchor.getAttribute('rel')).toBe('noopener noreferrer')
})

it('the chat shape still admits no class at all', async () => {
  wrapper = mountPane(Markdown, { text: '```python\ndef f(): pass\n```\n\n<span class="hljs-keyword">x</span>' })
  await flushPromises()
  const root = sanitised(wrapper.element)
  expect(root.querySelector('pre [class]')).toBeNull()
  expect(root.querySelector('span.hljs-keyword')).toBeNull()
})

it('a document uses CommonMark line breaks, unlike a chat turn', async () => {
  const root = await render('one\ntwo')
  expect(root.querySelector('br')).toBeNull()
})

it('the highlighter declines what it does not know and very large input', () => {
  expect(highlight('x', 'brainfuck')).toBe('')
  expect(highlight('x = 1\n'.repeat(100000), 'python')).toBe('')
  expect(highlight('x = 1', 'py')).toContain('hljs-')
  expect(languageFor('spec.md')).toBe('markdown')
  expect(languageFor('Dockerfile')).toBe('dockerfile')
  expect(languageFor('tool.py')).toBe('python')
  expect(languageFor('notes.txt')).toBeNull()
})

it('an inherited property name is no language and does not blank the document', async () => {
  for (const name of ['constructor', '__proto__', 'toString', 'hasOwnProperty']) {
    expect(highlight('x', name)).toBe('')
    expect(languageFor(`notes.${name}`)).toBeNull()
  }
  const root = await render('# Kept\n\n```constructor\nx = 1\n```\n')
  expect(root.querySelector('h1').textContent).toBe('Kept')
  expect(root.querySelector('pre').textContent).toContain('x = 1')
})

it('a highlighter that throws leaves the fence plain', async () => {
  vi.spyOn(hljs, 'highlight').mockImplementation(() => { throw new Error('grammar failed') })
  expect(highlight('x = 1', 'py')).toBe('')
  const root = await render('# Kept\n\n```python\nx = 1\n```\n')
  expect(root.querySelector('h1').textContent).toBe('Kept')
  expect(root.querySelector('pre').textContent).toContain('x = 1')
})

it('the highlighter is reached only through the document shape', async () => {
  const spy = vi.fn(() => '')
  wrapper = mountPane(Markdown, { text: '```python\nx\n```', highlight: spy })
  await flushPromises()
  expect(spy).not.toHaveBeenCalled()
})

it('the sanitiser holds even when the highlighter returns hostile markup', async () => {
  const hostile = () => '<span class="v-overlay hljs-keyword" onclick="alert(1)">x</span>'
    + '<img src="https://elsewhere.invalid/a.png"><script>alert(1)</script><a href="javascript:alert(1)">y</a>'
    + '<div class="hljs-string">z</div>'
  const root = await render('```python\nx\n```', { highlight: hostile })
  expect(root.querySelector('script, img')).toBeNull()
  expect(root.querySelector('[onclick]')).toBeNull()
  expect(root.querySelector('.v-overlay')).toBeNull()
  expect(root.querySelector('span.hljs-keyword')).not.toBeNull()
  expect(root.querySelector('div.hljs-string')).toBeNull()
  for (const anchor of root.querySelectorAll('a[href]')) {
    expect(anchor.getAttribute('href')).not.toMatch(/^javascript:/i)
  }
})

// Issue 724: the class hook is this renderer's own. On the shared DOMPurify
// instance it also stripped the classes from the SVG mermaid sanitises with that
// instance, which drew every chart in the document viewer unstyled.
it('the renderer\'s class rule does not reach anyone else who sanitises', async () => {
  const rendered = await render('```python\nprint(1)\n```\n\n<b class="evil">x</b>')
  expect(rendered.querySelector('[class="evil"]')).toBeNull()
  const svg = DOMPurify.sanitize('<svg><g class="node"><rect class="label-box"></rect></g></svg>',
    { USE_PROFILES: { svg: true } })
  expect(svg).toContain('class="node"')
  expect(svg).toContain('class="label-box"')
})

// Issue 724 item 7: a document's HTML comments are not shown in the rendered
// view. Code keeps them, raw HTML stays off, and the chat parser is untouched.
it('drops HTML comments from a rendered document, wherever they are outside code', async () => {
  const text = [
    '<!-- spec-for-approval spec=abc goals=def -->',
    '# The spec',
    '',
    'Before <!-- an inline note --> after.',
    '',
    '<!--',
    'a comment',
    'over lines',
    '-->',
    'The paragraph under it.',
    '',
    '```html',
    '<!-- kept in a fence -->',
    '```',
    '',
    'A span: `<!-- kept in code -->`.',
    '',
    '    <!-- kept in indented code -->',
    '',
    'An unclosed <!-- stays as text',
  ].join('\n')
  const rendered = await render(text)
  const words = rendered.textContent
  expect(rendered.firstElementChild.tagName).toBe('H1')
  for (const gone of ['spec-for-approval', 'an inline note', 'a comment', 'over lines']) {
    expect(words).not.toContain(gone)
  }
  expect(rendered.querySelector('p').textContent).toBe('Before  after.')
  expect(words).toContain('The paragraph under it.')
  expect(rendered.querySelector('pre code.language-html').textContent).toContain('<!-- kept in a fence -->')
  expect([...rendered.querySelectorAll('p code')].map((code) => code.textContent)).toContain('<!-- kept in code -->')
  expect(words).toContain('<!-- kept in indented code -->')
  expect(words).toContain('An unclosed <!-- stays as text')
})

it('a comment hides nothing it could turn into markup, and chat still shows comments as text', async () => {
  const rendered = await render('<!-- <script>alert(1)</script> -->\n\nBefore <!-- <img src=x onerror=alert(1)> --> <b>bold</b>')
  expect(rendered.querySelector('script, img, b')).toBeNull()
  expect(rendered.textContent).toContain('<b>bold</b>')
  wrapper.unmount()
  wrapper = mountPane(Markdown, { text: 'Chat <!-- stays --> text' })
  await flushPromises()
  expect(wrapper.element.textContent).toContain('<!-- stays -->')
})

it('a comment ends at its first -->, as in HTML: a commented-out fence is hidden, <!--> is empty', async () => {
  const rendered = await render(['<!--', '```text', 'private note', '```', '-->', '# Visible', '', 'A <!--> b'].join('\n'))
  expect(rendered.textContent).not.toContain('private note')
  expect(rendered.querySelector('pre')).toBeNull()
  expect(rendered.querySelector('h1')?.textContent).toBe('Visible')
  expect(rendered.querySelector('p').textContent).toBe('A  b')
})

// Review of !513: each `<!--` searched the rest of the source, so 80 KB of
// unclosed openers took about nine seconds. One remembered search makes it linear.
it('a document full of unclosed comment openers renders in linear time', async () => {
  const started = performance.now()
  const rendered = await render('<!--\n'.repeat(40000) + 'tail line')
  const took = performance.now() - started
  expect(rendered.textContent).toContain('tail line')
  expect(took).toBeLessThan(stretch(3000))
})

// Review of !513, round 2: many openers sharing one `-->` whose line is padded
// before more text; each opener re-checked the same padded tail (7.9 s at 391 KB).
it('openers sharing one padded closing line render in linear time too', async () => {
  const n = 16000
  const started = performance.now()
  const rendered = await render('<!--\n'.repeat(n) + '--> ' + ' '.repeat(20 * n) + 'tail')
  const took = performance.now() - started
  expect(rendered.textContent).toContain('tail')
  expect(took).toBeLessThan(stretch(3000))
})

// Issue 770: each block says which source lines it came from, so a comment on
// rendered text can name them. 1-based and inclusive.
const LINED = [
  '# Title', '', 'First paragraph', 'still first.', '', '- one', '- two', '',
  '> quoted', '', '```python', 'print(1)', 'print(2)', '```', '', '| a | b |', '|---|---|', '| 1 | 2 |', '', '---',
].join('\n')

it('a document\'s blocks carry the source lines they came from', async () => {
  const root = await render(LINED)
  const lines = (selector) => [...root.querySelectorAll(selector)].map((element) => element.getAttribute('data-source-lines'))
  expect(lines('h1')).toEqual(['1-1'])
  expect(lines('p')).toEqual(['3-4', '9-9'])
  expect(lines('li')).toEqual(['6-6', '7-7'])
  expect(lines('blockquote')).toEqual(['9-9'])
  expect(lines('pre code')).toEqual(['11-14'])
  expect(lines('tr')).toEqual(['16-16', '18-18'])
  expect(lines('hr')).toEqual(['20-20'])
})

it('the chat shape carries no source lines', async () => {
  wrapper = mountPane(Markdown, { text: LINED })
  await flushPromises()
  expect(wrapper.element.querySelector('[data-source-lines]')).toBeNull()
})

it('raw markup naming source lines stays text, and the sanitiser keeps only a line range', async () => {
  const escaped = await render('<p data-source-lines="javascript:1">raw</p>')
  expect(escaped.textContent).toContain('data-source-lines="javascript:1"')
  expect(escaped.querySelector('p').getAttribute('data-source-lines')).toBe('1-1')
  wrapper.unmount()
  const hostile = () => '<span data-source-lines="javascript:alert(1)">a</span><span data-source-lines="2-3">b</span>'
  const root = await render('```python\nx\n```', { highlight: hostile })
  const values = [...root.querySelectorAll('[data-source-lines]')].map((element) => element.getAttribute('data-source-lines'))
  expect(values).toEqual(['1-3', '2-3'])
})
