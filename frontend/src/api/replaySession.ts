import { ApiError } from './client'

// The browser manages the HttpOnly cookie. The tag identifies a cache lifetime,
// not a credential; neither it nor the pairing code belongs in storage or a URL.
const path = '/api/replay-auth/session'
const options = {
  cache: 'no-store', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
} as const

// Storage can deny display or request a fresh check. It NEVER grants access.
export const replayChanged = 'replay-session-changed'
const signOutPending = 'replay-sign-out-pending'
let memoryLock = false
let lockStored = true
let ending: Promise<void> | undefined
let revocationFailedHere = false

export function signOutUnconfirmed() {
  if (!lockStored) return memoryLock
  try { return localStorage.getItem(signOutPending) === 'pending' } catch { return memoryLock }
}

function setSignOutLock(locked: boolean, notifyHere = true) {
  memoryLock = locked
  try {
    if (locked) localStorage.setItem(signOutPending, 'pending')
    else localStorage.removeItem(signOutPending)
    lockStored = true
  } catch { lockStored = false } // Reads may still succeed if just writes were disabled.
  notifyReplayChange(notifyHere)
}

export function notifyReplayChange(notifyHere = true) {
  try {
    localStorage.setItem(replayChanged, 'changed')
    localStorage.removeItem(replayChanged)
  } catch { /* Focus, visibility and expiry checks still work without storage. */ }
  if (notifyHere) window.dispatchEvent(new Event(replayChanged))
}

export interface ReplaySession {
  tag: string
  expiresAt: number
  role: 'operator' | 'player'
  sides: string[]
}

/** Transport check only; local addresses never grant replay access. */
function canPairReplay({ protocol, hostname } = location) {
  return hostname === 'sw-replay.localhost' && (protocol === 'https:' || protocol === 'http:')
}

export function replaySetupIssue(): string | null {
  if (!canPairReplay()) return 'Open the replay viewer at sw-replay.localhost to pair. Reserve this hostname for replay.'
  if (typeof navigator.locks?.request !== 'function') return 'Use a browser that supports Web Locks to sign in to replay.'
  try {
    localStorage.setItem('replay-storage-check', 'check')
    localStorage.removeItem('replay-storage-check')
  } catch {
    return 'Enable site storage for this replay viewer so sign-out can be coordinated across tabs.'
  }
  return null
}

async function coordinate<T>(fn: () => Promise<T>): Promise<T> {
  return await navigator.locks.request('sw-replay-session-write', fn)
}

export class UnconfirmedSignOut extends Error {}

async function sessionFrom(response: Response): Promise<ReplaySession | null> {
  if (response.status !== 200) throw new ApiError(response.status, 'Replay session request failed.')
  const body = await response.json()
  if (body?.authenticated === false) return null
  if (body?.authenticated !== true || typeof body.session_tag !== 'string' || !body.session_tag.trim()
      || typeof body.expires_at !== 'string'
      || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(body.expires_at)) {
    throw new Error('Invalid replay session.')
  }
  if ((body.role !== 'operator' && body.role !== 'player') || !Array.isArray(body.sides)
      || !body.sides.every((s: unknown) => typeof s === 'string' && s !== '' && s.trim() === s)
      || (body.role === 'operator' && body.sides.length !== 0)) {
    throw new Error('Invalid replay access.')
  }
  const expiresAt = Date.parse(body.expires_at)
  if (!Number.isFinite(expiresAt)) throw new Error('Invalid replay session expiry.')
  return expiresAt > Date.now() ? { tag: body.session_tag, expiresAt, role: body.role, sides: body.sides } : null
}

export async function readReplaySession(signal: AbortSignal, runId?: string): Promise<ReplaySession | null> {
  const statusPath = runId ? `${path}?${new URLSearchParams({ run_id: runId })}` : path
  if (signOutUnconfirmed()) {
    // A suspended/closed document might never have processed its DELETE
    // response. Wait behind any live writer, then finish that explicit sign-out
    // idempotently. Only a 204, NOT a signed-out GET, releases the deny marker.
    return coordinate(async () => {
      signal.throwIfAborted()
      if (signOutUnconfirmed()) {
        if (revocationFailedHere) throw new UnconfirmedSignOut()
        await revoke(false)
        return null
      }
      return sessionFrom(await fetch(statusPath, { ...options, signal }))
    })
  }
  return sessionFrom(await fetch(statusPath, { ...options, signal }))
}

export async function pairReplaySession(code: string, signal: AbortSignal) {
  if (!canPairReplay()) throw new Error('Open sw-replay.localhost to pair.')
  return coordinate(async () => {
    signal.throwIfAborted()
    if (signOutUnconfirmed()) throw new UnconfirmedSignOut()
    return sessionFrom(await fetch(path, {
      ...options, signal, method: 'POST',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }),
    }))
  })
}

async function revoke(notifyHere: boolean) {
  try {
    const response = await fetch(path, { ...options, method: 'DELETE', keepalive: true })
    if (response.status !== 204) throw new UnconfirmedSignOut()
  } catch {
    revocationFailedHere = true
    throw new UnconfirmedSignOut()
  }
  revocationFailedHere = false
  setSignOutLock(false, notifyHere)
}

export function endReplaySession() {
  if (!ending) {
    setSignOutLock(true)
    // Navigating away may unmount the button. Do not cancel revocation with
    // its component or let a newly mounted viewer read the still-valid cookie.
    ending = coordinate(async () => {
      // A concurrent retry in a second document may already have completed it.
      if (!signOutUnconfirmed()) return
      await revoke(true)
    }).finally(() => { ending = undefined })
  }
  return ending
}
