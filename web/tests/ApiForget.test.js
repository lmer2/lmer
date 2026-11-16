import { expect, it, vi } from 'vitest'
import { forgetRun } from '../src/api.js'

// Issue 631: a row with no run identity (the daemon's dash in host and project)
// is a session no run key reaches, so forgetting it must go by session id.
// Called against a stubbed fetch, so the route and body on the wire are what is
// asserted, not a mock of api.js.
async function sent(run) {
  const request = vi.fn().mockResolvedValue({
    ok: true, json: async () => ({ forgotten: false, dismissed: 1 }),
  })
  vi.stubGlobal('fetch', request)
  try {
    await forgetRun(run)
    const [url, init] = request.mock.calls[0]
    return { url: String(url), body: JSON.parse(init.body) }
  } finally {
    vi.unstubAllGlobals()
  }
}

it('forgets a dash row by its session', async () => {
  const { url, body } = await sent({
    host: '—', project: '—', slug: 'chat-orphan',
    session: { id: 's-20261007T170635-61d4' }, workspace_id: 'general',
  })
  expect(url).toContain('api/sessions/s-20261007T170635-61d4/forget')
  expect(body).toEqual({ workspace_id: 'general' })
})

it('forgets a named row by its run key, tracked or not', async () => {
  const { url, body } = await sent({
    host: 'gitlab.example.com', project: 'group/project', slug: 'develop-2',
    session: { id: 's-dead' }, workspace_id: 'general',
  })
  expect(url).toContain('api/runs/forget')
  expect(body).toMatchObject({
    host: 'gitlab.example.com', project: 'group/project', slug: 'develop-2',
  })
})

it('a dash row with no session still goes by its run fields', async () => {
  const { url } = await sent({ host: '—', project: '—', slug: 'x' })
  expect(url).toContain('api/runs/forget')
})
