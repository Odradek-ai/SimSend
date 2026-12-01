import { describe, expect, it, vi } from 'vitest'
import {
  allowanceText, capFrom, currentTheme, loadUsage, logOut, toggleTheme, wantMore
} from './platform'

const usage = {
  runs: { used: 0, free: 1 },
  questions: { used: 0, free: 10 },
  resets: '2027-01-01'
}
const okFetch = (body, status = 200) =>
  vi.fn().mockResolvedValue({ ok: status >= 200 && status < 300, status, json: async () => body })

describe('loadUsage', () => {
  it('returns data for the contract shape', async () => {
    const fetch = okFetch({ success: true, data: usage })
    expect(await loadUsage({ fetch })).toEqual(usage)
    expect(fetch.mock.calls[0][0]).toMatch(/\/api\/usage$/)
  })
  it('returns null on 404', async () => {
    expect(await loadUsage({ fetch: okFetch({ success: false }, 404) })).toBeNull()
  })
  it('returns null on a network error', async () => {
    expect(await loadUsage({ fetch: vi.fn().mockRejectedValue(new Error('down')) })).toBeNull()
  })
  it('returns null on a malformed body', async () => {
    const bad = { ...usage, runs: { used: '0', free: 1 } }
    expect(await loadUsage({ fetch: okFetch({ success: true, data: bad }) })).toBeNull()
    expect(await loadUsage({ fetch: okFetch('<html>') })).toBeNull()
  })
})

describe('allowanceText', () => {
  it('says "1 run and 10 questions left this month · resets 1 January"', () => {
    expect(allowanceText(usage)).toBe('1 run and 10 questions left this month · resets 1 January')
  })
  it('uses singular "1 question"', () => {
    const u = { ...usage, runs: { used: 1, free: 1 }, questions: { used: 9, free: 10 } }
    expect(allowanceText(u)).toBe('0 runs and 1 question left this month · resets 1 January')
  })
  it('says "Used up this month" when nothing is left', () => {
    const u = { ...usage, runs: { used: 1, free: 1 }, questions: { used: 10, free: 10 } }
    expect(allowanceText(u)).toBe('Used up this month · resets 1 January')
  })
})

describe('capFrom', () => {
  const err = (status, data) => ({ status, data })
  it('reads a cap error', () => {
    const e = err(429, { error: 'No more', error_code: 'cap_reached', cap: 'runs', resets: '2027-01-01' })
    expect(capFrom(e)).toEqual({ message: 'No more', cap: 'runs', resets: '2027-01-01' })
  })
  it('ignores other 429s and other statuses', () => {
    expect(capFrom(err(429, { error: 'Slow down' }))).toBeNull()
    expect(capFrom(err(500, { error_code: 'cap_reached', cap: 'runs' }))).toBeNull()
    expect(capFrom(null)).toBeNull()
  })
})

describe('wantMore', () => {
  it('posts the feedback section with X-AB-Client and same-origin credentials', async () => {
    const fetch = okFetch({})
    expect(await wantMore({ fetch })).toBe(true)
    expect(fetch).toHaveBeenCalledWith('/api/interest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-AB-Client': '1' },
      body: JSON.stringify({ section: 'feedback' }),
      credentials: 'same-origin'
    })
  })
  it('is false on failure', async () => {
    expect(await wantMore({ fetch: okFetch({}, 500) })).toBe(false)
    expect(await wantMore({ fetch: vi.fn().mockRejectedValue(new Error('x')) })).toBe(false)
  })
})

describe('logOut', () => {
  it('leaves for / even when the request fails', async () => {
    const location = { assign: vi.fn() }
    const fetch = vi.fn().mockRejectedValue(new Error('down'))
    await logOut({ fetch, location })
    expect(fetch.mock.calls[0][0]).toBe('/api/auth/logout')
    expect(fetch.mock.calls[0][1].headers['X-AB-Client']).toBe('1')
    expect(location.assign).toHaveBeenCalledWith('/')
  })
})

describe('theme', () => {
  const fakeDoc = (initial) => {
    const attrs = initial ? { 'data-theme': initial } : {}
    return {
      documentElement: {
        getAttribute: (k) => attrs[k] ?? null,
        setAttribute: (k, v) => { attrs[k] = v }
      }
    }
  }
  it('toggleTheme stores eta.theme and sets data-theme', () => {
    const doc = fakeDoc('light')
    const store = {}
    const storage = { setItem: (k, v) => { store[k] = v } }
    expect(toggleTheme({ doc, storage })).toBe('dark')
    expect(store['eta.theme']).toBe('dark')
    expect(currentTheme({ doc })).toBe('dark')
    expect(toggleTheme({ doc, storage })).toBe('light')
  })
  it('survives storage that throws', () => {
    const doc = fakeDoc('dark')
    const storage = { setItem: () => { throw new Error('blocked') } }
    expect(toggleTheme({ doc, storage })).toBe('light')
  })
})
