import { renderHook } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { usePlayback } from '../../hooks/usePlayback'
import { interpolateFrames } from '../../lib/frameInterpolation'
import type { MapReplayFrame, MapUnitFrame } from '../../types/map'

const helper: MapUnitFrame = {
  id: 'library-helper', type: 'Volunteer', side: 'Library', status: 0,
  x: 0, y: 2, heading: 0, domain: 0,
}
const book = { ...helper, id: 'new-book', type: 'Book' }

function published(frame: MapReplayFrame) {
  return {
    rows: frame.units.map(({ id, type, status, heading }) => ({ id, type, status, heading })),
    listed: frame.detected,
  }
}

it('publishes additions, withdrawals and changed metadata only at their observed ticks', () => {
  const start = { tick: 0, units: [helper], detected: { Library: [helper.id] } }
  const next = {
    tick: 10, units: [book, { ...helper, type: 'Clerk', status: 1, heading: 90, x: 4, y: 8 }],
    detected: { Library: [book.id] },
  }
  const end = { tick: 20, units: [helper], detected: { Library: [] } }
  const source = [start, next, end]
  const before = structuredClone(source)
  const display = interpolateFrames(source)

  // The original midpoint rule already listed the new book at displayed tick 6.
  expect(published(display.find(f => f.tick === 6)!)).toEqual(published(start))
  for (const frame of display) {
    const observation = frame.tick < 10 ? start : frame.tick < 20 ? next : end
    expect(published(frame)).toEqual(published(observation))
  }
  expect(display[display.length - 1]).toBe(end)
  expect(source).toEqual(before)
})

it('preserves missing visibility metadata and interpolates only the common record’s position', () => {
  const end = {
    tick: 10, units: [{ ...helper, x: 20, y: 12 }], detected: { Library: [helper.id] },
  }
  const display = interpolateFrames([{ tick: 0, units: [helper] }, end])
  expect(display.find(f => f.tick === 8)!.detected).toBeUndefined()
  for (const [index, frame] of display.entries()) {
    const t = index / (display.length - 1)
    expect(frame.units[0]!.x).toBeCloseTo(20 * t)
    expect(frame.units[0]!.y).toBeCloseTo(2 + 10 * t)
    expect(frame.detected).toEqual(frame.tick < 10 ? undefined : end.detected)
  }
})

it('hydrates a repeated tick to its first capture, then presents same-tick captures in source order', () => {
  const first = { tick: 5, units: [book], detected: { Library: [book.id] } }
  const second = { tick: 5, units: [helper], detected: { Library: [] } }
  const source = [
    { tick: 0, units: [] }, first, second, { tick: 9, units: [] },
  ]
  const display = interpolateFrames(source)
  const { result } = renderHook(() => usePlayback(display, {
    runId: 'library', locationKey: 'open', requestedTick: 5, replacing: false, commitTick: vi.fn(),
  }))
  expect(published(display[result.current.currentFrame]!)).toEqual(published(first))
  const captureStride = (display.length - 1) / (source.length - 1)
  for (const [index, frame] of display.entries()) {
    if (frame.tick === 5) {
      expect(published(frame)).toEqual(published(index < 2 * captureStride ? first : second))
    }
  }
  expect(display.find(f => f.tick === 6)!.units).toEqual(second.units)
})
