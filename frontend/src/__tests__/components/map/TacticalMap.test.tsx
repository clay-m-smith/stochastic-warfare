import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { TacticalMap } from '../../../components/map/TacticalMap'
import type { TerrainData, MapReplayFrame } from '../../../types/map'

// Mock ResizeObserver
vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
})

// Mock canvas
HTMLCanvasElement.prototype.getContext = vi.fn().mockReturnValue({
  clearRect: vi.fn(),
  drawImage: vi.fn(),
  beginPath: vi.fn(),
  arc: vi.fn(),
  stroke: vi.fn(),
  fill: vi.fn(),
  closePath: vi.fn(),
  rect: vi.fn(),
  moveTo: vi.fn(),
  lineTo: vi.fn(),
  fillRect: vi.fn(),
  fillText: vi.fn(),
  setLineDash: vi.fn(),
  save: vi.fn(),
  restore: vi.fn(),
  set fillStyle(_v: string) {},
  set strokeStyle(_v: string) {},
  set lineWidth(_v: number) {},
  set globalAlpha(_v: number) {},
  set font(_v: string) {},
  set textAlign(_v: string) {},
} as unknown as CanvasRenderingContext2D)

const TERRAIN: TerrainData = {
  width_cells: 10,
  height_cells: 10,
  cell_size: 100,
  origin_easting: 0,
  origin_northing: 0,
  land_cover: [[0, 1], [9, 3]],
  objectives: [{ id: 'obj1', x: 500, y: 500, radius: 200 }],
  extent: [0, 0, 1000, 1000],
}

const FRAMES: MapReplayFrame[] = [
  {
    tick: 0,
    units: [
      { id: 'u1', side: 'blue', x: 100, y: 200, domain: 0, status: 0, heading: 90, type: 'tank' },
      { id: 'u2', side: 'red', x: 800, y: 700, domain: 0, status: 0, heading: 270, type: 'bmp' },
    ],
  },
  {
    tick: 10,
    units: [
      { id: 'u1', side: 'blue', x: 110, y: 210, domain: 0, status: 0, heading: 90, type: 'tank' },
      { id: 'u2', side: 'red', x: 790, y: 690, domain: 0, status: 3, heading: 270, type: 'bmp' },
    ],
  },
]

beforeEach(() => {
  vi.restoreAllMocks()
  // Re-mock canvas after restore
  HTMLCanvasElement.prototype.getContext = vi.fn().mockReturnValue({
    clearRect: vi.fn(),
    drawImage: vi.fn(),
    beginPath: vi.fn(),
    arc: vi.fn(),
    stroke: vi.fn(),
    fill: vi.fn(),
    closePath: vi.fn(),
    rect: vi.fn(),
    moveTo: vi.fn(),
    lineTo: vi.fn(),
    fillRect: vi.fn(),
    fillText: vi.fn(),
    setLineDash: vi.fn(),
    save: vi.fn(),
    restore: vi.fn(),
    set fillStyle(_v: string) {},
    set strokeStyle(_v: string) {},
    set lineWidth(_v: number) {},
    set globalAlpha(_v: number) {},
    set font(_v: string) {},
    set textAlign(_v: string) {},
  } as unknown as CanvasRenderingContext2D)
})

describe('TacticalMap', () => {
  it('renders canvas element', () => {
    render(<TacticalMap terrain={TERRAIN} frames={FRAMES} />)
    const canvas = document.querySelector('canvas')
    expect(canvas).toBeInTheDocument()
  })

  it('renders playback controls', () => {
    render(<TacticalMap terrain={TERRAIN} frames={FRAMES} />)
    expect(screen.getByLabelText('Play')).toBeInTheDocument()
    expect(screen.getByLabelText('Timeline scrubber')).toBeInTheDocument()
  })

  it('renders map controls', () => {
    render(<TacticalMap terrain={TERRAIN} frames={FRAMES} />)
    expect(screen.getByText('Labels')).toBeInTheDocument()
    expect(screen.getAllByText('Destroyed').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('Fit')).toBeInTheDocument()
  })

  it('renders legend', () => {
    render(<TacticalMap terrain={TERRAIN} frames={FRAMES} />)
    expect(screen.getByText('Terrain')).toBeInTheDocument()
    expect(screen.getByText('Sides')).toBeInTheDocument()
  })

  it('shows frame count in playback', () => {
    render(<TacticalMap terrain={TERRAIN} frames={FRAMES} />)
    expect(screen.getByText(/Frame 1\/2/)).toBeInTheDocument()
  })

  it('keeps selection at the requested tick when replacing the frame list shifts its index', () => {
    const helper = { id: 'library-helper', type: 'Volunteer', side: 'Library', domain: 0, status: 0, heading: 0, x: 500, y: 500 }
    const start = { tick: 0, units: [] }
    const selected = { tick: 20, units: [helper] }
    const cursor = { runId: 'library', requestedTick: 20, locationKey: 'entry', replacing: false, commitTick: () => false }
    const { rerender } = render(<TacticalMap terrain={TERRAIN} frames={[start, selected]} cursor={cursor} />)
    const canvas = screen.getByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })
    fireEvent.click(canvas, { clientX: canvas.width / 2, clientY: canvas.height / 2 })
    expect(screen.getByText(helper.id)).toBeVisible()

    const inserted = { tick: 15, units: [] }
    rerender(<TacticalMap terrain={TERRAIN} frames={[start, inserted, selected]} cursor={cursor} />)
    expect(screen.getByText(/Frame 3\/3$/)).toBeVisible()
    expect(screen.getByText(helper.id)).toBeVisible()

    // Same refreshed sequence, but the resolved frame really has withdrawn it.
    rerender(<TacticalMap terrain={TERRAIN} frames={[start, inserted, { tick: 20, units: [] }]} cursor={cursor} />)
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    rerender(<TacticalMap terrain={TERRAIN} frames={[start, inserted, selected]} cursor={cursor} />)
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
  })

  it('updates selected-unit sidebar dynamically from each frame as playback advances', () => {
    const frames: MapReplayFrame[] = [
      {
        tick: 0,
        units: [
          {
            id: 'u1', side: 'blue', x: 500, y: 500, domain: 0, status: 0, heading: 90,
            type: 'tank', health: 1.0, morale: 0, posture: 'DEFENSIVE',
          },
        ],
      },
      {
        tick: 5,
        units: [
          {
            id: 'u1', side: 'blue', x: 520, y: 540, domain: 0, status: 1, heading: 180,
            type: 'tank', health: 0.4, morale: 2, posture: 'ASSAULT',
          },
        ],
      },
    ]
    render(<TacticalMap terrain={TERRAIN} frames={frames} />)
    const canvas = screen.getByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })
    fireEvent.click(canvas, { clientX: canvas.width / 2, clientY: canvas.height / 2 })
    const sidebar = screen.getByTestId('unit-sidebar')
    expect(sidebar).toHaveTextContent('Active')
    expect(sidebar).toHaveTextContent('100%')
    expect(sidebar).toHaveTextContent('Steady')
    expect(sidebar).toHaveTextContent('E 500, N 500')

    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    expect(sidebar).toHaveTextContent('Disabled')
    expect(sidebar).toHaveTextContent('40%')
    expect(sidebar).toHaveTextContent('Broken')
    expect(sidebar).toHaveTextContent('E 520, N 540')
  })

  it('opens and closes the keyboard shortcut help modal via button and ? key', async () => {
    render(<TacticalMap terrain={TERRAIN} frames={FRAMES} />)
    expect(screen.queryByText('Keyboard Shortcuts')).not.toBeInTheDocument()

    fireEvent.keyDown(document, { key: '?' })
    expect(await screen.findByText('Keyboard Shortcuts')).toBeInTheDocument()
    expect(screen.getByText('Play / Pause')).toBeInTheDocument()
    expect(screen.getByText('Step Forward')).toBeInTheDocument()

    fireEvent.keyDown(document, { key: '?' })
    expect(screen.queryByText('Keyboard Shortcuts')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Keyboard shortcuts' }))
    expect(await screen.findByText('Keyboard Shortcuts')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Close keyboard shortcuts' }))
    expect(screen.queryByText('Keyboard Shortcuts')).not.toBeInTheDocument()
  })

  it('hides movement trails for units destroyed in the current frame when Destroyed is unchecked', () => {
    let trailStroked = false
    let hasLine = false
    let alpha = 1
    const ctx = {
      get globalAlpha() { return alpha },
      set globalAlpha(v: number) { alpha = v },
      clearRect() { trailStroked = false },
      beginPath() { hasLine = false },
      lineTo() { hasLine = true },
      stroke() { if (hasLine && alpha > 0) trailStroked = true },
      moveTo() {}, drawImage() {}, fillRect() {}, rect() {}, closePath() {},
      fill() {}, save() {}, restore() {}, setLineDash() {}, arc() {}, fillText() {},
      set fillStyle(_v: string) {}, set strokeStyle(_v: string) {}, set lineWidth(_v: number) {},
      set font(_v: string) {}, set textAlign(_v: string) {},
    } as unknown as CanvasRenderingContext2D
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(ctx)

    const frames: MapReplayFrame[] = [
      { tick: 0, units: [{ id: 'u1', side: 'blue', x: 100, y: 100, domain: 0, status: 0, heading: 0, type: 'tank' }] },
      { tick: 1, units: [{ id: 'u1', side: 'blue', x: 200, y: 200, domain: 0, status: 0, heading: 0, type: 'tank' }] },
      { tick: 2, units: [{ id: 'u1', side: 'blue', x: 300, y: 300, domain: 0, status: 2, heading: 0, type: 'tank' }] },
    ]
    render(<TacticalMap terrain={{ ...TERRAIN, objectives: [] }} frames={frames} />)
    fireEvent.click(screen.getByRole('checkbox', { name: 'Trails' }))
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    expect(trailStroked).toBe(true)

    fireEvent.click(screen.getByRole('checkbox', { name: 'Destroyed' }))
    expect(trailStroked).toBe(false)
  })
})
