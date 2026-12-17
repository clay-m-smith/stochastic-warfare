import { apiGet } from './client'
import type {
  FramesData,
  PrivilegedFramesData,
  PrivilegedFramesParams,
  RunFramesParams,
  SideFowFramesData,
  SideFowFramesParams,
  TerrainData,
} from '../types/map'

export function fetchRunTerrain(runId: string): Promise<TerrainData> {
  return apiGet<TerrainData>(`/api/runs/${encodeURIComponent(runId)}/terrain`)
}

function isFrameSide(value: unknown): value is string {
  return typeof value === 'string' && value !== '' && value.trim() === value
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function isRenderableRow(row: unknown, viewerSide: string | null): boolean {
  return isRecord(row)
    && typeof row.id === 'string' && typeof row.type === 'string'
    && typeof row.side === 'string' && (viewerSide === null || row.side === viewerSide)
    && Number.isFinite(row.x) && Number.isFinite(row.y) && Number.isFinite(row.heading)
    && Number.isInteger(row.domain) && Number.isInteger(row.status)
    // The sidebar renders this optional label directly as a React child.
    && (row.posture === undefined || typeof row.posture === 'string')
}

function hasValidDetections(value: unknown, viewerSide: string | null): boolean {
  if (value === undefined) return true // The local filter treats missing lists as empty.
  if (!isRecord(value)) return false
  for (const side in value) {
    const ids = value[side]
    if ((viewerSide !== null && side !== viewerSide) ||
        !Array.isArray(ids) || !ids.every(id => typeof id === 'string')) return false
  }
  return true
}

/** Validate before either hashing a query key or sending a request. */
export function frameRequestError(params?: RunFramesParams): string | null {
  if (params !== undefined && (params === null || typeof params !== 'object' || Array.isArray(params))) {
    return 'Invalid frame request'
  }
  const scope: unknown = params?.scope
  const side: unknown = params?.side
  if (scope !== undefined && scope !== 'SIDE_FOW' && scope !== 'PRIVILEGED_ENGINE') {
    return 'frame request has an unknown targeting exposure scope'
  }
  if (scope === 'SIDE_FOW' && !isFrameSide(side)) {
    return 'SIDE_FOW frame requests require a non-empty trimmed side'
  }
  if (scope !== 'SIDE_FOW' && side !== undefined) {
    return 'side is valid only for SIDE_FOW frame requests'
  }
  for (const tick of [params?.start_tick, params?.end_tick]) {
    if (tick !== undefined && (!Number.isInteger(tick) || tick < 0)) {
      return 'Frame range ticks must be non-negative integers'
    }
  }
  return null
}

export function fetchRunFrames(
  runId: string,
  params: SideFowFramesParams,
): Promise<SideFowFramesData>
export function fetchRunFrames(
  runId: string,
  params: PrivilegedFramesParams,
): Promise<PrivilegedFramesData>
export function fetchRunFrames(
  runId: string,
  params?: RunFramesParams,
): Promise<FramesData>
export function fetchRunFrames(
  runId: string,
  params?: RunFramesParams,
): Promise<FramesData> {
  const error = frameRequestError(params)
  if (error !== null) throw new Error(error)
  const sp = new URLSearchParams()
  if (params?.start_tick != null) sp.set('start_tick', String(params.start_tick))
  if (params?.end_tick != null) sp.set('end_tick', String(params.end_tick))
  const rawScope = params?.scope
  const rawSide = params?.side
  if (rawScope !== undefined) sp.set('scope', rawScope)
  if (rawSide !== undefined) sp.set('side', rawSide)
  const qs = sp.toString()
  return apiGet<FramesData>(
    `/api/runs/${encodeURIComponent(runId)}/frames${qs ? `?${qs}` : ''}`,
  ).then((data) => {
    const scope = data?.scope
    const side = data?.viewer_side
    const validProjection = (scope === 'PRIVILEGED_ENGINE' && side === null)
      || (scope === 'SIDE_FOW' && isFrameSide(side))
    if (!validProjection) {
      throw new Error('Invalid frame response scope or viewer side')
    }
    if ((rawScope !== undefined && scope !== rawScope) ||
        (rawSide !== undefined && side !== rawSide)) {
      throw new Error('Frame response does not match the requested scope or side')
    }
    if (!Array.isArray(data.frames)) throw new Error('Invalid replay frame list')
    // Check the ordinary map reader's inputs in place, not the full server schema.
    for (const frame of data.frames) {
      if (frame?.scope !== scope || frame.viewer_side !== side) {
        throw new Error('Frame projection does not match the response scope or side')
      }
      if (!Number.isSafeInteger(frame.tick) || frame.tick < 0 || !Array.isArray(frame.units) ||
          !frame.units.every(row => isRenderableRow(row, side)) || !hasValidDetections(frame.detected, side)) {
        throw new Error('Invalid replay frame data')
      }
    }
    return data
  })
}
