import { Link, useParams } from 'react-router-dom'
import { EmptyState } from '../../components/EmptyState'
import { LoadingSpinner } from '../../components/LoadingSpinner'
import { FullMapFrames } from '../../components/map/ReplayFrameError'
import { TacticalMap } from '../../components/map/TacticalMap'
import { useRunTerrain } from '../../hooks/useMap'
import { useRunEvents } from '../../hooks/useRuns'
import { useReplayCursor } from '../../hooks/useReplayCursor'
import { buildEngagementArcs } from '../../lib/engagementProcessing'
import type { MapReplayFrame } from '../../types/map'

export function FullscreenMapPage() {
  const { runId } = useParams<{ runId: string }>()
  if (!runId) return <EmptyState message="No run ID specified" />
  return (
    <FullMapFrames runId={runId}>
      {frames => <FullscreenMap runId={runId} frames={frames} />}
    </FullMapFrames>
  )
}

function FullscreenMap({ runId, frames }: { runId: string; frames: MapReplayFrame[] }) {
  const cursor = useReplayCursor(runId)
  const { data: terrain, isLoading: terrainLoading } = useRunTerrain(runId)
  const events = useRunEvents(runId, { limit: 10000 })
  const eventsData = events.isError ? undefined : events.data

  if (terrainLoading || events.isPending) return <LoadingSpinner />

  const engagementArcs = eventsData ? buildEngagementArcs(eventsData.events, frames) : []
  const returnParams = new URLSearchParams(cursor.params)
  returnParams.set('tab', 'map')

  return (
    <div className="flex h-screen flex-col">
      <div className="flex items-center gap-4 bg-gray-800 px-4 py-2 text-sm text-white">
        <Link to={{ pathname: `/runs/${encodeURIComponent(runId)}`, search: returnParams.toString() }} className="hover:underline">
          &larr; Back to run
        </Link>
        <span className="text-gray-400 dark:text-gray-500">Fullscreen Map — Run {runId}</span>
        <span className="ml-auto text-xs text-gray-400">Press ? for keyboard shortcuts</span>
      </div>
      {events.isError && <p role="alert">Replay events unavailable. Showing recorded frames only.</p>}
      <div className="flex-1">
        <TacticalMap
          terrain={terrain!}
          frames={frames}
          cursor={cursor}
          engagementArcs={engagementArcs}
        />
      </div>
    </div>
  )
}
