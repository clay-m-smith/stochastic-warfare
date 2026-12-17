import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { TacticalMap } from '../../../components/map/TacticalMap'
import { MAP_UNIT_STATUS, type MapUnitFrame, type TerrainData } from '../../../types/map'

const grid: TerrainData = {
  width_cells: 2, height_cells: 2, cell_size: 1, origin_easting: 0, origin_northing: 0,
  extent: [0, 0, 2, 2], land_cover: [], objectives: [],
}
const volunteer: MapUnitFrame = {
  id: 'library-helper', type: 'Volunteer', side: 'Library', x: 1, y: 1,
  domain: 0, heading: 0, status: MAP_UNIT_STATUS.ACTIVE,
}

beforeEach(() => {
  // jsdom lacks canvas painting and layout; leave playback and selection real.
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    clearRect() {}, drawImage() {}, fillRect() {}, save() {}, restore() {},
    beginPath() {}, rect() {}, closePath() {}, fill() {}, stroke() {}, moveTo() {}, lineTo() {},
  } as unknown as CanvasRenderingContext2D)
})

afterEach(() => { vi.unstubAllGlobals() })

function openRecord(record: MapUnitFrame, next?: MapUnitFrame) {
  const frames = [{ tick: 0, units: [record] }]
  if (next) frames.push({ tick: 1, units: [next] })
  render(<TacticalMap terrain={grid} frames={frames} />)
  const canvas = screen.getByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })
  // The only record on this grid is at its center.
  fireEvent.click(canvas, { clientX: canvas.width / 2, clientY: canvas.height / 2 })
  expect(screen.getByText(record.id)).toBeVisible()
}

function advance() {
  fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
  expect(screen.getByText(/Frame 2\/2$/)).toBeVisible()
}

function expectClosed(id: string) {
  expect.soft(screen.queryByText(id)).not.toBeInTheDocument()
  expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
}

it('keeps a still-present volunteer open until the user closes the details', () => {
  openRecord(volunteer, { ...volunteer })
  advance()
  expect(screen.getByText(volunteer.id)).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: 'Close unit detail' }))
  expectClosed(volunteer.id)
})

it('removes the volunteer details when the next frame contains only another volunteer', () => {
  openRecord(volunteer, { ...volunteer, id: 'library-clerk' })
  advance()
  expectClosed(volunteer.id)
})

it('removes the selected book details when its status is filtered out', () => {
  const book = { ...volunteer, id: 'discarded-book', type: 'Book', status: MAP_UNIT_STATUS.DESTROYED }
  openRecord(book)
  const filter = screen.getByRole('checkbox', { name: 'Destroyed' })
  expect(filter).toBeChecked()
  fireEvent.click(filter)
  expect(filter).not.toBeChecked()
  expectClosed(book.id)
})
