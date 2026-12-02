import { waitsOnOperator } from './format.js'

export function fleetTitle(state, online) {
  if (!online) return '⚠ offline — lmer'
  const waiting = state?.totals?.waiting ?? state?.totals?.attention
  if ((state?.attention || []).some(waitsOnOperator) || waiting > 0) return '⏳ waiting — lmer'
  if (state?.totals?.live > 0) return '▶ working — lmer'
  return '· idle — lmer'
}
