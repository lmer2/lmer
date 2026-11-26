// The operator task list: the strip at the top of Ratchet's chat, and the bar chip.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import App from '../src/App.vue'
import AssistantChat from '../src/components/AssistantChat.vue'
import OperatorTasks from '../src/components/OperatorTasks.vue'
import * as api from '../src/api.js'
import { chooseProject, mountPane } from './mount.js'

vi.mock('../src/api.js', async importOriginal => ({
  ...await importOriginal(), fetchState: vi.fn(), fetchProjects: vi.fn(), fetchAssistant: vi.fn(),
  fetchOperatorTasks: vi.fn(), clearOperatorTask: vi.fn(), noteOperatorTask: vi.fn(),
}))

const task = (id, title, extra = {}) => ({
  id, title, kind: 'other', state: null, description: null, created_at: '2026-11-13T10:00:00Z', ...extra,
})
const TASKS = [
  task('t-1', 'Merge !12 — bound slot probes', { kind: 'merge', state: 'reviewed · green', description: 'Closes **#34**.' }),
  task('t-2', 'Re-test scenarios 6 and 16–19', { kind: 'retest' }),
  task('t-3', 'Add a deploy token'),
  task('t-4', 'Flip the CI baseline switch'),
]
let wrapper

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  window.history.replaceState({}, '', '/')
  api.fetchOperatorTasks.mockResolvedValue({ tasks: TASKS.slice(0, 2) })
  api.clearOperatorTask.mockResolvedValue({})
  api.noteOperatorTask.mockResolvedValue({})
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  document.body.innerHTML = ''
  vi.useRealTimers()
})

const strip = (props = {}) => {
  wrapper = mountPane(OperatorTasks, { workspaceId: 'alpha', count: 2, sitrep: '2 live · 1 need you · 3 idle', ...props })
  return wrapper
}
const button = (label) => wrapper.findAll('button').find(node => (node.attributes('aria-label') || node.text()) === label)

it('takes no space and asks for nothing when there are no tasks', async () => {
  strip({ count: 0 })
  await flushPromises()
  expect(api.fetchOperatorTasks).not.toHaveBeenCalled()
  expect(wrapper.find('.operator-tasks').exists()).toBe(false)
})

it('reads as the sitrep in its one header line, and lists the rows under it', async () => {
  strip()
  await flushPromises()
  expect(api.fetchOperatorTasks).toHaveBeenCalledWith('alpha')
  expect(wrapper.get('.tasks-head').text()).toContain('2 for you')
  expect(wrapper.get('.tasks-head').text()).toContain('2 live · 1 need you · 3 idle')
  expect(wrapper.findAll('.task-title').map(node => node.text())).toEqual([TASKS[0].title, TASKS[1].title])
})

it('remembers collapsed per project across a remount, and the chip\'s expand opens it again', async () => {
  strip()
  await flushPromises()
  await wrapper.get('.tasks-head').trigger('click')
  expect(wrapper.find('.tasks-rows').exists()).toBe(false)
  expect(wrapper.get('.tasks-head').attributes('aria-expanded')).toBe('false')
  wrapper.unmount()
  strip()
  await flushPromises()
  expect(wrapper.find('.tasks-rows').exists()).toBe(false)
  wrapper.unmount()
  strip({ workspaceId: 'beta' })
  await flushPromises()
  expect(wrapper.find('.tasks-rows').exists()).toBe(true)
  wrapper.unmount()
  strip()
  await flushPromises()
  await wrapper.setProps({ expand: 1 })
  expect(wrapper.find('.tasks-rows').exists()).toBe(true)
  wrapper.unmount()
  strip()
  await flushPromises()
  expect(wrapper.find('.tasks-rows').exists()).toBe(true)
})

it('expands a remembered collapse when the chip\'s click is what mounts it, and only for that click', async () => {
  window.localStorage.setItem('lmer.tasks.collapsed', JSON.stringify(['alpha']))
  strip({ expand: 101 })
  await flushPromises()
  expect(wrapper.find('.tasks-rows').exists()).toBe(true)
  await wrapper.get('.tasks-head').trigger('click')
  wrapper.unmount()
  strip({ expand: 101 })
  await flushPromises()
  expect(wrapper.find('.tasks-rows').exists()).toBe(false)
})

it('shows three rows and folds the rest into a "more" line', async () => {
  api.fetchOperatorTasks.mockResolvedValue({ tasks: TASKS })
  strip({ count: 4 })
  await flushPromises()
  expect(wrapper.findAll('.task')).toHaveLength(3)
  await wrapper.get('.tasks-more').trigger('click')
  expect(wrapper.findAll('.task')).toHaveLength(4)
})

it('expands a row to its description and sends a note without clearing it', async () => {
  strip()
  await flushPromises()
  await button(`show details of ${TASKS[0].title}`).trigger('click')
  await vi.dynamicImportSettled()
  await flushPromises()
  expect(wrapper.get('.task-body').text()).toContain('Closes #34.')
  await wrapper.get('.task-body input').setValue('merging after lunch')
  await button('send').trigger('click')
  await flushPromises()
  expect(api.noteOperatorTask).toHaveBeenCalledWith('t-1', 'merging after lunch', 'alpha')
  expect(api.clearOperatorTask).not.toHaveBeenCalled()
  expect(wrapper.findAll('.task')).toHaveLength(2)
  expect(wrapper.get('.task-body input').element.value).toBe('')
})

it('clears only after the undo window, with the typed note riding along', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  strip()
  await flushPromises()
  await button(`show details of ${TASKS[0].title}`).trigger('click')
  await wrapper.get('.task-body input').setValue('merged, rebase the follow-up')
  await button(`done: ${TASKS[0].title}`).trigger('click')
  expect(wrapper.get('.task-cleared').text()).toContain(`Cleared “${TASKS[0].title}”`)
  expect(wrapper.get('.tasks-head').text()).toContain('1 for you')
  vi.advanceTimersByTime(7900)
  expect(api.clearOperatorTask).not.toHaveBeenCalled()
  vi.advanceTimersByTime(200)
  await flushPromises()
  expect(api.clearOperatorTask).toHaveBeenCalledWith('t-1', 'merged, rebase the follow-up', 'alpha')
  expect(wrapper.find('.task-cleared').exists()).toBe(false)
  expect(wrapper.findAll('.task-title').map(node => node.text())).toEqual([TASKS[1].title])
})

it('sends nothing when undone, or when the pane goes away inside the window', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  strip()
  await flushPromises()
  await button(`done: ${TASKS[0].title}`).trigger('click')
  await button('undo').trigger('click')
  vi.advanceTimersByTime(10000)
  await flushPromises()
  expect(wrapper.findAll('.task')).toHaveLength(2)
  await button(`done: ${TASKS[1].title}`).trigger('click')
  wrapper.unmount()
  wrapper = null
  vi.advanceTimersByTime(10000)
  await flushPromises()
  expect(api.clearOperatorTask).not.toHaveBeenCalled()
})

it('takes undo away once the clear is on its way, so it cannot claim to stop it', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  let answer
  api.clearOperatorTask.mockImplementation(() => new Promise((resolve) => { answer = resolve }))
  strip()
  await flushPromises()
  await button(`done: ${TASKS[0].title}`).trigger('click')
  await flushPromises()
  vi.advanceTimersByTime(8000)
  await flushPromises()
  expect(api.clearOperatorTask).toHaveBeenCalledTimes(1)
  expect(button('undo')).toBeUndefined()
  expect(wrapper.get('.task-cleared').text()).toContain('telling Ratchet')
  expect(document.activeElement?.classList.contains('tasks-head')).toBe(true)
  answer({})
  await flushPromises()
  expect(wrapper.findAll('.task-title').map(node => node.text())).toEqual([TASKS[1].title])
})

it('says the list could not be loaded rather than showing nothing', async () => {
  api.fetchOperatorTasks.mockRejectedValue(Object.assign(new Error('The task list is unavailable: bad json'), { status: 503 }))
  strip({ count: 0, unreadable: true })
  await flushPromises()
  expect(api.fetchOperatorTasks).toHaveBeenCalledWith('alpha')
  expect(wrapper.get('.tasks-head').text()).toContain('tasks for you could not be loaded')
  expect(wrapper.get('[role="alert"]').text()).toContain('The task list is unavailable')
})

it('keeps the row and says so when the clear is refused', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  api.clearOperatorTask.mockRejectedValue(new Error('HTTP 404'))
  strip()
  await flushPromises()
  await button(`done: ${TASKS[0].title}`).trigger('click')
  vi.advanceTimersByTime(8000)
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('HTTP 404')
  expect(wrapper.findAll('.task')).toHaveLength(2)
})

it('does not bring a cleared task back from a poll that read before the clear', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  strip()
  await flushPromises()
  let answer
  api.fetchOperatorTasks.mockImplementation(() => new Promise((resolve) => { answer = resolve }))
  await wrapper.setProps({ tick: 1 })
  await button(`done: ${TASKS[0].title}`).trigger('click')
  vi.advanceTimersByTime(8000)
  await flushPromises()
  expect(api.clearOperatorTask).toHaveBeenCalledWith('t-1', '', 'alpha')
  answer({ tasks: TASKS.slice(0, 2) })
  await flushPromises()
  expect(wrapper.findAll('.task-title').map(node => node.text())).toEqual([TASKS[1].title])
})

it('treats a task Ratchet withdrew during the undo window as gone, without an error', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  api.clearOperatorTask.mockRejectedValue(Object.assign(new Error('no open task t-1'), { status: 404 }))
  strip()
  await flushPromises()
  await button(`done: ${TASKS[0].title}`).trigger('click')
  vi.advanceTimersByTime(8000)
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  expect(wrapper.findAll('.task-title').map(node => node.text())).toEqual([TASKS[1].title])
})

it('moves keyboard focus to undo when done removes the focused button', async () => {
  strip()
  await flushPromises()
  await button(`done: ${TASKS[0].title}`).trigger('click')
  await flushPromises()
  expect(document.activeElement?.textContent.trim()).toBe('undo')
})

const projects = [
  { id: 'alpha', name: 'Alpha', color: 'Blue', assistant: { lifecycle: 'running', operator_tasks: 2 } },
  { id: 'beta', name: 'Beta', color: 'Teal', assistant: { lifecycle: 'running', operator_tasks: 1 } },
  { id: 'gamma', name: 'Gamma', color: 'Teal', assistant: { lifecycle: 'running', operator_tasks: 0 } },
]
const row = (workspace, slug, extra) => ({ host: 'forge.test', project: 'same/repository', slug, label: slug,
  workspace_id: workspace, state: 'running', live: true, attention: null, ...extra })

function mountApp(list = projects) {
  const runs = [row('beta', 'one'), row('beta', 'two', { live: false, state: 'waiting_on_you', attention: { reason: 'question' } }),
    row('beta', 'three', { live: false, state: 'complete' }), row('beta', 'ratchet', { orchestrator: true })]
  api.fetchState.mockResolvedValue({ runs, attention: runs.filter(run => run.attention), totals: {}, relations: [] })
  api.fetchProjects.mockResolvedValue({ projects: list })
  api.fetchAssistant.mockResolvedValue({ running: false, lifecycle: 'stopped' })
  wrapper = mountPane(App, {}, { global: { stubs: { AssistantChat: true } } })
}

it('puts a count chip by Ratchet\'s badge that opens the chat with the strip expanded', async () => {
  mountApp()
  await flushPromises()
  const chip = wrapper.get('.task-chip')
  expect(chip.text()).toBe('3')
  expect(chip.attributes('aria-label')).toBe('3 tasks for you from Ratchet')
  await chip.trigger('click')
  await flushPromises()
  const chat = wrapper.getComponent(AssistantChat)
  expect(chat.props('workspace').id).toBe('alpha')
  expect(chat.props('tasksExpand')).toBeGreaterThan(0)
  await chooseProject(wrapper, 'Beta')
  await flushPromises()
  expect(wrapper.get('.task-chip').text()).toBe('1')
  await wrapper.get('.task-chip').trigger('click')
  await flushPromises()
  const beta = wrapper.findAllComponents(AssistantChat).find(pane => pane.props('workspace').id === 'beta')
  expect(beta.props('tasksExpand')).toBeGreaterThan(0)
  // A complete run is not idle: finished runs would otherwise grow the count without bound.
  expect(beta.props('sitrep')).toBe('1 live · 1 need you · 0 idle')
})

it('marks the chip when a project\'s list could not be read, instead of hiding it', async () => {
  mountApp(projects.map(project => ({ ...project, assistant: { lifecycle: 'running', operator_tasks: project.id === 'gamma' ? null : 0 } })))
  await flushPromises()
  const chip = wrapper.get('.task-chip')
  expect(chip.text()).toBe('!')
  expect(chip.attributes('aria-label')).toBe('a task list from Ratchet could not be read')
  await chip.trigger('click')
  await flushPromises()
  expect(wrapper.getComponent(AssistantChat).props('workspace').id).toBe('gamma')
})

it('shows no chip when nothing is waiting', async () => {
  mountApp(projects.map(project => ({ ...project, assistant: { lifecycle: 'running', operator_tasks: 0 } })))
  await flushPromises()
  expect(wrapper.find('.task-chip').exists()).toBe(false)
})

// #724: the title identifies a task, so the state follows it in the row at every
// width (a phone used to drop the state from the row) and is never repeated in
// the expanded body. Which line it lands on is layout, measured by the browser
// probe web/tests/browser/small_followups.py rather than here.
it('keeps the state in the row after the title, on a phone too, and not again in the body', async () => {
  const width = window.innerWidth
  window.innerWidth = 390
  window.dispatchEvent(new Event('resize'))
  try {
    strip()
    await flushPromises()
    const text = wrapper.findAll('.task-text')[0]
    expect(text.findAll(':scope > span').map(node => node.classes()[0])).toEqual(['task-title', 'task-meta'])
    expect(text.get('.task-meta').text()).toContain('reviewed · green')
    await button(`show details of ${TASKS[0].title}`).trigger('click')
    expect(wrapper.get('.task-body').find('.task-meta').exists()).toBe(false)
  } finally {
    window.innerWidth = width
    window.dispatchEvent(new Event('resize'))
  }
})
