import { useState } from 'react'
import { fireEvent, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AuthorizedPositionMap } from '../../../components/map/AuthorizedPositionMap'
import { TacticalMap } from '../../../components/map/TacticalMap'
import {
  buildSideEngagementArcs,
  buildSideMovementTrails,
  deriveAuthorizedExtent,
} from '../../../lib/sideFowProjection'
import {
  MAP_UNIT_STATUS,
  type MapReplayFrame,
  type MapUnitFrame,
  type SideFowEngagementRevalidationOutcome,
  type SideFowFramesData,
  type SideFowPublicTrack,
  type SideFowReplayFrame,
  type SideFowTargetingDecision,
  type TerrainData,
} from '../../../types/map'
import { renderWithProviders } from '../../helpers'

interface CanvasRecord {
  arcs: Array<{ x: number; y: number; r: number; strokeStyle: string; dash: number[] }>
  lines: Array<{ x1: number; y1: number; x2: number; y2: number; strokeStyle: string; dash: number[]; alpha: number }>
  rects: Array<{ x: number; y: number; w: number; h: number }>
  texts: string[]
  reset: () => void
}

function createRecordingCanvas(): { ctx: CanvasRenderingContext2D; record: CanvasRecord } {
  const record: CanvasRecord = {
    arcs: [],
    lines: [],
    rects: [],
    texts: [],
    reset() {
      this.arcs = []
      this.lines = []
      this.rects = []
      this.texts = []
    },
  }
  let strokeStyle = '#000000'
  let fillStyle = '#000000'
  let lineWidth = 1
  let globalAlpha = 1
  let dash: number[] = []
  let currentPath: Array<{ op: 'move' | 'line' | 'arc' | 'rect'; args: number[] }> = []

  const ctx = {
    get strokeStyle() { return strokeStyle },
    set strokeStyle(v: string) { strokeStyle = v },
    get fillStyle() { return fillStyle },
    set fillStyle(v: string) { fillStyle = v },
    get lineWidth() { return lineWidth },
    set lineWidth(v: number) { lineWidth = v },
    get globalAlpha() { return globalAlpha },
    set globalAlpha(v: number) { globalAlpha = v },
    font: '',
    textAlign: 'left',
    clearRect() { record.reset() },
    drawImage() {},
    fillRect() {},
    save() {},
    restore() {},
    setLineDash(d: number[]) { dash = [...d] },
    beginPath() { currentPath = [] },
    closePath() {},
    moveTo(x: number, y: number) { currentPath.push({ op: 'move', args: [x, y] }) },
    lineTo(x: number, y: number) { currentPath.push({ op: 'line', args: [x, y] }) },
    rect(x: number, y: number, w: number, h: number) {
      currentPath.push({ op: 'rect', args: [x, y, w, h] })
      record.rects.push({ x, y, w, h })
    },
    arc(x: number, y: number, r: number) { currentPath.push({ op: 'arc', args: [x, y, r] }) },
    fill() {},
    stroke() {
      let lastX: number | null = null
      let lastY: number | null = null
      for (const seg of currentPath) {
        if (seg.op === 'move') {
          lastX = seg.args[0]!
          lastY = seg.args[1]!
        } else if (seg.op === 'line' && lastX !== null && lastY !== null) {
          record.lines.push({
            x1: lastX,
            y1: lastY,
            x2: seg.args[0]!,
            y2: seg.args[1]!,
            strokeStyle,
            dash: [...dash],
            alpha: globalAlpha,
          })
          lastX = seg.args[0]!
          lastY = seg.args[1]!
        } else if (seg.op === 'arc') {
          record.arcs.push({
            x: seg.args[0]!,
            y: seg.args[1]!,
            r: seg.args[2]!,
            strokeStyle,
            dash: [...dash],
          })
        }
      }
    },
    fillText(text: string) { record.texts.push(text) },
    strokeText() {},
  } as unknown as CanvasRenderingContext2D

  return { ctx, record }
}

const OWN_TANK_T0: MapUnitFrame = {
  id: 'british-mark-iv-1',
  side: 'british',
  x: 1000,
  y: 1000,
  domain: 0,
  status: MAP_UNIT_STATUS.ACTIVE,
  heading: 0,
  type: 'mark_iv_tank',
  sensor_range: 1200,
  health: 0.9,
}

const OWN_TANK_T10: MapUnitFrame = {
  ...OWN_TANK_T0,
  x: 1050,
  y: 1100,
}

const OWN_DESTROYED_T0: MapUnitFrame = {
  id: 'british-scout-2',
  side: 'british',
  x: 1200,
  y: 1000,
  domain: 0,
  status: MAP_UNIT_STATUS.DESTROYED,
  heading: 0,
  type: 'armored_car',
  sensor_range: 600,
}

const OWN_DESTROYED_T10: MapUnitFrame = {
  ...OWN_DESTROYED_T0,
  x: 1220,
  y: 1030,
}

const TRACK_T0: SideFowPublicTrack = {
  track_id: 'fow-track-0001',
  reporting_side: 'british',
  easting_m: 1000,
  northing_m: 1800,
  velocity_east_mps: 2,
  velocity_north_mps: -1,
  position_uncertainty_m: 150,
  status: 'CONFIRMED',
  identification_level: 'CLASSIFIED',
  domain_estimate: 'GROUND',
  type_estimate: 'infantry',
  specific_estimate: null,
  confidence: 0.82,
  first_detected_time_s: 0,
  last_sensor_contact_time_s: 5,
}

const TRACK_T10: SideFowPublicTrack = {
  ...TRACK_T0,
  easting_m: 1020,
  northing_m: 1750,
  last_sensor_contact_time_s: 50,
}

const DECISION_T10: SideFowTargetingDecision = {
  engine_tick: 10,
  logical_time_s: 50,
  battle_id: 'b-1',
  ordinal: 0,
  shooter_id: 'british-mark-iv-1',
  viewer_side: 'british',
  target_track_id: 'fow-track-0001',
  disposition: 'VALID_STANDOFF_HOLD',
  contact_source: 'FOW_OBSERVER_WITNESS',
  contact_time_s: 50,
  authorized_standoff_m: 650,
  hold_authorized: true,
  engagement_solution_valid: true,
  sensing_aware_standoff_enabled: true,
  fog_of_war_enabled: true,
  consumable: true,
}

const OUTCOME_T20: SideFowEngagementRevalidationOutcome = {
  engine_tick: 20,
  logical_time_s: 100,
  battle_id: 'b-1',
  shooter_id: 'british-mark-iv-1',
  viewer_side: 'british',
  target_track_id: 'fow-track-0001',
  disposition: 'VALID_ENGAGEMENT_SOLUTION',
  revalidation_passed: true,
  fog_of_war_enabled: true,
  consumable: true,
}

function makeSideFowData(): SideFowFramesData {
  const frame0: SideFowReplayFrame = {
    scope: 'SIDE_FOW',
    viewer_side: 'british',
    tick: 0,
    units: [OWN_TANK_T0, OWN_DESTROYED_T0],
    detected: { british: ['fow-track-0001'] },
    targeting: [],
    targeting_outcomes: [],
    tracks: [TRACK_T0],
    side_targeting: [],
    side_targeting_outcomes: [],
  }
  const frame10: SideFowReplayFrame = {
    scope: 'SIDE_FOW',
    viewer_side: 'british',
    tick: 10,
    units: [OWN_TANK_T10, OWN_DESTROYED_T10],
    detected: { british: ['fow-track-0001'] },
    targeting: [],
    targeting_outcomes: [],
    tracks: [TRACK_T10],
    side_targeting: [DECISION_T10],
    side_targeting_outcomes: [],
  }
  const frame20: SideFowReplayFrame = {
    scope: 'SIDE_FOW',
    viewer_side: 'british',
    tick: 20,
    units: [{ ...OWN_TANK_T10, x: 1080, y: 1150 }],
    detected: { british: ['fow-track-0001'] },
    targeting: [],
    targeting_outcomes: [],
    tracks: [{ ...TRACK_T10, easting_m: 1040, northing_m: 1700 }],
    side_targeting: [{ ...DECISION_T10, engine_tick: 20 }],
    side_targeting_outcomes: [OUTCOME_T20],
  }
  const frame35: SideFowReplayFrame = {
    scope: 'SIDE_FOW',
    viewer_side: 'british',
    tick: 35,
    units: [],
    detected: { british: [] },
    targeting: [],
    targeting_outcomes: [],
    tracks: [],
    side_targeting: [],
    side_targeting_outcomes: [],
  }
  return {
    scope: 'SIDE_FOW',
    viewer_side: 'british',
    frames: [frame0, frame10, frame20, frame35],
    total_frames: 4,
  }
}

let recorder: { ctx: CanvasRenderingContext2D; record: CanvasRecord }

beforeEach(() => {
  recorder = createRecordingCanvas()
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(recorder.ctx)
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('AuthorizedPositionMap SIDE_FOW overlays and interactions', () => {
  it('renders server-enforced SIDE_FOW markers, opaque contacts, and own-only legend without FOW bypass', () => {
    renderWithProviders(<AuthorizedPositionMap runId="run-128" data={makeSideFowData()} />)

    expect(screen.getByTestId('authorized-side-badge')).toHaveTextContent('SIDE_FOW: british')
    expect(screen.queryByRole('checkbox', { name: 'FOW' })).not.toBeInTheDocument()
    expect(screen.queryByRole('combobox', { name: 'FOW side' })).not.toBeInTheDocument()
    expect(screen.getByText('Opaque Track')).toBeVisible()
    expect(screen.queryByText(/german/i)).not.toBeInTheDocument()

    // Main markers: 2 own units (rects) + 1 opaque track uncertainty circle (arc)
    expect(recorder.record.rects.length).toBeGreaterThanOrEqual(2)
    expect(recorder.record.arcs.some((a) => a.strokeStyle === '#D97706')).toBe(true)

    // Labels display own unit type and opaque track ID (never enemy ground-truth identity)
    fireEvent.click(screen.getByRole('checkbox', { name: 'Labels' }))
    expect(recorder.record.texts).toContain('mark_iv_tank')
    expect(recorder.record.texts).toContain('fow-track-0001 (infantry)')
  })

  it('draws causal SIDE_FOW engagement arcs and movement trails strictly within visible side data', () => {
    renderWithProviders(<AuthorizedPositionMap runId="run-128" data={makeSideFowData()} />)

    // At tick 0: future targeting (tick 10) and revalidation (tick 20) arcs must NOT be drawn
    expect(recorder.record.lines.some((l) => l.strokeStyle === '#0EA5E9' || l.strokeStyle === '#FF4444')).toBe(false)

    // Step to tick 10: targeting solution arc appears (#0EA5E9 dashed)
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    expect(recorder.record.lines.some((l) => l.strokeStyle === '#0EA5E9')).toBe(true)
    expect(recorder.record.lines.some((l) => l.strokeStyle === '#FF4444')).toBe(false)

    // Enable Trails at tick 10: draws own unit trails + opaque track trail (#D97706 dashed)
    fireEvent.click(screen.getByRole('checkbox', { name: 'Trails' }))
    const trailLinesWithDestroyed = recorder.record.lines.filter((l) => l.alpha === 0.4)
    expect(trailLinesWithDestroyed.length).toBe(3) // 2 own units + 1 opaque track

    // Unchecking Destroyed removes the destroyed own unit's trail
    fireEvent.click(screen.getByRole('checkbox', { name: 'Destroyed' }))
    const trailLinesWithoutDestroyed = recorder.record.lines.filter((l) => l.alpha === 0.4)
    expect(trailLinesWithoutDestroyed.length).toBe(2) // 1 active own unit + 1 opaque track

    // Step to tick 20: revalidated engagement arc appears (#FF4444 solid)
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    expect(recorder.record.lines.some((l) => l.strokeStyle === '#FF4444' && l.dash.length === 0)).toBe(true)

    // Step to tick 35 (all own units & tracks gone, beyond fade window): zero trails and zero arcs
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    expect(recorder.record.lines.filter((l) => l.alpha === 0.4)).toHaveLength(0)
    expect(recorder.record.lines.some((l) => l.strokeStyle === '#FF4444' || l.strokeStyle === '#0EA5E9')).toBe(false)
  })

  it('hit-tests visible own units and opaque tracks, opens side-safe sidebars, and restricts sensor circles to own units', () => {
    renderWithProviders(<AuthorizedPositionMap runId="run-128" data={makeSideFowData()} />)
    const canvas = screen.getByRole<HTMLCanvasElement>('application', { name: 'Authorized tactical map' })

    // Step to tick 10 so targeting decision exists
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'Sensors' }))

    // Click exact rendered center of own unit (first unit rect drawn)
    const ownRect = recorder.record.rects[0]!
    const ownCx = ownRect.x + ownRect.w / 2
    const ownCy = ownRect.y + ownRect.h / 2
    fireEvent.click(canvas, { clientX: ownCx, clientY: ownCy })

    const unitSidebar = screen.getByTestId('unit-sidebar')
    expect(unitSidebar).toHaveTextContent('british-mark-iv-1')
    expect(unitSidebar).toHaveTextContent('fow-track-0001')
    expect(unitSidebar).toHaveTextContent('VALID_STANDOFF_HOLD')
    // Own unit sensor circle is drawn with [5, 5] dash
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(true)

    // Click exact rendered center of opaque track (from its uncertainty arc center)
    const trackArc = recorder.record.arcs.find((a) => a.strokeStyle === '#D97706')!
    fireEvent.click(canvas, { clientX: trackArc.x, clientY: trackArc.y })

    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    const trackSidebar = screen.getByTestId('track-sidebar')
    expect(trackSidebar).toHaveTextContent('fow-track-0001')
    expect(trackSidebar).toHaveTextContent('CONFIRMED')
    expect(trackSidebar).toHaveTextContent('CLASSIFIED')
    expect(trackSidebar).toHaveTextContent('82%')
    expect(trackSidebar).toHaveTextContent('150 m')
    // Selecting an opaque contact must NEVER draw a sensor range circle
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(false)

    // Clicking empty space clears selection and closes track sidebar
    fireEvent.click(canvas, { clientX: 5, clientY: 5 })
    expect(screen.queryByTestId('track-sidebar')).not.toBeInTheDocument()
  })

  it('clears selection without resurrection when frames withdraw a unit/track or viewer side switches', () => {
    const initialData = makeSideFowData()
    const germanData: SideFowFramesData = {
      scope: 'SIDE_FOW',
      viewer_side: 'german',
      total_frames: 1,
      frames: [{
        scope: 'SIDE_FOW',
        viewer_side: 'german',
        tick: 0,
        units: [{ ...OWN_TANK_T0, side: 'german' }],
        detected: { german: [] },
        targeting: [],
        targeting_outcomes: [],
        tracks: [],
        side_targeting: [],
        side_targeting_outcomes: [],
      }],
    }
    function SwitchableHarness() {
      const [current, setCurrent] = useState<SideFowFramesData>(initialData)
      return (
        <>
          <button type="button" onClick={() => setCurrent(germanData)}>Switch to german</button>
          <AuthorizedPositionMap runId="run-128" data={current} />
        </>
      )
    }
    renderWithProviders(<SwitchableHarness />)

    // Select own unit via accessible list and enable Sensors
    fireEvent.click(screen.getByRole('checkbox', { name: 'Sensors' }))
    fireEvent.click(screen.getByRole('button', { name: 'british-mark-iv-1' }))
    expect(screen.getByTestId('unit-sidebar')).toHaveTextContent('british-mark-iv-1')
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(true)

    // Advance to frame 35 where british-mark-iv-1 is absent -> selection & sensor circle withdraw
    fireEvent.change(screen.getByLabelText('Timeline scrubber'), { target: { value: '3' } })
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(false)

    // Returning to frame 0 must NOT resurrect the withdrawn selection
    fireEvent.change(screen.getByLabelText('Timeline scrubber'), { target: { value: '0' } })
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()

    // Select opaque track -> jump to frame 35 -> closes -> return to frame 0 -> stays closed
    fireEvent.click(screen.getByRole('button', { name: 'fow-track-0001' }))
    expect(screen.getByTestId('track-sidebar')).toHaveTextContent('fow-track-0001')
    fireEvent.change(screen.getByLabelText('Timeline scrubber'), { target: { value: '3' } })
    expect(screen.queryByTestId('track-sidebar')).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Timeline scrubber'), { target: { value: '0' } })
    expect(screen.queryByTestId('track-sidebar')).not.toBeInTheDocument()

    // Select own unit, then switch viewer_side (even if another side reused the same unit ID!)
    fireEvent.click(screen.getByRole('button', { name: 'british-mark-iv-1' }))
    expect(screen.getByTestId('unit-sidebar')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Switch to german' }))
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(false)
    expect(screen.getByTestId('authorized-side-badge')).toHaveTextContent('SIDE_FOW: german')
  })

  it('pure sideFowProjection helpers ignore any foreign-side units, tracks, or decisions injected at runtime', () => {
    const pollutedFrame: SideFowReplayFrame = {
      scope: 'SIDE_FOW',
      viewer_side: 'british',
      tick: 10,
      units: [
        OWN_TANK_T10,
        { ...OWN_TANK_T10, id: 'german-hidden-1', side: 'german', x: 99999, y: 99999 },
      ],
      detected: { british: ['fow-track-0001'] },
      targeting: [],
      targeting_outcomes: [],
      tracks: [
        TRACK_T10,
        { ...TRACK_T10, track_id: 'fow-track-9999', reporting_side: 'german', easting_m: 99999, northing_m: 99999 },
      ],
      side_targeting: [
        DECISION_T10,
        { ...DECISION_T10, viewer_side: 'german', shooter_id: 'german-hidden-1', target_track_id: 'fow-track-9999' },
      ],
      side_targeting_outcomes: [
        { ...OUTCOME_T20, engine_tick: 10, viewer_side: 'german', shooter_id: 'german-hidden-1', target_track_id: 'fow-track-9999' },
      ],
    }
    const extent = deriveAuthorizedExtent([pollutedFrame], 'british')
    expect(extent[2]).toBeLessThan(5000)

    const trails = buildSideMovementTrails(
      [{ ...pollutedFrame, tick: 0, units: [OWN_TANK_T0, { ...OWN_TANK_T0, id: 'german-hidden-1', side: 'german' }] }, pollutedFrame],
      1,
      'british',
      true,
    )
    expect(trails.unitTrails.map((t) => t.unitId)).toEqual(['british-mark-iv-1'])
    expect(trails.trackTrails.map((t) => t.trackId)).toEqual(['fow-track-0001'])

    const arcs = buildSideEngagementArcs([pollutedFrame], 0, 'british', true)
    expect(arcs).toHaveLength(1)
    expect(arcs[0]!.shooterId).toBe('british-mark-iv-1')
    expect(arcs[0]!.targetTrackId).toBe('fow-track-0001')
  })
})

describe('TacticalMap operator FOW overlay isolation', () => {
  const terrain: TerrainData = {
    width_cells: 10,
    height_cells: 10,
    cell_size: 100,
    origin_easting: 0,
    origin_northing: 0,
    land_cover: [[0]],
    objectives: [],
    extent: [0, 0, 1000, 1000],
  }

  const frames: MapReplayFrame[] = [
    {
      tick: 0,
      units: [
        { id: 'blue-1', side: 'blue', x: 200, y: 500, domain: 0, status: 0, heading: 90, type: 'tank', sensor_range: 300 },
        { id: 'red-detected', side: 'red', x: 500, y: 500, domain: 0, status: 0, heading: 270, type: 'bmp', sensor_range: 400 },
        { id: 'red-hidden', side: 'red', x: 800, y: 500, domain: 0, status: 0, heading: 270, type: 'artillery', sensor_range: 500 },
      ],
      detected: { blue: ['red-detected'], red: ['blue-1'] },
    },
  ]

  it('blocks hit testing on hidden enemy units, clears hidden selection, blocks enemy sensor circles, and resets on FOW side switch', () => {
    renderWithProviders(<TacticalMap terrain={terrain} frames={frames} />)
    const canvas = screen.getByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })

    // Capture screen positions of all 3 units while FOW is off
    expect(recorder.record.rects.length).toBeGreaterThanOrEqual(3)
    const [blueRect, redDetectedRect, redHiddenRect] = recorder.record.rects
    const center = (r: { x: number; y: number; w: number; h: number }) => ({
      clientX: r.x + r.w / 2,
      clientY: r.y + r.h / 2,
    })

    // Select red-hidden with Sensors ON before turning FOW on
    fireEvent.click(screen.getByRole('checkbox', { name: 'Sensors' }))
    fireEvent.click(canvas, center(redHiddenRect!))
    expect(screen.getByTestId('unit-sidebar')).toHaveTextContent('red-hidden')
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(true)

    // Enable FOW (auto-selects blue): red-hidden disappears, sidebar closes, sensor circle disappears
    fireEvent.click(screen.getByRole('checkbox', { name: 'FOW' }))
    expect(screen.getByRole('combobox', { name: 'FOW side' })).toHaveValue('blue')
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(false)

    // Clicking red-hidden's coordinates under FOW cannot select it
    fireEvent.click(canvas, center(redHiddenRect!))
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()

    // Clicking detected enemy red-detected under FOW must NOT draw enemy sensor circle
    fireEvent.click(canvas, center(redDetectedRect!))
    expect(screen.getByTestId('unit-sidebar')).toHaveTextContent('red-detected')
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(false)

    // Clicking own blue-1 DOES draw blue-1's sensor circle
    fireEvent.click(canvas, center(blueRect!))
    expect(screen.getByTestId('unit-sidebar')).toHaveTextContent('blue-1')
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(true)

    // Switching FOW side from blue to red clears selection even though red detects blue-1
    fireEvent.change(screen.getByRole('combobox', { name: 'FOW side' }), { target: { value: 'red' } })
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    expect(recorder.record.arcs.some((a) => a.dash[0] === 5 && a.dash[1] === 5)).toBe(false)
  })

  it('omits completely undetected sides from the MapLegend when FOW is enabled', () => {
    const hiddenSideFrames: MapReplayFrame[] = [
      {
        tick: 0,
        units: [
          { id: 'blue-1', side: 'blue', x: 200, y: 500, domain: 0, status: 0, heading: 90, type: 'tank' },
          { id: 'secret-1', side: 'secret_third_side', x: 800, y: 500, domain: 0, status: 0, heading: 270, type: 'scout' },
        ],
        detected: { blue: [] },
      },
    ]
    renderWithProviders(<TacticalMap terrain={terrain} frames={hiddenSideFrames} />)
    expect(screen.getByText(/secret_third_side/i)).toBeVisible()

    fireEvent.click(screen.getByRole('checkbox', { name: 'FOW' }))
    expect(screen.queryByText(/secret_third_side/i)).not.toBeInTheDocument()
  })
})
