import { useState, useCallback, useRef, useEffect, useLayoutEffect } from 'react'
import type { ReplayCursor } from './useReplayCursor'

const SPEED_OPTIONS = [1, 2, 5, 10] as const
export type PlaybackSpeed = (typeof SPEED_OPTIONS)[number]

type Frames = readonly { readonly tick: number }[]

/** Resolve against the displayed sequence, retaining its order and first tie. */
function frameIndex(frames: Frames, requested: number | null): number {
  if (requested === null || frames.length === 0) return 0
  let lowest = 0
  let floor = -1
  for (const [i, { tick }] of frames.entries()) {
    if (tick === requested) return i
    if (tick < frames[lowest]!.tick) lowest = i
    if (tick < requested && (floor < 0 || tick > frames[floor]!.tick)) floor = i
  }
  return floor >= 0 ? floor : lowest
}

export function usePlayback(source: number | Frames, cursor?: ReplayCursor, projection?: boolean) {
  const frames = typeof source === 'number' ? undefined : source
  const totalFrames = typeof source === 'number' ? source : source.length
  const [currentFrame, setCurrentFrame] = useState(0)
  const index = useRef(0)
  const [isPlaying, setIsPlaying] = useState(false)
  const [speed, setSpeed] = useState<PlaybackSpeed>(1)
  const rafRef = useRef<number | null>(null)
  const lastTimeRef = useRef<number>(0)
  const frameIntervalMs = 1000 / 30 // base 30fps

  const moveTo = useCallback((frame: number) => {
    const next = Math.max(0, Math.min(frame, totalFrames - 1))
    index.current = next
    setCurrentFrame(next)
    return next
  }, [totalFrames])

  // Layout can resolve a replacement frame list before React renders the
  // new index. Consumers must not commit withdrawals for that obsolete index.
  const isFrameCurrent = useCallback((frame: number) => frame === index.current, [])

  const { requestedTick, runId, locationKey, replacing, commitTick } = cursor ?? {}
  const previousView = useRef({ frames, projection, runId, locationKey, requestedTick })
  const pending = useRef<{ runId: string | undefined; frames: Frames; index: number; tick: number } | null>(null)
  const selectedIndex = useRef(0)
  // Ownership is live metadata, not a new request for the rendered location.
  const ownReplace = useRef(replacing)
  useLayoutEffect(() => { ownReplace.current = replacing }, [replacing])
  useLayoutEffect(() => {
    const own = pending.current
    const prev = previousView.current
    previousView.current = { frames, projection, runId, locationKey, requestedTick }
    const ack = ownReplace.current && own && own.runId === runId &&
      own.index === selectedIndex.current && own.tick === requestedTick
    if (frames && prev.frames && projection !== prev.projection && runId === prev.runId && (
      (locationKey === prev.locationKey && requestedTick === prev.requestedTick) || (ack && own.frames === prev.frames)
    )) {
      // A display filter isn't a seek: the URL can still refer to the tick
      // that started playback. Preserve the live index/tick without pausing.
      const liveTick = prev.frames[index.current]?.tick
      if (liveTick !== undefined && frames[index.current]?.tick !== liveTick) moveTo(frameIndex(frames, liveTick))
      // A seek may already have queued a replace for a different tick than
      // the live RAF. Carry that request separately, until its own ack or a POP.
      if (own && own.frames === prev.frames && own.runId === runId && own.index === selectedIndex.current &&
          locationKey === prev.locationKey) {
        const i = frames[own.index]?.tick === own.tick ? own.index : frameIndex(frames, own.tick)
        selectedIndex.current = i
        pending.current = { ...own, frames, index: i }
      } else pending.current = null
      return
    }
    pending.current = null
    if (frames && requestedTick !== undefined) {
      // Only acknowledge our own replace. A POP (even to the same tick)
      // rehydrates to the first matching frame; no hydration writes a tick.
      if (ack && own.frames === frames) return
      moveTo(frameIndex(frames, requestedTick))
      setIsPlaying(false)
    } else {
      moveTo(index.current)
    }
  }, [frames, projection, requestedTick, runId, locationKey, moveTo])

  const commit = useCallback((i: number) => {
    const frame = frames?.[i]
    if (!frames || !frame || !commitTick) return
    // A nested seek changes the selection. An ordinary RAF changes only the
    // displayed index and must not invalidate a seek awaiting acknowledgement.
    selectedIndex.current = i
    if (commitTick(frame.tick) && selectedIndex.current === i) pending.current = { runId, frames, index: i, tick: frame.tick }
  }, [frames, commitTick, runId])

  const play = useCallback(() => {
    if (totalFrames <= 1) return
    setIsPlaying(true)
  }, [totalFrames])

  const pause = useCallback(() => {
    setIsPlaying(false)
    commit(index.current)
  }, [commit])

  const stepForward = useCallback(() => {
    setIsPlaying(false)
    commit(moveTo(index.current + 1))
  }, [commit, moveTo])

  const stepBackward = useCallback(() => {
    setIsPlaying(false)
    commit(moveTo(index.current - 1))
  }, [commit, moveTo])

  const seekTo = useCallback(
    (frame: number) => {
      if (Number.isFinite(frame)) commit(moveTo(Math.trunc(frame)))
    },
    [commit, moveTo],
  )

  const changeSpeed = useCallback((newSpeed: PlaybackSpeed) => {
    setSpeed(newSpeed)
  }, [])

  // Animation loop
  useEffect(() => {
    if (!isPlaying || totalFrames <= 1) return

    const tick = (time: number) => {
      const elapsed = time - lastTimeRef.current
      const interval = frameIntervalMs / speed
      if (elapsed >= interval) {
        lastTimeRef.current = time
        if (index.current >= totalFrames - 1) {
          setIsPlaying(false)
          return
        }
        const next = moveTo(index.current + 1)
        if (next === totalFrames - 1) {
          setIsPlaying(false)
          commit(next)
          return
        }
      }
      rafRef.current = requestAnimationFrame(tick)
    }

    lastTimeRef.current = performance.now()
    rafRef.current = requestAnimationFrame(tick)

    return () => {
      if (rafRef.current != null) {
        cancelAnimationFrame(rafRef.current)
      }
    }
  }, [isPlaying, totalFrames, speed, frameIntervalMs, moveTo, commit])

  return {
    currentFrame,
    isFrameCurrent,
    isPlaying,
    speed,
    play,
    pause,
    stepForward,
    stepBackward,
    seekTo,
    setSpeed: changeSpeed,
    speedOptions: SPEED_OPTIONS,
  }
}
