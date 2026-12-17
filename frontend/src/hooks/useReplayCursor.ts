import { createContext, useCallback, useContext, useLayoutEffect, useMemo, useReducer, useRef } from 'react'
import { useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import type { Location } from 'react-router-dom'
import type { ReplayReader } from '../lib/replayHistory'
export { createReplayLocationReader } from '../lib/replayHistory'

// The production data router can advance before React commits its next view.
export const ReplayLocationReader = createContext<ReplayReader | null>(null)

export interface ReplayCursor {
  runId: string | undefined
  locationKey: string
  replacing: boolean
  requestedTick: number | null
  /** Whether the selection was accepted for settlement on this entry. */
  commitTick: (tick: number) => boolean
}

export function parseReplayTick(params: URLSearchParams): number | null {
  const values = params.getAll('tick')
  const value = values[0]
  if (values.length !== 1 || !value || !/^\d+$/.test(value)) return null
  const tick = Number(value)
  return Number.isSafeInteger(tick) ? tick : null
}

/** The URL is a requested tick, not a frame index or a live animation clock. */
export function useReplayCursor(runId: string | undefined) {
  const location = useLocation()
  const readLocation = useContext(ReplayLocationReader)
  const navigate = useNavigate()
  const params = useMemo(() => new URLSearchParams(location.search), [location.search])
  const replaceAction = useNavigationType() === 'REPLACE'
  const requestedTick = parseReplayTick(params)
  const owner = useMemo(() => ({ runId }), [runId])
  // A delayed UI callback from another run/history entry must not navigate.
  const active = useRef<{ runId: typeof runId; location: Location; queued: number | null } | null>(null)
  useLayoutEffect(() => {
    active.current = { runId, location, queued: null }
    return () => { active.current = null }
  }, [runId, location])

  const currentEntry = useCallback(() => {
    if (!runId || active.current?.runId !== runId || active.current?.location !== location) return null
    const entry = readLocation ? readLocation() : location
    if (!entry) return null
    if (entry.key === location.key && entry.pathname === location.pathname
      && entry.search === location.search && entry.hash === location.hash) return entry
    return readLocation?.history?.owns(owner, entry.key) ? entry : null
  }, [runId, location, readLocation, owner])

  const replaceTick = useCallback((entry: Location, tick: number) => {
    const next = new URLSearchParams(entry.search)
    next.set('tick', String(tick))
    const search = `?${next.toString()}`
    const write = () => navigate({ search, hash: entry.hash }, {
      replace: true, state: entry.state, preventScrollReset: true,
    })
    if (readLocation?.history) return readLocation.history.issue(owner, entry, search, write)
    write()
    return true
  }, [navigate, owner, readLocation])

  // Coalesce gestures before issuing any replace. The last gesture may even
  // cancel the write by selecting the original tick.
  const [, scheduleFlush] = useReducer((n: number) => n + 1, 0)
  const commitTick = useCallback((tick: number) => {
    const origin = active.current
    if (!origin || !Number.isSafeInteger(tick) || tick < 0) return false
    const entry = currentEntry()
    if (!entry) return false
    if (entry.key !== location.key) {
      // This viewer already replaced the entry; React still presents the old
      // one. Settle against the proven live entry, not the old requested tick.
      return tick === parseReplayTick(new URLSearchParams(entry.search)) || replaceTick(entry, tick)
    }
    if (tick === requestedTick && origin.queued === null) return false
    origin.queued = tick
    scheduleFlush()
    return true
  }, [currentEntry, location.key, replaceTick, requestedTick])

  useLayoutEffect(() => {
    const origin = active.current
    if (!origin || origin.queued === null) return
    const tick = origin.queued
    origin.queued = null
    if (tick === requestedTick) return
    // A Back, run switch, or external replacement can win even after enqueue.
    const entry = currentEntry()
    if (!entry) return
    replaceTick(entry, tick)
  })

  const replacing = replaceAction && (!readLocation || readLocation.history?.owns(owner, location.key) === true)
  return { runId, locationKey: location.key, requestedTick, replacing, commitTick, params }
}
