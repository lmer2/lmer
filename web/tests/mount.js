import { flushPromises, mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import * as directives from 'vuetify/directives'

// tests/timing_budgets.py's wait scale, which the gate runner sets and the mounted
// suites inherit: a wall-clock bound in a vitest file is stretched the same way,
// and a factor that file refuses is refused here too.
const SCALE = (() => {
  const raw = (process.env.LMER_TESTS_WAIT_SCALE || '').trim()
  if (!raw) return 1
  const value = Number(raw)
  if (!(value >= 1 && value <= 32)) throw new Error(`LMER_TESTS_WAIT_SCALE=${raw} is not between 1 and 32`)
  return value
})()
export const stretch = (ms) => Math.round(ms * SCALE)

// vi.waitFor's own 1 s default is shorter than a whole-app render takes late in a
// loaded full suite.
export const RENDER = { timeout: stretch(5000) }

export function mountPane(component, props, options = {}) {
  return mount(component, {
    props,
    attachTo: document.body,
    global: { ...options.global, plugins: [createVuetify({ components, directives })] },
  })
}

export function deferred() {
  let resolve
  let reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

// The bar's project switcher (#547). Its menu renders in an overlay outside the
// wrapper, so the entry is found in the document.
export async function chooseProject(wrapper, name) {
  await wrapper.get('.project-switcher').trigger('click')
  await flushPromises()
  const item = [...document.querySelectorAll('.project-switcher-list .v-list-item')]
    .find(row => row.querySelector('.v-list-item-title')?.textContent.trim() === name)
  if (!item) throw new Error(`no ${name} entry in the project switcher`)
  item.click()
  await flushPromises()
}
