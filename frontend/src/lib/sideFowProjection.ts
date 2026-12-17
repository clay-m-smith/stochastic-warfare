import type {
  MapUnitFrame,
  SideFowEngagementRevalidationOutcome,
  SideFowPublicTrack,
  SideFowReplayFrame,
  SideFowTargetingDecision,
  TargetingDisposition,
  TerrainData,
  ViewportTransform,
} from '../types/map'
import { worldToScreen } from './terrain'
import { isDestroyedStatus } from './unitRendering'

const TRACK_SIZE = 7

export interface SideUnitTrail {
  unitId: string
  side: string
  points: { x: number; y: number }[]
}

export interface SideTrackTrail {
  trackId: string
  points: { x: number; y: number }[]
}

export interface SideMovementTrails {
  unitTrails: SideUnitTrail[]
  trackTrails: SideTrackTrail[]
}

export interface SideEngagementArc {
  tick: number
  shooterId: string
  targetTrackId: string
  attackerX: number
  attackerY: number
  targetX: number
  targetY: number
  revalidated: boolean
  passed: boolean
  disposition: TargetingDisposition
}

/**
 * Derive map viewport extent strictly from the authorized side's own units
 * and opaque public tracks. Never reads unscoped terrain or opposing rosters.
 */
export function deriveAuthorizedExtent(
  frames: readonly SideFowReplayFrame[],
  viewerSide: string,
): [number, number, number, number] {
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity

  for (const frame of frames) {
    for (const unit of frame.units) {
      if (unit.side !== viewerSide) continue
      minX = Math.min(minX, unit.x)
      minY = Math.min(minY, unit.y)
      maxX = Math.max(maxX, unit.x)
      maxY = Math.max(maxY, unit.y)
    }
    for (const track of frame.tracks ?? []) {
      if (track.reporting_side !== viewerSide) continue
      minX = Math.min(minX, track.easting_m)
      minY = Math.min(minY, track.northing_m)
      maxX = Math.max(maxX, track.easting_m)
      maxY = Math.max(maxY, track.northing_m)
    }
  }

  if (!Number.isFinite(minX)) {
    return [0, 0, 1000, 1000]
  }

  const span = Math.max(maxX - minX, maxY - minY, 200)
  const pad = span * 0.1
  return [minX - pad, minY - pad, maxX + pad, maxY + pad]
}

/** Build a neutral, extent-only terrain shell derived purely from authorized frames. */
export function buildAuthorizedTerrain(
  frames: readonly SideFowReplayFrame[],
  viewerSide: string,
): TerrainData {
  const extent = deriveAuthorizedExtent(frames, viewerSide)
  return {
    width_cells: 0,
    height_cells: 0,
    cell_size: 100,
    origin_easting: extent[0],
    origin_northing: extent[1],
    land_cover: [],
    objectives: [],
    extent,
  }
}

/** Project visible own units strictly within viewerSide. */
export function projectVisibleSideUnits(
  frame: SideFowReplayFrame | null,
  viewerSide: string,
  showDestroyed: boolean,
): MapUnitFrame[] {
  if (!frame) return []
  return frame.units.filter(
    (unit) => unit.side === viewerSide && (showDestroyed || !isDestroyedStatus(unit.status)),
  )
}

/** Project visible opaque public tracks strictly owned by viewerSide. */
export function projectVisibleSideTracks(
  frame: SideFowReplayFrame | null,
  viewerSide: string,
): SideFowPublicTrack[] {
  if (!frame) return []
  return (frame.tracks ?? []).filter((track) => track.reporting_side === viewerSide)
}

/** Project authorized side targeting decisions strictly owned by viewerSide. */
export function projectSideTargetingDecisions(
  frame: SideFowReplayFrame | null,
  viewerSide: string,
): SideFowTargetingDecision[] {
  if (!frame) return []
  const trackIds = new Set(projectVisibleSideTracks(frame, viewerSide).map((t) => t.track_id))
  return (frame.side_targeting ?? []).filter(
    (decision) =>
      decision.viewer_side === viewerSide &&
      (decision.target_track_id === null || trackIds.has(decision.target_track_id)),
  )
}

/** Project authorized side engagement revalidation outcomes strictly owned by viewerSide. */
export function projectSideTargetingOutcomes(
  frame: SideFowReplayFrame | null,
  viewerSide: string,
): SideFowEngagementRevalidationOutcome[] {
  if (!frame) return []
  const trackIds = new Set(projectVisibleSideTracks(frame, viewerSide).map((t) => t.track_id))
  return (frame.side_targeting_outcomes ?? []).filter(
    (outcome) =>
      outcome.viewer_side === viewerSide && trackIds.has(outcome.target_track_id),
  )
}

/**
 * Build strictly causal movement trails over up to `maxHistory` prior frames
 * for currently visible own units and currently visible opaque tracks only.
 */
export function buildSideMovementTrails(
  frames: readonly SideFowReplayFrame[],
  currentFrameIndex: number,
  viewerSide: string,
  showDestroyed: boolean,
  maxHistory = 20,
): SideMovementTrails {
  const current = frames[currentFrameIndex] ?? null
  if (!current || currentFrameIndex <= 0) {
    return { unitTrails: [], trackTrails: [] }
  }

  const visibleUnitIds = new Set(
    projectVisibleSideUnits(current, viewerSide, showDestroyed).map((u) => u.id),
  )
  const visibleTrackIds = new Set(
    projectVisibleSideTracks(current, viewerSide).map((t) => t.track_id),
  )

  const startIdx = Math.max(0, currentFrameIndex - Math.min(currentFrameIndex, maxHistory))
  const unitPoints = new Map<string, { x: number; y: number }[]>()
  const trackPoints = new Map<string, { x: number; y: number }[]>()

  for (let i = startIdx; i <= currentFrameIndex; i++) {
    const frame = frames[i]
    if (!frame) continue
    for (const unit of projectVisibleSideUnits(frame, viewerSide, showDestroyed)) {
      if (!visibleUnitIds.has(unit.id)) continue
      const pts = unitPoints.get(unit.id) ?? []
      pts.push({ x: unit.x, y: unit.y })
      unitPoints.set(unit.id, pts)
    }
    for (const track of projectVisibleSideTracks(frame, viewerSide)) {
      if (!visibleTrackIds.has(track.track_id)) continue
      const pts = trackPoints.get(track.track_id) ?? []
      pts.push({ x: track.easting_m, y: track.northing_m })
      trackPoints.set(track.track_id, pts)
    }
  }

  const unitTrails: SideUnitTrail[] = []
  for (const [unitId, points] of unitPoints) {
    if (points.length >= 2) {
      unitTrails.push({ unitId, side: viewerSide, points })
    }
  }

  const trackTrails: SideTrackTrail[] = []
  for (const [trackId, points] of trackPoints) {
    if (points.length >= 2) {
      trackTrails.push({ trackId, points })
    }
  }

  return { unitTrails, trackTrails }
}

/**
 * Build strictly causal side-authorized engagement/targeting arcs exclusively
 * from `side_targeting_outcomes` and `side_targeting` joined to visible own
 * shooters and visible opaque tracks. Never consumes unscoped `/events`.
 */
export function buildSideEngagementArcs(
  frames: readonly SideFowReplayFrame[],
  currentFrameIndex: number,
  viewerSide: string,
  showDestroyed: boolean,
  fadeWindow = 10,
): SideEngagementArc[] {
  const current = frames[currentFrameIndex] ?? null
  if (!current) return []
  const currentTick = current.tick
  const arcs: SideEngagementArc[] = []

  for (let i = 0; i <= currentFrameIndex; i++) {
    const frame = frames[i]
    if (!frame) continue
    if (frame.tick > currentTick || currentTick - frame.tick > fadeWindow) continue

    const unitsById = new Map<string, MapUnitFrame>()
    for (const unit of projectVisibleSideUnits(frame, viewerSide, showDestroyed)) {
      unitsById.set(unit.id, unit)
    }
    const tracksById = new Map<string, SideFowPublicTrack>()
    for (const track of projectVisibleSideTracks(frame, viewerSide)) {
      tracksById.set(track.track_id, track)
    }

    const coveredShooters = new Set<string>()
    for (const outcome of projectSideTargetingOutcomes(frame, viewerSide)) {
      const shooter = unitsById.get(outcome.shooter_id)
      const track = tracksById.get(outcome.target_track_id)
      if (!shooter || !track) continue
      const key = `${outcome.engine_tick}:${outcome.battle_id}:${outcome.shooter_id}`
      coveredShooters.add(key)
      arcs.push({
        tick: frame.tick,
        shooterId: shooter.id,
        targetTrackId: track.track_id,
        attackerX: shooter.x,
        attackerY: shooter.y,
        targetX: track.easting_m,
        targetY: track.northing_m,
        revalidated: true,
        passed: outcome.revalidation_passed,
        disposition: outcome.disposition,
      })
    }

    for (const decision of projectSideTargetingDecisions(frame, viewerSide)) {
      if (decision.target_track_id === null) continue
      if (!decision.engagement_solution_valid && !decision.hold_authorized) continue
      const key = `${decision.engine_tick}:${decision.battle_id}:${decision.shooter_id}`
      if (coveredShooters.has(key)) continue
      const shooter = unitsById.get(decision.shooter_id)
      const track = tracksById.get(decision.target_track_id)
      if (!shooter || !track) continue
      arcs.push({
        tick: frame.tick,
        shooterId: shooter.id,
        targetTrackId: track.track_id,
        attackerX: shooter.x,
        attackerY: shooter.y,
        targetX: track.easting_m,
        targetY: track.northing_m,
        revalidated: false,
        passed: decision.engagement_solution_valid,
        disposition: decision.disposition,
      })
    }
  }

  return arcs
}

/** Hit-test an opaque public track marker on screen. */
export function hitTestSideTrack(
  screenX: number,
  screenY: number,
  track: SideFowPublicTrack,
  transform: ViewportTransform,
  canvasHeight: number,
  hitRadius = 12,
): boolean {
  const { sx, sy } = worldToScreen(track.easting_m, track.northing_m, transform, canvasHeight)
  const dx = screenX - sx
  const dy = screenY - sy
  return dx * dx + dy * dy <= hitRadius * hitRadius
}

/** Draw one opaque SIDE_FOW contact marker and its uncertainty radius. */
export function drawSideTrack(
  ctx2d: CanvasRenderingContext2D,
  track: SideFowPublicTrack,
  transform: ViewportTransform,
  canvasHeight: number,
  isSelected: boolean,
  showLabel: boolean,
): void {
  const { sx, sy } = worldToScreen(track.easting_m, track.northing_m, transform, canvasHeight)
  const faded = track.status === 'STALE' || track.status === 'LOST'
  const tentative = track.status === 'TENTATIVE' || track.status === 'COASTING'

  ctx2d.save()

  if (track.position_uncertainty_m > 0) {
    const uncertaintyPx = track.position_uncertainty_m * transform.scale
    if (uncertaintyPx >= 2) {
      ctx2d.beginPath()
      ctx2d.arc(sx, sy, uncertaintyPx, 0, Math.PI * 2)
      ctx2d.strokeStyle = '#D97706'
      ctx2d.lineWidth = 1
      ctx2d.globalAlpha = faded ? 0.15 : 0.3
      ctx2d.setLineDash([4, 4])
      ctx2d.stroke()
      ctx2d.setLineDash([])
    }
  }

  ctx2d.globalAlpha = faded ? 0.45 : tentative ? 0.75 : 1.0
  ctx2d.fillStyle = '#F59E0B'
  ctx2d.strokeStyle = isSelected ? '#FFD700' : '#78350F'
  ctx2d.lineWidth = isSelected ? 2 : 1.5

  ctx2d.beginPath()
  ctx2d.moveTo(sx, sy - TRACK_SIZE)
  ctx2d.lineTo(sx + TRACK_SIZE, sy)
  ctx2d.lineTo(sx, sy + TRACK_SIZE)
  ctx2d.lineTo(sx - TRACK_SIZE, sy)
  ctx2d.closePath()
  ctx2d.fill()
  ctx2d.stroke()

  if (showLabel) {
    ctx2d.globalAlpha = 1.0
    ctx2d.fillStyle = '#78350F'
    ctx2d.font = '10px monospace'
    ctx2d.textAlign = 'center'
    const label = track.type_estimate
      ? `${track.track_id} (${track.type_estimate})`
      : track.track_id
    ctx2d.fillText(label, sx, sy - TRACK_SIZE - 3)
  }

  ctx2d.restore()
}
