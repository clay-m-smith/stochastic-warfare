import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { usePlayback } from '../../hooks/usePlayback'
import type { ReplayCursor } from '../../hooks/useReplayCursor'

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('usePlayback', () => {
  it('starts at frame 0 and not playing', () => {
    const { result } = renderHook(() => usePlayback(100))
    expect(result.current.currentFrame).toBe(0)
    expect(result.current.isPlaying).toBe(false)
    expect(result.current.speed).toBe(1)
  })

  it('seekTo changes frame', () => {
    const { result } = renderHook(() => usePlayback(100))
    act(() => result.current.seekTo(50))
    expect(result.current.currentFrame).toBe(50)
  })

  it('seekTo clamps to valid range', () => {
    const { result } = renderHook(() => usePlayback(10))
    act(() => result.current.seekTo(20))
    expect(result.current.currentFrame).toBe(9) // max = totalFrames - 1
    act(() => result.current.seekTo(-5))
    expect(result.current.currentFrame).toBe(0)
  })

  it('stepForward increments frame and pauses', () => {
    const { result } = renderHook(() => usePlayback(10))
    act(() => result.current.stepForward())
    expect(result.current.currentFrame).toBe(1)
    expect(result.current.isPlaying).toBe(false)
  })

  it('stepBackward decrements frame', () => {
    const { result } = renderHook(() => usePlayback(10))
    act(() => result.current.seekTo(5))
    act(() => result.current.stepBackward())
    expect(result.current.currentFrame).toBe(4)
  })

  it('stepBackward does not go below 0', () => {
    const { result } = renderHook(() => usePlayback(10))
    act(() => result.current.stepBackward())
    expect(result.current.currentFrame).toBe(0)
  })

  it('stepForward does not exceed max', () => {
    const { result } = renderHook(() => usePlayback(3))
    act(() => result.current.seekTo(2))
    act(() => result.current.stepForward())
    expect(result.current.currentFrame).toBe(2) // stays at max
  })

  it('play sets isPlaying to true', () => {
    const { result } = renderHook(() => usePlayback(100))
    act(() => result.current.play())
    expect(result.current.isPlaying).toBe(true)
  })

  it('pause sets isPlaying to false', () => {
    const { result } = renderHook(() => usePlayback(100))
    act(() => result.current.play())
    act(() => result.current.pause())
    expect(result.current.isPlaying).toBe(false)
  })

  it('setSpeed changes playback speed', () => {
    const { result } = renderHook(() => usePlayback(100))
    act(() => result.current.setSpeed(5))
    expect(result.current.speed).toBe(5)
  })

  it('does not play with 0 or 1 frames', () => {
    const { result } = renderHook(() => usePlayback(1))
    act(() => result.current.play())
    expect(result.current.isPlaying).toBe(false)
  })

  it('keeps index zero and publishes nothing for an empty sequence', () => {
    const commitTick = vi.fn()
    const { result } = renderHook(() => usePlayback([], {
      runId: 'a', locationKey: 'first', replacing: false, requestedTick: 10, commitTick,
    }))
    act(() => {
      result.current.stepForward()
      result.current.seekTo(10)
      result.current.pause()
    })
    expect(result.current.currentFrame).toBe(0)
    expect(commitTick).not.toHaveBeenCalled()
  })

  it('hydrates external requests without publishing, and retains a local duplicate index', () => {
    const frames = Object.freeze([2, 10, 10, 20].map((tick) => Object.freeze({ tick })))
    const cursor: ReplayCursor = {
      runId: 'a', locationKey: 'initial', requestedTick: 17, replacing: false, commitTick: vi.fn(() => true),
    }
    const { result, rerender } = renderHook((c) => usePlayback(frames, c), { initialProps: cursor })
    expect(result.current.currentFrame).toBe(1)
    expect(cursor.commitTick).not.toHaveBeenCalled()
    act(() => result.current.stepForward())
    expect(cursor.commitTick).toHaveBeenCalledWith(10)
    rerender({ ...cursor, requestedTick: 10, locationKey: 'self', replacing: true })
    expect(result.current.currentFrame).toBe(2)
    act(() => result.current.seekTo(3))
    const outgoing = { ...cursor, requestedTick: 20, locationKey: 'twenty', replacing: true }
    rerender(outgoing)
    act(() => result.current.seekTo(2))
    // The live entry is now 10. A render that still presents the outgoing
    // key is not another request for tick 20 and must not consume this seek.
    rerender({ ...outgoing, replacing: false })
    expect(result.current.currentFrame).toBe(2)
    rerender({ ...cursor, requestedTick: 10, locationKey: 'latest', replacing: true })
    expect(result.current.currentFrame).toBe(2)
    // Same tick reached via history is a new request, not a local step.
    rerender({ ...cursor, requestedTick: 10, locationKey: 'back', replacing: false })
    expect(result.current.currentFrame).toBe(1)
    rerender({ ...cursor, requestedTick: 0, locationKey: 'before' })
    expect(result.current.currentFrame).toBe(0)
    rerender({ ...cursor, requestedTick: 99, locationKey: 'after' })
    expect(result.current.currentFrame).toBe(3)
    expect(vi.mocked(cursor.commitTick).mock.calls).toEqual([[10], [20], [10]])

    // Unlike a RAF, a later *rejected seek* must not be preserved by the
    // preceding accepted selection's acknowledgement.
    act(() => result.current.seekTo(2))
    vi.mocked(cursor.commitTick).mockReturnValueOnce(false)
    act(() => result.current.seekTo(0))
    rerender({ ...cursor, requestedTick: 10, locationKey: 'accepted', replacing: true })
    expect(result.current.currentFrame).toBe(1)
  })

  it('publishes only on pause or on reaching the end, never on replay with no progress', () => {
    let nextFrame: FrameRequestCallback
    vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation((callback) => {
      nextFrame = callback
      return 1
    })
    const commitTick = vi.fn(() => true)
    const frames = Array.from({ length: 5 }, (_, i) => ({ tick: i * 3 }))
    const cursor: ReplayCursor = {
      runId: 'a', locationKey: 'first', replacing: false, requestedTick: null, commitTick,
    }
    const { result, rerender } = renderHook((c) => usePlayback(frames, c), { initialProps: cursor })
    act(() => result.current.play())
    act(() => {
      const start = performance.now()
      nextFrame(start + 50)
      nextFrame(start + 100)
    })
    const index = result.current.currentFrame
    expect(index).toBeGreaterThan(1)
    expect(commitTick).not.toHaveBeenCalled()
    act(() => result.current.pause())
    expect(commitTick).toHaveBeenCalledTimes(1)
    expect(commitTick).toHaveBeenCalledWith(index * 3)

    commitTick.mockClear()
    act(() => result.current.play())
    const start = performance.now()
    act(() => nextFrame(start + 50))
    expect(result.current.currentFrame).toBe(3)
    expect(commitTick).not.toHaveBeenCalled()
    act(() => nextFrame(start + 100))
    expect(result.current.currentFrame).toBe(4)
    expect(result.current.isPlaying).toBe(false)
    expect(commitTick.mock.calls).toEqual([[12]])

    act(() => result.current.play())
    act(() => nextFrame(performance.now() + 50))
    expect(result.current.isPlaying).toBe(false)
    expect(commitTick.mock.calls).toEqual([[12]])

    // Scrub while playing, then deliver one RAF before React commits the seek.
    commitTick.mockClear()
    rerender({ ...cursor, locationKey: 'restart', requestedTick: 0 })
    act(() => result.current.play())
    act(() => result.current.seekTo(1))
    act(() => nextFrame(performance.now() + 50))
    expect(result.current.currentFrame).toBe(2)
    rerender({ ...cursor, locationKey: 'seek', requestedTick: 3, replacing: true })
    expect(result.current.currentFrame).toBe(2)
    expect(result.current.isPlaying).toBe(true)
    expect(commitTick.mock.calls).toEqual([[3]])
  })

  it('switches local display projections without rewinding to an unsettled playback URL', () => {
    const cursor = { runId: 'civilian', locationKey: 'initial', requestedTick: 1, replacing: false, commitTick: vi.fn() }
    const toFrames = (ticks: number[]) => ticks.map(tick => ({ tick }))
    let advance!: FrameRequestCallback
    vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation(fn => { advance = fn; return 1 })
    const { result, rerender } = renderHook(({ frames, filtered }) => usePlayback(frames, cursor, filtered),
      { initialProps: { frames: toFrames([1, 2, 2, 3, 4]), filtered: false } })
    act(() => result.current.play())
    const start = performance.now()
    act(() => { advance(start + 50); advance(start + 100) })
    expect(result.current.currentFrame).toBe(2)
    rerender({ frames: toFrames([1, 2, 2, 3, 4]), filtered: true })
    expect(result.current.currentFrame).toBe(2)
    rerender({ frames: toFrames([1, 2, 3, 4]), filtered: false })
    expect(result.current.currentFrame).toBe(1)
    expect(result.current.isPlaying).toBe(true)
    expect(cursor.commitTick).not.toHaveBeenCalled()
  })

  it('preserves a delayed local seek acknowledgement across a filter change but honors an external POP', () => {
    const full = [1, 2, 2, 3, 4].map(tick => ({ tick }))
    const filtered = [1, 3, 4].map(tick => ({ tick }))
    const cursor = { runId: 'person', locationKey: 'one', requestedTick: 1, replacing: false, commitTick: vi.fn(() => true) }
    let advance!: FrameRequestCallback
    vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation(fn => { advance = fn; return 1 })
    const { result, rerender } = renderHook(({ side, entry }) => usePlayback(side ? filtered : full, entry, side),
      { initialProps: { side: false, entry: cursor } })
    act(() => result.current.play())
    act(() => result.current.seekTo(2))
    act(() => advance(performance.now() + 50))
    expect(result.current.currentFrame).toBe(3)
    rerender({ side: true, entry: cursor })
    expect(result.current.currentFrame).toBe(1) // live tick 3
    rerender({ side: true, entry: { ...cursor, requestedTick: 2, locationKey: 'own-seek', replacing: true } })
    expect(result.current.currentFrame).toBe(1)
    expect(result.current.isPlaying).toBe(true)
    rerender({ side: true, entry: { ...cursor, locationKey: 'back' } })
    expect(result.current.currentFrame).toBe(0)
    expect(result.current.isPlaying).toBe(false)
    expect(cursor.commitTick.mock.calls).toEqual([[2]])
  })
})
