import type { MapReplayFrame, MapUnitFrame } from '../types/map'

const TARGET_MIN_FRAMES = 300

/**
 * When a run has few captured frames (e.g. strategic-tick campaigns),
 * generate interpolated intermediate frames for smooth playback while
 * keeping discrete status, arrivals, and detection state causal.
 */
export function interpolateFrames(frames: MapReplayFrame[]): MapReplayFrame[] {
  if (frames.length >= TARGET_MIN_FRAMES || frames.length < 2) return frames

  const expansionFactor = Math.ceil(TARGET_MIN_FRAMES / (frames.length - 1))
  const result: MapReplayFrame[] = []

  for (let i = 0; i < frames.length - 1; i++) {
    const f0 = frames[i]!
    const f1 = frames[i + 1]!

    for (let s = 0; s < expansionFactor; s++) {
      const t = s / expansionFactor
      const tick = Math.round(f0.tick + (f1.tick - f0.tick) * t)
      result.push(t === 0 ? f0 : lerpFrame(f0, f1, t, tick))
    }
  }

  // Append final frame
  result.push(frames[frames.length - 1]!)
  return result
}

function lerpFrame(a: MapReplayFrame, b: MapReplayFrame, t: number, tick: number): MapReplayFrame {
  // Hold the earlier observation until the displayed tick reaches the later one.
  // Equal capture ticks keep a's rows until the next capture in source order.
  const useA = tick === a.tick || tick < b.tick
  const observed = useA ? a : b
  const other = useA ? b : a
  const otherById = new Map<string, MapUnitFrame>()
  for (const unit of other.units) {
    otherById.set(unit.id, unit)
  }

  const units: MapUnitFrame[] = observed.units.map((unit) => {
    const match = otherById.get(unit.id)
    if (!match) return unit
    const from = useA ? unit : match
    const to = useA ? match : unit
    return {
      ...unit,
      x: from.x + (to.x - from.x) * t,
      y: from.y + (to.y - from.y) * t,
    }
  })

  return { tick, units, detected: observed.detected }
}
