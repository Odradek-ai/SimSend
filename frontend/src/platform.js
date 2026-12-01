// The studio's link to the platform it may be signed in through: the free
// allowance, cap notices, the "I want more" request, log out and the theme.
// Functions take an optional { fetch, storage, location, doc } so tests can
// stub the browser; each defaults to the real global.
import { ref } from 'vue'
import { apiBase, setCapHandler } from './api/index.js'

export const isPlatform = ref(false)
export const usage = ref(null)
export const capNotice = ref(null)

const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
  'August', 'September', 'October', 'November', 'December']

const isCount = (c) => !!c && Number.isFinite(c.used) && Number.isFinite(c.free)

/** Fetch the signed-in company's allowance, or null when running locally. */
export async function loadUsage({ fetch = globalThis.fetch } = {}) {
  try {
    const res = await fetch(apiBase() + '/api/usage', { credentials: 'same-origin' })
    if (!res.ok) return null
    const body = await res.json()
    const d = body && body.success === true ? body.data : null
    if (!d || !isCount(d.runs) || !isCount(d.questions)) return null
    if (d.resets != null && typeof d.resets !== 'string') return null
    return { runs: d.runs, questions: d.questions, resets: d.resets ?? null }
  } catch {
    return null
  }
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`

// '2027-01-01' -> '1 January' (no leading zero, English month names)
const dayMonth = (iso) => {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || '')
  if (!m || +m[2] < 1 || +m[2] > 12) return ''
  return `${+m[3]} ${MONTHS[+m[2] - 1]}`
}

export function allowanceText(u) {
  const runs = Math.max(0, u.runs.free - u.runs.used)
  const questions = Math.max(0, u.questions.free - u.questions.used)
  const when = dayMonth(u.resets)
  const tail = when ? ` · resets ${when}` : ''
  if (runs === 0 && questions === 0) return `Used up this month${tail}`
  return `${plural(runs, 'run', 'runs')} and ${plural(questions, 'question', 'questions')} left this month${tail}`
}

/** Read an ApiError for a reached cap, or null for anything else. */
export function capFrom(error) {
  if (!error || error.status !== 429 || error.data?.error_code !== 'cap_reached') return null
  return {
    message: error.data.error || error.message || '',
    cap: error.data.cap ?? null,
    resets: error.data.resets ?? null
  }
}

/** Called by the axios interceptor for every failed request. */
export function reportCap(error) {
  const cap = capFrom(error)
  if (cap) capNotice.value = cap
}
setCapHandler(reportCap)

/** Tell the platform this person wants more of the Customer feedback section. */
export async function wantMore({ fetch = globalThis.fetch } = {}) {
  try {
    const res = await fetch('/api/interest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-AB-Client': '1' },
      body: JSON.stringify({ section: 'feedback' }),
      credentials: 'same-origin'
    })
    return !!res.ok
  } catch {
    return false
  }
}

export async function logOut({ fetch = globalThis.fetch, location = globalThis.location } = {}) {
  try {
    await fetch('/api/auth/logout', {
      method: 'POST',
      headers: { 'X-AB-Client': '1' },
      credentials: 'same-origin'
    })
  } catch { /* leave anyway */ }
  location.assign('/')
}

export function currentTheme({ doc = globalThis.document } = {}) {
  const set = doc.documentElement.getAttribute('data-theme')
  if (set) return set
  const mm = doc.defaultView && doc.defaultView.matchMedia
  return mm && doc.defaultView.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

export function toggleTheme({ doc = globalThis.document, storage = globalThis.localStorage } = {}) {
  const next = currentTheme({ doc }) === 'dark' ? 'light' : 'dark'
  doc.documentElement.setAttribute('data-theme', next)
  try { storage.setItem('eta.theme', next) } catch { /* storage is a convenience */ }
  return next
}
