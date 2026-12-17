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

const VALID_TRACK_STATUSES = new Set(['TENTATIVE', 'CONFIRMED', 'COASTING', 'STALE', 'LOST'])
const VALID_ID_LEVELS = new Set(['UNKNOWN', 'DETECTED', 'CLASSIFIED', 'IDENTIFIED'])
const FORBIDDEN_SIDE_FOW_KEYS = [
  'target_id',
  'target_side',
  'target_domain',
  'unit_id',
  'observer_unit_id',
  'observing_unit_id',
  'observer_track_support',
  'weapon_id',
  'weapon_source_equipment_index',
  'weapon_modeled_role',
  'ammunition_id',
  'contact_sensor_id',
  'contact_sensor_source_equipment_index',
  'contact_sensor_modeled_role',
  'sensing_sensor_id',
  'sensing_sensor_source_equipment_index',
  'sensing_sensor_modeled_role',
  'fire_control_sensor_id',
  'fire_control_sensor_source_equipment_index',
  'fire_control_sensor_modeled_role',
  'source_equipment_index',
  'covariance',
] as const

function hasForbiddenSideKey(record: Record<string, unknown>): boolean {
  return FORBIDDEN_SIDE_FOW_KEYS.some((key) => key in record)
}

function isOptionalStringOrNull(value: unknown): boolean {
  return value === null || typeof value === 'string'
}

function hasValidEmptyArrayOrAbsent(value: unknown): boolean {
  return value === undefined || (Array.isArray(value) && value.length === 0)
}

function parseValidSideTracks(value: unknown, viewerSide: string): Set<string> | null {
  if (value === undefined) return new Set()
  if (!Array.isArray(value)) return null
  const trackIds = new Set<string>()
  for (const row of value) {
    if (!isRecord(row) || hasForbiddenSideKey(row)) return null
    if (
      typeof row.track_id !== 'string' || !row.track_id.trim()
      || row.reporting_side !== viewerSide
      || !Number.isFinite(row.easting_m) || !Number.isFinite(row.northing_m)
      || !Number.isFinite(row.velocity_east_mps) || !Number.isFinite(row.velocity_north_mps)
      || !Number.isFinite(row.position_uncertainty_m) || (row.position_uncertainty_m as number) < 0
      || !Number.isFinite(row.confidence)
      || !Number.isFinite(row.first_detected_time_s) || !Number.isFinite(row.last_sensor_contact_time_s)
      || typeof row.status !== 'string' || !VALID_TRACK_STATUSES.has(row.status)
      || typeof row.identification_level !== 'string' || !VALID_ID_LEVELS.has(row.identification_level)
      || !isOptionalStringOrNull(row.domain_estimate)
      || !isOptionalStringOrNull(row.type_estimate)
      || !isOptionalStringOrNull(row.specific_estimate)
      || trackIds.has(row.track_id)
    ) {
      return null
    }
    trackIds.add(row.track_id)
  }
  return trackIds
}

function hasValidSideTargeting(
  value: unknown,
  viewerSide: string,
  trackIds: Set<string>,
): boolean {
  if (value === undefined) return true
  if (!Array.isArray(value)) return false
  for (const row of value) {
    if (!isRecord(row) || hasForbiddenSideKey(row)) return false
    if (
      row.viewer_side !== viewerSide
      || typeof row.shooter_id !== 'string' || !row.shooter_id
      || typeof row.battle_id !== 'string'
      || typeof row.disposition !== 'string'
      || typeof row.contact_source !== 'string'
      || !Number.isSafeInteger(row.engine_tick)
      || !Number.isFinite(row.authorized_standoff_m)
      || typeof row.hold_authorized !== 'boolean'
      || typeof row.engagement_solution_valid !== 'boolean'
      || (row.target_track_id !== null
        && (typeof row.target_track_id !== 'string' || !trackIds.has(row.target_track_id)))
    ) {
      return false
    }
  }
  return true
}

function hasValidSideTargetingOutcomes(
  value: unknown,
  viewerSide: string,
  trackIds: Set<string>,
): boolean {
  if (value === undefined) return true
  if (!Array.isArray(value)) return false
  for (const row of value) {
    if (!isRecord(row) || hasForbiddenSideKey(row)) return false
    if (
      row.viewer_side !== viewerSide
      || typeof row.shooter_id !== 'string' || !row.shooter_id
      || typeof row.battle_id !== 'string'
      || typeof row.disposition !== 'string'
      || !Number.isSafeInteger(row.engine_tick)
      || typeof row.revalidation_passed !== 'boolean'
      || typeof row.target_track_id !== 'string'
      || !trackIds.has(row.target_track_id)
    ) {
      return false
    }
  }
  return true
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
    // Check the ordinary map reader's inputs and strict scope isolation in place.
    for (const frame of data.frames) {
      if (frame?.scope !== scope || frame.viewer_side !== side) {
        throw new Error('Frame projection does not match the response scope or side')
      }
      if (!Number.isSafeInteger(frame.tick) || frame.tick < 0 || !Array.isArray(frame.units) ||
          !frame.units.every(row => isRenderableRow(row, side)) || !hasValidDetections(frame.detected, side)) {
        throw new Error('Invalid replay frame data')
      }
      if (scope === 'SIDE_FOW' && side !== null) {
        if (!hasValidEmptyArrayOrAbsent(frame.targeting) || !hasValidEmptyArrayOrAbsent(frame.targeting_outcomes)) {
          throw new Error('SIDE_FOW frame cannot carry privileged targeting evidence')
        }
        const trackIds = parseValidSideTracks(frame.tracks, side)
        if (
          trackIds === null
          || !hasValidSideTargeting(frame.side_targeting, side, trackIds)
          || !hasValidSideTargetingOutcomes(frame.side_targeting_outcomes, side, trackIds)
        ) {
          throw new Error('Invalid SIDE_FOW track or targeting projection')
        }
      } else if (
        !hasValidEmptyArrayOrAbsent(frame.tracks)
        || !hasValidEmptyArrayOrAbsent(frame.side_targeting)
        || !hasValidEmptyArrayOrAbsent(frame.side_targeting_outcomes)
      ) {
        throw new Error('PRIVILEGED_ENGINE frame cannot carry SIDE_FOW fields')
      }
    }
    return data
  })
}
