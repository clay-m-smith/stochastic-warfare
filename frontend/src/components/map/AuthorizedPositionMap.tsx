import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useKeyboardShortcuts, type ShortcutConfig } from '../../hooks/useKeyboardShortcuts'
import { usePlayback } from '../../hooks/usePlayback'
import { useReplayCursor } from '../../hooks/useReplayCursor'
import { getSideColor, initSidesForScenario } from '../../lib/sideColors'
import {
  buildAuthorizedTerrain,
  buildSideEngagementArcs,
  buildSideMovementTrails,
  drawSideTrack,
  hitTestSideTrack,
  projectSideTargetingDecisions,
  projectVisibleSideTracks,
  projectVisibleSideUnits,
} from '../../lib/sideFowProjection'
import { screenToWorld, worldToScreen } from '../../lib/terrain'
import { drawUnit, hitTestUnit, type OverlayOptions } from '../../lib/unitRendering'
import type { SideFowFramesData } from '../../types/map'
import { MapControls } from './MapControls'
import { MapLegend } from './MapLegend'
import { PlaybackControls } from './PlaybackControls'
import { TrackDetailSidebar } from './TrackDetailSidebar'
import { UnitDetailSidebar } from './UnitDetailSidebar'
import { KeyboardShortcutHelp } from '../KeyboardShortcutHelp'
import { useViewportControls } from './useViewportControls'

type AuthorizedSelection =
  | { runId: string; side: string; kind: 'unit'; id: string }
  | { runId: string; side: string; kind: 'track'; trackId: string }
  | null

const FADE_WINDOW = 10

export function AuthorizedPositionMap({ runId, data }: { runId: string; data: SideFowFramesData }) {
  const { frames, viewer_side: viewerSide } = data
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const containerRef = useRef<HTMLDivElement | null>(null)
  const [canvasSize, setCanvasSize] = useState({ width: 800, height: 600 })
  const [mouseWorld, setMouseWorld] = useState<{ x: number; y: number } | null>(null)
  const [selection, setSelection] = useState<AuthorizedSelection>(null)
  const [showLabels, setShowLabels] = useState(false)
  const [showDestroyed, setShowDestroyed] = useState(true)
  const [showEngagements, setShowEngagements] = useState(true)
  const [showTrails, setShowTrails] = useState(false)
  const [showSensors, setShowSensors] = useState(false)
  const [showMorale, setShowMorale] = useState(false)
  const [showHealth, setShowHealth] = useState(true)
  const [showPosture, setShowPosture] = useState(false)
  const [showSuppression, setShowSuppression] = useState(true)
  const [showLogistics, setShowLogistics] = useState(false)
  const [showShortcuts, setShowShortcuts] = useState(false)

  const cursor = useReplayCursor(runId)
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
  } = usePlayback(frames, cursor)
  const currentFrameData = frames[currentFrame] ?? null

  const {
    transform,
    onWheel,
    onMouseDown,
    onMouseMove: viewportMouseMove,
    onMouseUp,
    fitToExtent,
  } = useViewportControls()

  // Initialize palette exclusively for the authorized side (never opposing sides).
  const authorizedSides = useMemo(() => [viewerSide], [viewerSide])
  useEffect(() => {
    initSidesForScenario(authorizedSides)
  }, [authorizedSides])

  const terrain = useMemo(
    () => buildAuthorizedTerrain(frames, viewerSide),
    [frames, viewerSide],
  )

  const visibleUnits = useMemo(
    () => projectVisibleSideUnits(currentFrameData, viewerSide, showDestroyed),
    [currentFrameData, viewerSide, showDestroyed],
  )
  const visibleTracks = useMemo(
    () => projectVisibleSideTracks(currentFrameData, viewerSide),
    [currentFrameData, viewerSide],
  )
  const sideTargeting = useMemo(
    () => projectSideTargetingDecisions(currentFrameData, viewerSide),
    [currentFrameData, viewerSide],
  )

  const selectedUnit = selection?.kind === 'unit'
    && selection.runId === runId
    && selection.side === viewerSide
    ? visibleUnits.find((unit) => unit.id === selection.id) ?? null
    : null
  const selectedTrack = selection?.kind === 'track'
    && selection.runId === runId
    && selection.side === viewerSide
    ? visibleTracks.find((track) => track.track_id === selection.trackId) ?? null
    : null

  // Immediately drop any selection whenever the run or authorized viewer side changes.
  useEffect(() => {
    setSelection((prev) => (prev && (prev.runId !== runId || prev.side !== viewerSide) ? null : prev))
  }, [runId, viewerSide])

  // Clear withdrawn unit/track selections so they never reopen when visible again.
  useEffect(() => {
    if (selection !== null && !selectedUnit && !selectedTrack && isFrameCurrent(currentFrame)) {
      setSelection(null)
    }
  }, [currentFrame, isFrameCurrent, selection, selectedUnit, selectedTrack])

  const selectedUnitTargeting = useMemo(
    () => selectedUnit ? sideTargeting.filter((d) => d.shooter_id === selectedUnit.id) : [],
    [selectedUnit, sideTargeting],
  )
  const selectedTrackTargeting = useMemo(
    () => selectedTrack ? sideTargeting.filter((d) => d.target_track_id === selectedTrack.track_id) : [],
    [selectedTrack, sideTargeting],
  )

  const overlays = useMemo<OverlayOptions>(() => ({
    showMorale, showHealth, showPosture, showSuppression, showLogistics,
  }), [showMorale, showHealth, showPosture, showSuppression, showLogistics])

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

  const fittedKeyRef = useRef<string | null>(null)
  useEffect(() => {
    if (frames.length === 0) {
      fittedKeyRef.current = null
      return
    }
    const fitKey = `${runId}:${viewerSide}`
    if (fittedKeyRef.current !== fitKey && terrain.extent.length >= 4 && canvasSize.width > 0) {
      fitToExtent(terrain.extent, canvasSize.width, canvasSize.height)
      fittedKeyRef.current = fitKey
    }
  }, [frames.length, runId, viewerSide, terrain.extent, canvasSize, fitToExtent])

  // Render strictly authorized SIDE_FOW layers onto the canvas.
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx2d = canvas.getContext('2d')
    if (!ctx2d) return

    ctx2d.clearRect(0, 0, canvas.width, canvas.height)
    ctx2d.fillStyle = '#E8E0D0'
    ctx2d.fillRect(0, 0, canvas.width, canvas.height)

    // 1. Authorized causal movement trails (own visible units + visible opaque tracks only)
    if (showTrails && currentFrame > 0) {
      const { unitTrails, trackTrails } = buildSideMovementTrails(
        frames,
        currentFrame,
        viewerSide,
        showDestroyed,
      )
      for (const trail of unitTrails) {
        ctx2d.strokeStyle = getSideColor(trail.side)
        ctx2d.lineWidth = 1
        ctx2d.globalAlpha = 0.4
        ctx2d.beginPath()
        const start = worldToScreen(trail.points[0]!.x, trail.points[0]!.y, transform, canvasSize.height)
        ctx2d.moveTo(start.sx, start.sy)
        for (let j = 1; j < trail.points.length; j++) {
          const pt = worldToScreen(trail.points[j]!.x, trail.points[j]!.y, transform, canvasSize.height)
          ctx2d.lineTo(pt.sx, pt.sy)
        }
        ctx2d.stroke()
        ctx2d.globalAlpha = 1.0
      }
      for (const trail of trackTrails) {
        ctx2d.strokeStyle = '#D97706'
        ctx2d.lineWidth = 1
        ctx2d.globalAlpha = 0.4
        ctx2d.setLineDash([3, 3])
        ctx2d.beginPath()
        const start = worldToScreen(trail.points[0]!.x, trail.points[0]!.y, transform, canvasSize.height)
        ctx2d.moveTo(start.sx, start.sy)
        for (let j = 1; j < trail.points.length; j++) {
          const pt = worldToScreen(trail.points[j]!.x, trail.points[j]!.y, transform, canvasSize.height)
          ctx2d.lineTo(pt.sx, pt.sy)
        }
        ctx2d.stroke()
        ctx2d.setLineDash([])
        ctx2d.globalAlpha = 1.0
      }
    }

    // 2. Authorized causal engagement/targeting arcs (own shooters -> opaque tracks only)
    if (showEngagements && currentFrameData) {
      const arcs = buildSideEngagementArcs(
        frames,
        currentFrame,
        viewerSide,
        showDestroyed,
        FADE_WINDOW,
      )
      for (const arc of arcs) {
        const opacity = Math.max(0.15, 1 - (currentFrameData.tick - arc.tick) / FADE_WINDOW)
        ctx2d.globalAlpha = opacity
        const from = worldToScreen(arc.attackerX, arc.attackerY, transform, canvasSize.height)
        const to = worldToScreen(arc.targetX, arc.targetY, transform, canvasSize.height)
        ctx2d.beginPath()
        ctx2d.moveTo(from.sx, from.sy)
        ctx2d.lineTo(to.sx, to.sy)
        if (arc.revalidated) {
          ctx2d.strokeStyle = arc.passed ? '#FF4444' : '#FFAA00'
          ctx2d.lineWidth = arc.passed ? 2 : 1
          ctx2d.setLineDash(arc.passed ? [] : [3, 3])
        } else {
          ctx2d.strokeStyle = '#0EA5E9'
          ctx2d.lineWidth = 1.5
          ctx2d.setLineDash([4, 2])
        }
        ctx2d.stroke()
        ctx2d.setLineDash([])
        ctx2d.globalAlpha = 1.0
      }
    }

    // 3. Own visible units
    for (const unit of visibleUnits) {
      const isSelected = selectedUnit?.id === unit.id
      drawUnit(ctx2d, unit, transform, canvasSize.height, isSelected, showLabels, overlays)
    }

    // 4. Opaque visible contacts (SIDE_FOW public tracks)
    for (const track of visibleTracks) {
      const isSelected = selectedTrack?.track_id === track.track_id
      drawSideTrack(ctx2d, track, transform, canvasSize.height, isSelected, showLabels)
    }

    // 5. Sensor circle strictly for selected own unit (never for an opaque track)
    if (
      showSensors
      && selectedUnit
      && selectedUnit.side === viewerSide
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
    frames, currentFrame, currentFrameData, viewerSide, transform, canvasSize,
    showLabels, showDestroyed, showEngagements, showTrails, showSensors,
    visibleUnits, visibleTracks, selectedUnit, selectedTrack, overlays,
  ])

  const handleCanvasClick = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      const rect = e.currentTarget.getBoundingClientRect()
      const sx = e.clientX - rect.left
      const sy = e.clientY - rect.top

      for (const unit of visibleUnits) {
        if (hitTestUnit(sx, sy, unit, transform, canvasSize.height)) {
          setSelection({ runId, side: viewerSide, kind: 'unit', id: unit.id })
          return
        }
      }
      for (const track of visibleTracks) {
        if (hitTestSideTrack(sx, sy, track, transform, canvasSize.height)) {
          setSelection({ runId, side: viewerSide, kind: 'track', trackId: track.track_id })
          return
        }
      }
      setSelection(null)
    },
    [runId, viewerSide, visibleUnits, visibleTracks, transform, canvasSize.height],
  )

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
    <section aria-label="Authorized replay map" className="space-y-3">
      <h2 className="font-semibold">Recorded positions — {viewerSide}</h2>
      {frames.length === 0 ? (
        <p>No recorded frames.</p>
      ) : (
        <>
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
            showFow={true}
            onToggleFow={() => {}}
            fowSide={viewerSide}
            onChangeFowSide={() => {}}
            availableSides={authorizedSides}
            fowAvailable={true}
            authorizedSide={viewerSide}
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

          <div className="relative h-[480px] w-full overflow-hidden rounded ring-1 ring-gray-300 dark:ring-gray-700" ref={containerRef}>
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
              aria-label="Authorized tactical map"
              aria-describedby="authorized-map-summary"
              tabIndex={0}
            />
            <div id="authorized-map-summary" className="sr-only" aria-live="polite">
              {currentFrameData
                ? `Frame ${currentFrame + 1} of ${frames.length}. ${visibleUnits.length} own units and ${visibleTracks.length} opaque contacts.`
                : 'No frame data available.'}
            </div>
            <div className="pointer-events-none absolute bottom-2 left-2">
              <div className="pointer-events-auto">
                <MapLegend sides={authorizedSides} overlays={overlays} showTracks hideTerrain />
              </div>
            </div>
            {selectedUnit && (
              <div className="absolute right-2 top-2">
                <UnitDetailSidebar
                  unit={selectedUnit}
                  sideTargeting={selectedUnitTargeting}
                  onClose={() => setSelection(null)}
                />
              </div>
            )}
            {selectedTrack && (
              <div className="absolute right-2 top-2">
                <TrackDetailSidebar
                  track={selectedTrack}
                  sideTargeting={selectedTrackTargeting}
                  onClose={() => setSelection(null)}
                />
              </div>
            )}
          </div>

          <PlaybackControls
            currentFrame={currentFrame}
            totalFrames={frames.length}
            currentTick={currentFrameData?.tick ?? null}
            isPlaying={isPlaying}
            speed={speed}
            speedOptions={speedOptions}
            onPlay={play}
            onPause={pause}
            onStepForward={stepForward}
            onStepBackward={stepBackward}
            onSeek={seekTo}
            onSetSpeed={setSpeed}
          />

          {currentFrameData && (
            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <h3 className="text-sm font-medium">Own units</h3>
                {visibleUnits.length === 0 ? (
                  <p>No own units recorded at this tick.</p>
                ) : (
                  <ol aria-label="Own units at this tick" className="list-decimal pl-6 text-sm">
                    {visibleUnits.map(({ id, x, y }) => (
                      <li key={id}>
                        <button
                          type="button"
                          className="underline decoration-dotted hover:decoration-solid"
                          onClick={() => setSelection({ runId, side: viewerSide, kind: 'unit', id })}
                        >
                          {id}
                        </button>
                        <span className="sr-only"> — East {x}, north {y}</span>
                      </li>
                    ))}
                  </ol>
                )}
              </div>
              <div>
                <h3 className="text-sm font-medium">Detected contacts</h3>
                {visibleTracks.length === 0 ? (
                  <p>No detected contacts at this tick.</p>
                ) : (
                  <ol aria-label="Detected contacts at this tick" className="list-decimal pl-6 text-sm">
                    {visibleTracks.map((track) => (
                      <li key={track.track_id}>
                        <button
                          type="button"
                          className="underline decoration-dotted hover:decoration-solid"
                          onClick={() => setSelection({ runId, side: viewerSide, kind: 'track', trackId: track.track_id })}
                        >
                          {track.track_id}
                        </button>{' '}
                        <span className="text-xs text-gray-500">
                          ({track.status} / {track.identification_level})
                        </span>
                      </li>
                    ))}
                  </ol>
                )}
              </div>
            </div>
          )}

          <KeyboardShortcutHelp
            open={showShortcuts}
            onClose={() => setShowShortcuts(false)}
            shortcuts={mapShortcuts}
          />
        </>
      )}
    </section>
  )
}
