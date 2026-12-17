import { useQuery, type UseQueryResult } from '@tanstack/react-query'
import { fetchRunTerrain, fetchRunFrames, frameRequestError } from '../api/map'
import type {
  FramesData,
  PrivilegedFramesData,
  PrivilegedFramesParams,
  RunFramesParams,
  SideFowFramesData,
  SideFowFramesParams,
  TerrainData,
} from '../types/map'

export function useRunTerrain(runId: string) {
  return useQuery<TerrainData>({
    queryKey: ['runs', runId, 'terrain'],
    queryFn: () => fetchRunTerrain(runId),
    enabled: !!runId,
    staleTime: Infinity,
  })
}

export function useRunFrames(
  runId: string,
  params: SideFowFramesParams,
): UseQueryResult<SideFowFramesData>
export function useRunFrames(
  runId: string,
  params: PrivilegedFramesParams,
): UseQueryResult<PrivilegedFramesData>
export function useRunFrames(
  runId: string,
  params?: RunFramesParams,
): UseQueryResult<FramesData>
export function useRunFrames(runId: string, params?: RunFramesParams) {
  // Cache request intent, not a guessed response scope. This key does not
  // signal identity changes or grant revocation; that needs a session boundary.
  const error = frameRequestError(params)
  return useQuery<FramesData>({
    queryKey: error !== null ? ['runs', runId, 'frames-invalid', error] : [
      'runs',
      runId,
      'frames',
      params?.scope ?? null,
      params?.side ?? null,
      params?.start_tick ?? null,
      params?.end_tick ?? null,
    ],
    queryFn: () => {
      if (error !== null) throw new Error(error)
      return fetchRunFrames(runId, params)
    },
    enabled: !!runId,
    staleTime: Infinity,
  })
}
