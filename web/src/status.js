// What a run records about itself (`run.status`), as an icon and a word.
//
// The icon is what lets two statuses be told apart without reading them, and the
// word is what lets them be told apart without seeing the icon. A status this table
// does not know is still shown, under a neutral icon, because the value is free
// text in the run's own record.
import {
  mdiArchiveOutline, mdiCheckCircleOutline, mdiCloseCircleOutline, mdiPlayCircleOutline,
  mdiTagOutline,
} from '@mdi/js'

const STATUS_ICONS = {
  'in-progress': mdiPlayCircleOutline,
  complete: mdiCheckCircleOutline,
  archived: mdiArchiveOutline,
  failed: mdiCloseCircleOutline,
}

export function statusView(status) {
  if (typeof status !== 'string' || !status) return null
  return { label: status, icon: STATUS_ICONS[status] || mdiTagOutline }
}
