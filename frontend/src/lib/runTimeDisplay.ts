/** Labels and validation for archived run durations, not per-tick clock readings. */
export const ESTIMATED_TIME_AXIS = 'Estimated elapsed time (s, run average)'

export function isRecordedDuration(seconds: number | undefined): seconds is number {
  return seconds != null && Number.isFinite(seconds) && seconds >= 0
}

export function averageSecondsPerTick(duration: number | undefined, ticks: number | undefined): number | null {
  if (!isRecordedDuration(duration) || ticks == null || !Number.isSafeInteger(ticks) || ticks <= 0) return null
  const average = duration / ticks
  return average > 0 ? average : null
}
