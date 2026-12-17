import type { UseQueryResult } from '@tanstack/react-query'
import { useState, type ReactElement } from 'react'
import { ApiError } from '../../api/client'
import { useRunFrames } from '../../hooks/useMap'
import type { FramesData, MapReplayFrame } from '../../types/map'
import { EmptyState } from '../EmptyState'
import { ErrorMessage } from '../ErrorMessage'
import { LoadingSpinner } from '../LoadingSpinner'
import { ReplaySessionBoundary } from './ReplaySessionBoundary'
import { AuthorizedPositionMap } from './AuthorizedPositionMap'

function ReplayFrameError({ error, retry }: { error?: unknown; retry?: () => void }) {
  const restricted = error instanceof ApiError && (error.status === 401 || error.status === 403)
  return (
    <div role="alert">
      <ErrorMessage onRetry={retry} message={restricted ? 'Replay frames are restricted or unavailable.' : 'Unable to load replay frames.'} />
    </div>
  )
}

interface FullMapProps {
  runId: string
  children: (frames: MapReplayFrame[]) => ReactElement
}

export function FullMapFrames(props: FullMapProps) {
  return <ReplayMapAccess runId={props.runId}><OperatorMapFrames {...props} /></ReplayMapAccess>
}

/** Only the operator branch may mount run details or unscoped map dependencies. */
export function ReplayMapAccess({ runId, children }: { runId: string; children: ReactElement }) {
  // A preference, not an entitlement. Keep no frame data above the grant
  // boundary and use the preference only for this same session/replay.
  const [preference, setPreference] = useState<{ tag: string; run: string; side: string } | null>(null)
  return <ReplaySessionBoundary key={runId} runId={runId}>{session => session.role === 'operator'
    ? children : <PlayerSide runId={runId} sides={session.sides}
        choice={preference?.tag === session.tag && preference.run === runId ? preference.side : ''}
        choose={side => setPreference({ tag: session.tag, run: runId, side })} />}</ReplaySessionBoundary>
}

function PlayerSide({ runId, sides, choice, choose }: {
  runId: string; sides: string[]; choice: string; choose: (side: string) => void
}) {
  if (!sides.length) return <p role="alert">No side is granted for this replay.</p>
  const side = sides.length === 1 ? sides[0] : sides.find(s => s === choice)
  return <>
    {sides.length > 1 && <label>Granted side <select value={side ?? ''} onChange={e => choose(e.target.value)}>
      <option value="">Choose a side</option>
      {sides.map(s => <option key={s} value={s}>{s}</option>)}
    </select></label>}
    {side && <SideMapFrames key={side} runId={runId} side={side} />}
  </>
}

function SideMapFrames({ runId, side }: { runId: string; side: string }) {
  const query = useRunFrames(runId, { scope: 'SIDE_FOW', side })
  if (query.isError) return <ReplayFrameError error={query.error} retry={() => { void query.refetch() }} />
  if (!query.isSuccess) return <LoadingSpinner />
  if (query.data.scope !== 'SIDE_FOW' || query.data.viewer_side !== side) return <ReplayFrameError />
  return <AuthorizedPositionMap runId={runId} data={query.data} />
}

/** Only mount the unscoped terrain/events readers for a compatible full-map response. */
export function OperatorMapFrames({ runId, children }: FullMapProps) {
  const query: UseQueryResult<FramesData> = useRunFrames(runId, { scope: 'PRIVILEGED_ENGINE' })
  if (query.isError) return <ReplayFrameError error={query.error} />
  if (!query.isSuccess) return <LoadingSpinner />

  const data = query.data
  if (!Array.isArray(data?.frames)) return <ReplayFrameError />
  if (data.scope === 'SIDE_FOW') {
    return <EmptyState message="Map overlays are unavailable for this restricted replay." />
  }
  if (data.scope !== 'PRIVILEGED_ENGINE' || data.viewer_side !== null) return <ReplayFrameError />
  if (data.frames.length === 0) return <EmptyState message="Map data not available for this run." />
  return children(data.frames)
}
