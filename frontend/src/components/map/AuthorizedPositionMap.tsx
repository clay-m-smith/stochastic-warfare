import { useMemo } from 'react'
import { usePlayback } from '../../hooks/usePlayback'
import { useReplayCursor } from '../../hooks/useReplayCursor'
import type { SideFowFramesData } from '../../types/map'
import { PlaybackControls } from './PlaybackControls'

function fitPositions(frames: SideFowFramesData['frames']) {
  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (const { units } of frames) {
    for (const { x, y } of units) {
      minX = Math.min(minX, x)
      maxX = Math.max(maxX, x)
      minY = Math.min(minY, y)
      maxY = Math.max(maxY, y)
    }
  }

  // Use the same scale on both axes of the square plot and leave a margin.
  const span = Math.max(maxX - minX, maxY - minY) || 1
  const centerX = minX + (maxX - minX) / 2
  const centerY = minY + (maxY - minY) / 2
  return (x: number, y: number) => ({
    left: `${50 + 80 * ((x - centerX) / span)}%`,
    top: `${50 - 80 * ((y - centerY) / span)}%`,
  })
}

export function AuthorizedPositionMap({ runId, data }: { runId: string; data: SideFowFramesData }) {
  const { frames } = data
  const cursor = useReplayCursor(runId)
  const playback = usePlayback(frames, cursor)
  const position = useMemo(() => fitPositions(frames), [frames])
  const frame = frames[playback.currentFrame]

  return (
    <section aria-label="Authorized replay map" className="space-y-3">
      <h2 className="font-semibold">Recorded positions — {data.viewer_side}</h2>
      {frames.length === 0 ? (
        <p>No recorded frames.</p>
      ) : (
        <>
          <PlaybackControls
            currentFrame={playback.currentFrame}
            totalFrames={frames.length}
            currentTick={frame?.tick ?? null}
            isPlaying={playback.isPlaying}
            speed={playback.speed}
            speedOptions={playback.speedOptions}
            onPlay={playback.play}
            onPause={playback.pause}
            onStepForward={playback.stepForward}
            onStepBackward={playback.stepBackward}
            onSeek={playback.seekTo}
            onSetSpeed={playback.setSpeed}
          />
          {frame && (
            <>
              <div
                aria-hidden="true"
                className="relative aspect-square w-full max-w-lg rounded bg-gray-100 ring-1 ring-gray-300 dark:bg-gray-900 dark:ring-gray-700"
              >
                {frame.units.map(({ id, x, y }, i) => (
                  <span
                    key={id}
                    title={id}
                    style={position(x, y)}
                    className="absolute grid size-5 -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full bg-blue-700 text-[10px] text-white"
                  >
                    {i + 1}
                  </span>
                ))}
              </div>
              {frame.units.length === 0 ? (
                <p>No own units recorded at this tick.</p>
              ) : (
                <ol aria-label="Own units at this tick" className="list-decimal pl-6">
                  {frame.units.map(({ id, x, y }) => (
                    <li key={id}>
                      {id}
                      <span className="sr-only"> — East {x}, north {y}</span>
                    </li>
                  ))}
                </ol>
              )}
            </>
          )}
        </>
      )}
    </section>
  )
}
