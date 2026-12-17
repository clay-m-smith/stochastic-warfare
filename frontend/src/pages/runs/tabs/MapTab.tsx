import { Link } from 'react-router-dom'
import { useMemo } from 'react'
import { LoadingSpinner } from '../../../components/LoadingSpinner'
import { OperatorMapFrames } from '../../../components/map/ReplayFrameError'
import { TacticalMap } from '../../../components/map/TacticalMap'
import { useRunTerrain } from '../../../hooks/useMap'
import { useRunEvents } from '../../../hooks/useRuns'
import { useReplayCursor } from '../../../hooks/useReplayCursor'
import { buildEngagementArcs } from '../../../lib/engagementProcessing'
import { interpolateFrames } from '../../../lib/frameInterpolation'
import type { RunResult } from '../../../types/api'
import type { MapReplayFrame } from '../../../types/map'

interface MapTabProps {
  runId: string
  result?: RunResult | null
}

export function MapTab(props: MapTabProps) {
  return (
    <OperatorMapFrames runId={props.runId}>
      {frames => <EmbeddedMap {...props} rawFrames={frames} />}
    </OperatorMapFrames>
  )
}

function EmbeddedMap({ runId, result, rawFrames }: MapTabProps & { rawFrames: MapReplayFrame[] }) {
  const cursor = useReplayCursor(runId)
  const { data: terrain, isLoading: terrainLoading } = useRunTerrain(runId)
  const events = useRunEvents(runId, { limit: 10000 })

  const eventsData = events.isError ? undefined : events.data
  // Interpolate for smooth playback when few frames (strategic campaigns)
  const frames = useMemo(() => eventsData ? interpolateFrames(rawFrames) : rawFrames, [rawFrames, eventsData])

  if (terrainLoading || events.isPending) return <LoadingSpinner />

  const engagementArcs = eventsData ? buildEngagementArcs(eventsData.events, frames) : []

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-end">
        <Link
          to={{ pathname: `/map/${encodeURIComponent(runId)}`, search: cursor.params.toString() }}
          className="inline-flex items-center rounded border border-gray-300 bg-white px-2.5 py-1 text-xs font-medium text-gray-700 shadow-sm hover:bg-gray-50 dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200 dark:hover:bg-gray-700"
        >
          Fullscreen map
        </Link>
      </div>
      {events.isError && <p role="alert">Replay events unavailable. Showing recorded frames only.</p>}
      <div className="h-[600px]">
        <TacticalMap
          terrain={terrain!}
          frames={frames}
          engagementArcs={engagementArcs}
          cursor={cursor}
          durationS={result?.duration_s}
          ticksExecuted={result?.ticks_executed}
        />
      </div>
    </div>
  )
}
