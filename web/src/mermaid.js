// Mermaid charts in an offered document (issue 724; docs/RUN-DOCUMENTS.md).
// The rendered view of the document viewer only: the source view and chat turns
// keep the text. The package is a few hundred KiB, so it is imported the first
// time a document actually holds a ```mermaid block, never with the app.
//
// Each chart is drawn as an <img> of its SVG rather than inserted as markup. A
// browser runs no script and fetches nothing inside an SVG image, and the
// stylesheet mermaid writes into the SVG stays inside it: inline, that stylesheet
// applies to the whole page, and a document can steer it (`themeCSS`).
// While drawing, though, mermaid loads an image a node names (`a@{ img: … }`) from
// this page. index.html's image policy refuses every other origin for that; a
// same-origin GET is still possible.

let loading = null
let counter = 0

function load() {
  loading ||= import('mermaid').then((module) => module.default)
  return loading
}

// Labels as SVG text rather than HTML in a foreignObject, whose markup mermaid
// does not always serialise as well-formed XML, which an SVG image needs. The
// keys a document's own `%%{init}%%` directive could otherwise change are locked.
function settings(dark) {
  return {
    startOnLoad: false,
    securityLevel: 'strict',
    theme: dark ? 'dark' : 'default',
    htmlLabels: false,
    flowchart: { htmlLabels: false },
    secure: [
      'secure', 'securityLevel', 'startOnLoad', 'maxTextSize', 'suppressErrorRendering', 'maxEdges',
      'theme', 'themeCSS', 'themeVariables', 'darkMode', 'fontFamily', 'altFontFamily', 'htmlLabels', 'flowchart',
    ],
  }
}

// The width mermaid drew at, so a small chart is not stretched to the pane and a
// wide one scrolls in its box instead of shrinking past reading.
function drawnWidth(svg) {
  const box = /viewBox="[\d.-]+ [\d.-]+ ([\d.]+) [\d.]+"/.exec(svg)
  return box ? Math.ceil(Number(box[1])) : null
}

// Each `<pre><code class="language-mermaid">` under `root` becomes a chart. A
// block that does not parse keeps its source and gains a one-line note; the rest
// of the document is untouched either way.
export async function drawCharts(root, { dark = false } = {}) {
  const blocks = [...root.querySelectorAll('pre > code.language-mermaid')]
  if (!blocks.length) return 0
  const mermaid = await load()
  mermaid.initialize(settings(dark))
  let drawn = 0
  for (const code of blocks) {
    const pre = code.parentElement
    if (!pre?.isConnected) continue
    counter += 1
    const id = `lmer-mermaid-${counter}`
    try {
      const { svg } = await mermaid.render(id, code.textContent)
      if (!pre.isConnected) continue
      const chart = document.createElement('div')
      chart.className = 'mermaid-chart'
      const image = document.createElement('img')
      image.alt = 'chart: the source is in the source view'
      image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
      const width = drawnWidth(svg)
      if (width) image.width = width
      chart.append(image)
      pre.replaceWith(chart)
      drawn += 1
    } catch (exc) {
      if (!pre.isConnected || pre.nextElementSibling?.classList.contains('mermaid-note')) continue
      const note = document.createElement('p')
      note.className = 'mermaid-note'
      const reason = String(exc?.message || exc || 'unknown error').split('\n', 1)[0].slice(0, 160)
      note.textContent = `This chart could not be drawn, so its source is shown: ${reason}`
      pre.after(note)
    } finally {
      // Where mermaid measures a chart; it can outlive a failed render.
      document.getElementById(`d${id}`)?.remove()
    }
  }
  return drawn
}
