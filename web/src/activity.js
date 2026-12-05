// What a live session's harness is doing, as the platform carries it.
//
// The value is `session.activity.work` on a run row and `activity.work` on
// GET /api/assistant, normalised by the session's own supervisor
// (docs/SESSION-ACTIVITY.md). Nothing here reads a terminal: a state the
// platform did not report is "Activity unknown", never a guess.
import {
  mdiAccountClockOutline, mdiHelpCircleOutline, mdiPauseCircleOutline, mdiProgressClock,
} from '@mdi/js'
import { duration } from './format.js'

const UNKNOWN_REASONS = {
  'not-reported': "This session does not report what its harness is doing (its harness has no activity signal, or its image predates one).",
  unreadable: "The harness's activity report could not be read.",
  unconfirmed: 'The harness last said it was working, but its terminal has been quiet too long to confirm it.',
  stale: "The harness's state has not been observed recently.",
  'harness-error': 'The harness reports an error state.',
  'no-reading': 'No current reading from this session: the platform could not read it in time, this page could not reach the platform, or the last reading has run out.',
}

// A reading older than this on the page is not shown as a state: three missed polls
// (10 s each) and a "Working" timer would otherwise keep counting on old news.
export const MAX_READING_AGE_MS = 35000

// How long after it arrived a reading may be shown without a newer one. A
// "Working" or "Waiting" carries the supervisor's `valid_for`: how much longer it
// would itself have served that state with nothing new to go on
// (docs/SESSION-ACTIVITY.md). The page's age limit applies on top, so the
// sooner of the two ends it.
export function readingLifetimeMs(work) {
  const validFor = work?.valid_for
  if ((work?.state === 'working' || work?.state === 'waiting')
      && typeof validFor === 'number' && Number.isFinite(validFor) && validFor >= 0) {
    return Math.min(validFor * 1000, MAX_READING_AGE_MS)
  }
  return MAX_READING_AGE_MS
}

// Codex's own spelling ("1m 28s"), since that is the status an operator compares this with.
export function elapsedLabel(seconds) {
  if (seconds === null || seconds === undefined) return null
  const value = Number(seconds)
  if (!Number.isFinite(value) || value < 0) return null
  const total = Math.floor(value)
  if (total < 60) return `${total}s`
  if (total < 3600) return `${Math.floor(total / 60)}m ${String(total % 60).padStart(2, '0')}s`
  return `${Math.floor(total / 3600)}h ${String(Math.floor((total % 3600) / 60)).padStart(2, '0')}m`
}

// `seconds` is passed separately so a caller can tick it forward between polls.
// `label` is always `words` followed by a space and `time` when there is one; they are
// returned apart so a chip too narrow for all of it can give up the words and keep the
// time, which a cut label would show as a smaller number.
export function activityView(activity, seconds = activity?.work?.seconds) {
  const work = activity?.work
  const source = work?.source ? ` Reported by ${work.source}.` : ''
  switch (work?.state) {
    case 'working': {
      const elapsed = elapsedLabel(seconds)
      return {
        state: 'working', icon: mdiProgressClock,
        words: 'Working', time: elapsed,
        label: elapsed ? `Working ${elapsed}` : 'Working',
        title: `The harness is working${elapsed ? ` and has been for ${elapsed}` : ''}.${source}`,
      }
    }
    case 'waiting': {
      const on = work.waiting_on === 'approval' ? 'approval' : work.waiting_on === 'input' ? 'input' : null
      return {
        state: 'waiting', icon: mdiAccountClockOutline,
        words: on ? `Waiting for ${on}` : 'Waiting', time: null,
        label: on ? `Waiting for ${on}` : 'Waiting',
        title: `The harness is waiting${on ? ` for ${on}` : ''}${elapsedLabel(seconds) ? ` (${elapsedLabel(seconds)})` : ''}.${source}`,
      }
    }
    case 'idle': {
      const quiet = duration(seconds)
      return {
        state: 'idle', icon: mdiPauseCircleOutline,
        words: 'Idle', time: quiet || null,
        label: quiet ? `Idle ${quiet}` : 'Idle',
        title: `The harness is idle at its prompt.${source}`,
      }
    }
    default:
      return {
        state: 'unknown', icon: mdiHelpCircleOutline,
        words: 'Activity unknown', time: null,
        label: 'Activity unknown',
        // No value at all is a missing reading; a value without a reason is a
        // session that does not report.
        title: (work ? UNKNOWN_REASONS[work.reason] || UNKNOWN_REASONS['not-reported'] : UNKNOWN_REASONS['no-reading']) + source,
      }
  }
}
