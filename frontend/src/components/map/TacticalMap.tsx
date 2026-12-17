import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { MapReplayFrame, TerrainData, EngagementArc } from '../../types/map'
import { useViewportControls } from './useViewportControls'
import { LAND_COVER_COLORS, worldToScreen, screenToWorld, getVisibleCellRange, applyElevationShading } from '../../lib/terrain'
import {
  drawUnit,
  hitTestUnit,
  isDestroyedStatus,
  type OverlayOptions,
} from '../../lib/unitRendering'
import { getSideColor, initSidesForScenario } from '../../lib/sideColors'
import { MapControls } from './MapControls'
import { MapLegend } from './MapLegend'
import { PlaybackControls } from './PlaybackControls'
import { UnitDetailSidebar } from './UnitDetailSidebar'
import { KeyboardShortcutHelp } from '../KeyboardShortcutHelp'
import { usePlayback } from '../../hooks/usePlayback'
import type { ReplayCursor } from '../../hooks/useReplayCursor'
import { useKeyboardShortcuts, type ShortcutConfig } from '../../hooks/useKeyboardShortcuts'

interface TacticalMapProps {
  terrain: TerrainData
  frames: MapReplayFrame[]
  engagementArcs?: EngagementArc[]
  cursor?: ReplayCursor
  durationS?: number
  ticksExecuted?: number
}

export function TacticalMap({ terrain, frames, engagementArcs = [], cursor, durationS, ticksExecuted }: TacticalMapProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const terrainCanvasRef = useRef<HTMLCanvasElement | null>(null)
  const containerRef = useRef<HTMLDivElement | null>(null)
  const [canvasSize, setCanvasSize] = useState({ width: 800, height: 600 })
  const [mouseWorld, setMouseWorld] = useState<{ x: number; y: number } | null>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [showLabels, setShowLabels] = useState(false)
  const [showDestroyed, setShowDestroyed] = useState(true)
  const [showEngagements, setShowEngagements] = useState(true)
  const [showTrails, setShowTrails] = useState(false)
  const [showSensors, setShowSensors] = useState(false)
  const [showFow, setShowFow] = useState(false)
  const [fowSide, setFowSide] = useState('')
  const [showMorale, setShowMorale] = useState(false)
  const [showHealth, setShowHealth] = useState(true)
  const [showPosture, setShowPosture] = useState(false)
  const [showSuppression, setShowSuppression] = useState(true)
  const [showLogistics, setShowLogistics] = useState(false)
  const [showShortcuts, setShowShortcuts] = useState(false)
  const lastTerrainDrawRef = useRef<string>('')

  const {
    transform,
    onWheel,
    onMouseDown,
    onMouseMove: viewportMouseMove,
    onMouseUp,
    fitToExtent,
  } = useViewportControls()

  const {
    currentFrame,
    isFrameCurrent,
    isPlaying,
    speed,
    play,
    pause,
    stepForward,
    stepBackward,
    seekTo,
    setSpeed,
    speedOptions,
  } = usePlayback(frames, cursor, showFow)

  const currentFrameData = frames[currentFrame] ?? null
  const visibleUnits = useMemo(() => {
    const units = currentFrameData?.units ?? []
    if (showDestroyed && !showFow) return units
    const detected = showFow ? new Set(currentFrameData?.detected?.[fowSide] ?? []) : null
    return units.filter(unit =>
      (showDestroyed || !isDestroyedStatus(unit.status)) &&
      (!detected || unit.side === fowSide || detected.has(unit.id)),
    )
  }, [currentFrameData, showDestroyed, showFow, fowSide])
  const selectedUnit = selectedId === null ? null : visibleUnits.find(unit => unit.id === selectedId) ?? null
  useEffect(() => {
    // A withdrawn selection must not reopen when the record becomes visible again.
    if (selectedId !== null && !selectedUnit && isFrameCurrent(currentFrame)) setSelectedId(null)
  }, [currentFrame, isFrameCurrent, selectedId, selectedUnit])

  // Determine all sides present in unit data (for legend)
  const allSides = useMemo(() => {
    const sidesSet = new Set<string>()
    for (const frame of frames) {
      for (const unit of frame.units) {
        sidesSet.add(unit.side)
      }
    }
    return Array.from(sidesSet).sort()
  }, [frames])

  // Determine visible sides for the legend (under FOW, never disclose undetected sides)
  const legendSides = useMemo(() => {
    if (!showFow) return allSides
    const visible = new Set<string>()
    if (fowSide) visible.add(fowSide)
    for (const unit of visibleUnits) {
      visible.add(unit.side)
    }
    return Array.from(visible).sort()
  }, [showFow, allSides, fowSide, visibleUnits])

  // Clear selection whenever the FOW viewer side changes to prevent cross-side carryover
  const handleChangeFowSide = useCallback((nextSide: string) => {
    setFowSide(nextSide)
    setSelectedId(null)
  }, [])

  // Initialize side colors when sides change (prevents collisions + resets between scenarios)
  useEffect(() => {
    if (allSides.length > 0) {
      initSidesForScenario(allSides)
    }
  }, [allSides])

  // Determine available sides for FOW (from detection data)
  const availableSides = useMemo(() => {
    const sidesSet = new Set<string>()
    for (const frame of frames) {
      if (frame.detected) {
        for (const side of Object.keys(frame.detected)) {
          sidesSet.add(side)
        }
      }
    }
    return Array.from(sidesSet).sort()
  }, [frames])

  const fowAvailable = availableSides.length > 0

  // Auto-select first side when FOW becomes available
  useEffect(() => {
    if (fowAvailable && !fowSide && availableSides.length > 0) {
      setFowSide(availableSides[0]!)
    }
  }, [fowAvailable, fowSide, availableSides])

  // Memoize overlay options
  const overlays = useMemo<OverlayOptions>(() => ({
    showMorale, showHealth, showPosture, showSuppression, showLogistics,
  }), [showMorale, showHealth, showPosture, showSuppression, showLogistics])

  // Memoize elevation min/max
  const elevRange = useMemo(() => {
    const elev = terrain.elevation
    if (!elev || elev.length === 0) return { min: 0, max: 0 }
    let min = Infinity
    let max = -Infinity
    for (const row of elev) {
      for (const v of row) {
        if (v < min) min = v
        if (v > max) max = v
      }
    }
    return { min, max }
  }, [terrain.elevation])

  // Keyboard shortcuts for playback
  const mapShortcuts: ShortcutConfig[] = useMemo(
    () => [
      { key: ' ', action: () => (isPlaying ? pause() : play()), description: 'Play / Pause' },
      { key: 'ArrowRight', action: stepForward, description: 'Step Forward' },
      { key: 'ArrowLeft', action: stepBackward, description: 'Step Backward' },
      { key: '1', action: () => setSpeed(1), description: 'Speed 1x' },
      { key: '2', action: () => setSpeed(2), description: 'Speed 2x' },
      { key: '3', action: () => setSpeed(5), description: 'Speed 5x' },
      { key: '4', action: () => setSpeed(10), description: 'Speed 10x' },
      { key: '?', action: () => setShowShortcuts((v) => !v), description: 'Show / Hide Keyboard Shortcuts' },
    ],
    [isPlaying, pause, play, stepForward, stepBackward, setSpeed],
  )
  useKeyboardShortcuts(mapShortcuts)

  // ResizeObserver for responsive canvas
  useEffect(() => {
    const container = containerRef.current
    if (!container) return
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect
        if (width > 0 && height > 0) {
          setCanvasSize({ width: Math.floor(width), height: Math.floor(height) })
        }
      }
    })
    observer.observe(container)
    return () => observer.disconnect()
  }, [])

  // Auto-fit on first load
  const hasFitted = useRef(false)
  useEffect(() => {
    if (!hasFitted.current && terrain.extent.length >= 4 && canvasSize.width > 0) {
      fitToExtent(terrain.extent, canvasSize.width, canvasSize.height)
      hasFitted.current = true
    }
  }, [terrain.extent, canvasSize, fitToExtent])

  // Render terrain to off-screen canvas (only when zoom/pan changes)
  useEffect(() => {
    const key = `${transform.offsetX},${transform.offsetY},${transform.scale},${canvasSize.width},${canvasSize.height}`
    if (key === lastTerrainDrawRef.current) return
    lastTerrainDrawRef.current = key

    if (!terrainCanvasRef.current) {
      terrainCanvasRef.current = document.createElement('canvas')
    }
    const tc = terrainCanvasRef.current
    tc.width = canvasSize.width
    tc.height = canvasSize.height
    const tctx = tc.getContext('2d')
    if (!tctx) return

    tctx.clearRect(0, 0, tc.width, tc.height)

    if (terrain.land_cover.length > 0) {
      const { minRow, maxRow, minCol, maxCol } = getVisibleCellRange(
        transform, canvasSize.width, canvasSize.height, terrain,
      )
      const cs = terrain.cell_size
      const ox = terrain.origin_easting
      const oy = terrain.origin_northing
      const hasElev = terrain.elevation && terrain.elevation.length > 0 && elevRange.max > elevRange.min

      for (let row = minRow; row <= maxRow; row++) {
        for (let col = minCol; col <= maxCol; col++) {
          const code = terrain.land_cover[row]?.[col] ?? 0
          const wx = ox + col * cs
          const wy = oy + row * cs
          const tl = worldToScreen(wx, wy + cs, transform, canvasSize.height)
          const br = worldToScreen(wx + cs, wy, transform, canvasSize.height)
          let color = LAND_COVER_COLORS[code] ?? '#F5DEB3'
          if (hasElev) {
            const elev = terrain.elevation![row]?.[col] ?? 0
            color = applyElevationShading(color, elev, elevRange.min, elevRange.max)
          }
          tctx.fillStyle = color
          tctx.fillRect(tl.sx, tl.sy, br.sx - tl.sx, br.sy - tl.sy)
        }
      }
    } else {
      // No terrain data — fill with neutral background
      tctx.fillStyle = '#E8E0D0'
      tctx.fillRect(0, 0, tc.width, tc.height)
    }
  }, [transform, canvasSize, terrain, elevRange])

  // Main render loop
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx2d = canvas.getContext('2d')
    if (!ctx2d) return

    ctx2d.clearRect(0, 0, canvas.width, canvas.height)

    // Blit terrain
    if (terrainCanvasRef.current) {
      ctx2d.drawImage(terrainCanvasRef.current, 0, 0)
    }

    // Draw objectives
    for (const obj of terrain.objectives) {
      const { sx, sy } = worldToScreen(obj.x, obj.y, transform, canvasSize.height)
      const radius = obj.radius * transform.scale
      ctx2d.beginPath()
      ctx2d.arc(sx, sy, radius, 0, Math.PI * 2)
      ctx2d.strokeStyle = '#FFD700'
      ctx2d.lineWidth = 2
      ctx2d.setLineDash([4, 4])
      ctx2d.stroke()
      ctx2d.setLineDash([])
    }

    // Draw movement trails strictly for currently visible units
    if (showTrails && !showFow && currentFrame > 0) {
      const visibleUnitIds = new Set(visibleUnits.map((u) => u.id))
      const trailLength = Math.min(currentFrame, 20)
      const startIdx = currentFrame - trailLength
      const unitTrails = new Map<string, { x: number; y: number }[]>()

      for (let i = startIdx; i <= currentFrame; i++) {
        const frame = frames[i]
        if (!frame) continue
        for (const u of frame.units) {
          if (!visibleUnitIds.has(u.id)) continue
          if (!showDestroyed && isDestroyedStatus(u.status)) continue
          const trail = unitTrails.get(u.id) ?? []
          trail.push({ x: u.x, y: u.y })
          unitTrails.set(u.id, trail)
        }
      }

      for (const [unitId, trail] of unitTrails) {
        if (trail.length < 2) continue
        const lastUnit = currentFrameData?.units.find((u) => u.id === unitId)
        const color = lastUnit ? getSideColor(lastUnit.side) : '#999'
        ctx2d.strokeStyle = color
        ctx2d.lineWidth = 1
        ctx2d.globalAlpha = 0.4
        ctx2d.beginPath()
        const start = worldToScreen(trail[0]!.x, trail[0]!.y, transform, canvasSize.height)
        ctx2d.moveTo(start.sx, start.sy)
        for (let j = 1; j < trail.length; j++) {
          const pt = worldToScreen(trail[j]!.x, trail[j]!.y, transform, canvasSize.height)
          ctx2d.lineTo(pt.sx, pt.sy)
        }
        ctx2d.stroke()
        ctx2d.globalAlpha = 1.0
      }
    }

    // Draw engagement arcs with causal fade (never render future ticks)
    if (showEngagements && !showFow && currentFrameData) {
      const tick = currentFrameData.tick
      const fadeWindow = 10
      const visibleArcs = engagementArcs.filter(
        (a) => a.tick <= tick && tick - a.tick < fadeWindow,
      )
      for (const arc of visibleArcs) {
        const opacity = 1 - (tick - arc.tick) / fadeWindow
        ctx2d.globalAlpha = opacity
        const from = worldToScreen(arc.attackerX, arc.attackerY, transform, canvasSize.height)
        const to = worldToScreen(arc.targetX, arc.targetY, transform, canvasSize.height)
        ctx2d.beginPath()
        ctx2d.moveTo(from.sx, from.sy)
        ctx2d.lineTo(to.sx, to.sy)
        ctx2d.strokeStyle = arc.hit ? '#FF4444' : '#FFAA00'
        ctx2d.lineWidth = arc.hit ? 2 : 1
        ctx2d.setLineDash(arc.hit ? [] : [3, 3])
        ctx2d.stroke()
        ctx2d.setLineDash([])
        ctx2d.globalAlpha = 1.0
      }
    }

    for (const unit of visibleUnits) {
      const isSelected = selectedUnit?.id === unit.id
      drawUnit(ctx2d, unit, transform, canvasSize.height, isSelected, showLabels, overlays)
    }

    // Draw sensor range circle for selected unit (never disclose enemy sensor range under FOW)
    if (
      showSensors
      && selectedUnit
      && (!showFow || selectedUnit.side === fowSide)
      && (selectedUnit.sensor_range ?? 0) > 0
    ) {
      const { sx, sy } = worldToScreen(selectedUnit.x, selectedUnit.y, transform, canvasSize.height)
      const radius = selectedUnit.sensor_range! * transform.scale
      ctx2d.beginPath()
      ctx2d.arc(sx, sy, radius, 0, Math.PI * 2)
      ctx2d.strokeStyle = getSideColor(selectedUnit.side)
      ctx2d.lineWidth = 1
      ctx2d.globalAlpha = 0.3
      ctx2d.setLineDash([5, 5])
      ctx2d.stroke()
      ctx2d.setLineDash([])
      ctx2d.globalAlpha = 1.0
    }
  }, [
    currentFrame, currentFrameData, transform, canvasSize,
    showLabels, showDestroyed, showEngagements, showTrails, showFow, fowSide,
    showSensors, visibleUnits, selectedUnit, overlays,
    terrain.objectives, frames, engagementArcs,
  ])

  // Click handler for unit selection
  const handleCanvasClick = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      const rect = e.currentTarget.getBoundingClientRect()
      const sx = e.clientX - rect.left
      const sy = e.clientY - rect.top

      for (const unit of visibleUnits) {
        if (hitTestUnit(sx, sy, unit, transform, canvasSize.height)) {
          setSelectedId(unit.id)
          return
        }
      }
      setSelectedId(null)
    },
    [visibleUnits, transform, canvasSize.height],
  )

  // Track mouse world position
  const handleMouseMove = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      viewportMouseMove(e)
      const rect = e.currentTarget.getBoundingClientRect()
      const sx = e.clientX - rect.left
      const sy = e.clientY - rect.top
      const w = screenToWorld(sx, sy, transform, canvasSize.height)
      setMouseWorld({ x: w.wx, y: w.wy })
    },
    [viewportMouseMove, transform, canvasSize.height],
  )

  const handleZoomToFit = useCallback(() => {
    if (terrain.extent.length >= 4) {
      fitToExtent(terrain.extent, canvasSize.width, canvasSize.height)
    }
  }, [terrain.extent, canvasSize, fitToExtent])

  return (
    <div className="flex h-full flex-col gap-2">
      <MapControls
        showLabels={showLabels}
        onToggleLabels={() => setShowLabels((v) => !v)}
        showDestroyed={showDestroyed}
        onToggleDestroyed={() => setShowDestroyed((v) => !v)}
        showEngagements={showEngagements}
        onToggleEngagements={() => setShowEngagements((v) => !v)}
        showTrails={showTrails}
        onToggleTrails={() => setShowTrails((v) => !v)}
        showSensors={showSensors}
        onToggleSensors={() => setShowSensors((v) => !v)}
        showFow={showFow}
        onToggleFow={() => setShowFow((v) => !v)}
        fowSide={fowSide}
        onChangeFowSide={handleChangeFowSide}
        availableSides={availableSides}
        fowAvailable={fowAvailable}
        onZoomToFit={handleZoomToFit}
        onShowShortcuts={() => setShowShortcuts(true)}
        mouseWorldX={mouseWorld?.x ?? null}
        mouseWorldY={mouseWorld?.y ?? null}
        showMorale={showMorale}
        onToggleMorale={() => setShowMorale((v) => !v)}
        showHealth={showHealth}
        onToggleHealth={() => setShowHealth((v) => !v)}
        showPosture={showPosture}
        onTogglePosture={() => setShowPosture((v) => !v)}
        showSuppression={showSuppression}
        onToggleSuppression={() => setShowSuppression((v) => !v)}
        showLogistics={showLogistics}
        onToggleLogistics={() => setShowLogistics((v) => !v)}
      />

      <div className="relative flex-1" ref={containerRef}>
        <canvas
          ref={canvasRef}
          width={canvasSize.width}
          height={canvasSize.height}
          className="absolute inset-0 cursor-crosshair"
          onWheel={onWheel}
          onMouseDown={onMouseDown}
          onMouseMove={handleMouseMove}
          onMouseUp={onMouseUp}
          onMouseLeave={onMouseUp}
          onClick={handleCanvasClick}
          role="application"
          aria-label="Tactical map"
          aria-describedby="tactical-map-summary"
          tabIndex={0}
        />
        <div id="tactical-map-summary" className="sr-only" aria-live="polite">
          {currentFrameData
            ? `Frame ${currentFrame + 1} of ${frames.length}. ${
                visibleUnits.filter(u => u.status === 0).length
              } active units.`
            : 'No frame data available.'}
        </div>
        {/* Legend overlay */}
        <div className="pointer-events-none absolute bottom-2 left-2">
          <div className="pointer-events-auto">
            <MapLegend sides={legendSides} overlays={overlays} />
          </div>
        </div>
        {/* Unit detail sidebar */}
        {selectedUnit && (
          <div className="absolute right-2 top-2">
            <UnitDetailSidebar unit={selectedUnit} onClose={() => setSelectedId(null)} />
          </div>
        )}
      </div>

      <PlaybackControls
        currentFrame={currentFrame}
        totalFrames={frames.length}
        isPlaying={isPlaying}
        speed={speed}
        currentTick={currentFrameData?.tick ?? null}
        durationS={durationS}
        ticksExecuted={ticksExecuted}
        onPlay={play}
        onPause={pause}
        onStepForward={stepForward}
        onStepBackward={stepBackward}
        onSeek={seekTo}
        onSetSpeed={setSpeed}
        speedOptions={speedOptions}
      />

      <KeyboardShortcutHelp
        open={showShortcuts}
        onClose={() => setShowShortcuts(false)}
        shortcuts={mapShortcuts}
      />
    </div>
  )
}
