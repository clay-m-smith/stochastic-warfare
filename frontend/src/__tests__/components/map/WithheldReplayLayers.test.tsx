import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { TacticalMap } from '../../../components/map/TacticalMap'
import { MAP_UNIT_STATUS, type MapUnitFrame, type TerrainData } from '../../../types/map'

const grid: TerrainData = {
  width_cells: 2, height_cells: 2, cell_size: 1, origin_easting: 0, origin_northing: 0,
  extent: [0, 0, 2, 2], land_cover: [], objectives: [],
}
const book: MapUnitFrame = {
  id: 'catalog-card', type: 'Book', side: 'Library', x: 1, y: 1,
  domain: 0, heading: 0, status: MAP_UNIT_STATUS.ACTIVE,
}
const frames = [40, 41].map(tick => ({ tick, units: [book], detected: { Library: [] } }))
// Fixed dash on the abstract grid; the display payload carries no record identities.
const filingDash = { tick: 41, attackerX: 0.5, attackerY: 1.5, targetX: 1.5, targetY: 1.5, hit: false }

afterEach(() => { vi.unstubAllGlobals() })

function openReplay(withDash: boolean) {
  // Only observe line strokes since the visible canvas was last cleared. The
  // stationary card uses a rectangle. Do not capture paths, positions or pixels.
  let lineStroked = false
  let hasLine = false
  const context = {
    globalAlpha: 1,
    clearRect() { lineStroked = false },
    beginPath() { hasLine = false },
    lineTo() { hasLine = true },
    stroke() { if (hasLine && this.globalAlpha > 0) lineStroked = true },
    moveTo() {}, drawImage() {}, fillRect() {}, rect() {}, closePath() {},
    fill() {}, save() {}, restore() {}, setLineDash() {},
  }
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (this: HTMLCanvasElement) {
    return this.isConnected ? context as unknown as CanvasRenderingContext2D : null
  })
  render(<TacticalMap terrain={grid} frames={frames} engagementArcs={withDash ? [filingDash] : []} />)
  expect(screen.getByText(/^Tick 40 — Frame 1\/2$/)).toBeVisible()
  return () => lineStroked
}

function stepToFiling() {
  fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
  expect(screen.getByText(/^Tick 41 — Frame 2\/2$/)).toBeVisible()
}

it('does not stroke a filing indicator before its recorded tick', () => {
  const lineStroked = openReplay(true)
  expect(lineStroked()).toBe(false)
})

it('strokes the filing indicator at its recorded tick in the unfiltered view', () => {
  const lineStroked = openReplay(true)
  stepToFiling()
  expect(lineStroked()).toBe(true)
})

it.each(['filing indicator', 'catalog history'] as const)(
  'withholds the previously enabled unscoped %s when the local side filter is applied',
  (layer) => {
    const lineStroked = openReplay(layer === 'filing indicator')
    stepToFiling()
    if (layer === 'catalog history') {
      expect(lineStroked()).toBe(false)
      fireEvent.click(screen.getByRole('checkbox', { name: 'Trails' }))
    }
    expect(lineStroked()).toBe(true)

    fireEvent.click(screen.getByRole('checkbox', { name: 'FOW' }))
    expect(screen.getByRole('combobox', { name: 'FOW side' })).toHaveValue('Library')
    expect(lineStroked()).toBe(false)
  },
)
