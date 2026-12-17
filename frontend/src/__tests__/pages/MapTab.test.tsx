// @vitest-environment-options {"url":"http://sw-replay.localhost/"}
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { Routes, Route, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { MapTab as OperatorMapTab } from '../../pages/runs/tabs/MapTab'
import { ReplayMapAccess } from '../../components/map/ReplayFrameError'
import type { ComponentProps } from 'react'
import { FullscreenMapPage } from '../../pages/map/FullscreenMapPage'
import { renderWithProviders } from '../helpers'
import { existingOperator, installReplayLocksFixture, mockReplayFetch } from '../replaySessionFixture'

installReplayLocksFixture()

function MapTab(props: ComponentProps<typeof OperatorMapTab>) {
  return <ReplayMapAccess runId={props.runId}><OperatorMapTab {...props} /></ReplayMapAccess>
}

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

const TERRAIN = {
  width_cells: 10,
  height_cells: 10,
  cell_size: 100,
  origin_easting: 0,
  origin_northing: 0,
  land_cover: [[0]],
  objectives: [],
  extent: [0, 0, 1000, 1000],
}

const FRAMES = {
  scope: 'PRIVILEGED_ENGINE',
  viewer_side: null,
  frames: [
    {
      scope: 'PRIVILEGED_ENGINE', viewer_side: null,
      tick: 0,
      units: [{ id: 'u1', side: 'blue', x: 100, y: 200, domain: 0, status: 0, heading: 0, type: 'tank' }],
    },
  ],
  total_frames: 1,
}

const EVENTS = { events: [], total: 0, offset: 0, limit: 100 }

function HistoryControls() {
  const location = useLocation()
  const navigate = useNavigate()
  const action = useNavigationType()
  return <>
    <output aria-label="location">{action} {location.pathname}{location.search}</output>
    <button onClick={() => navigate(-1)}>History back</button>
    <button onClick={() => navigate(1)}>History forward</button>
  </>
}

beforeEach(() => {
  vi.restoreAllMocks()
  HTMLCanvasElement.prototype.getContext = vi.fn().mockReturnValue({
    clearRect: vi.fn(), drawImage: vi.fn(), beginPath: vi.fn(),
    arc: vi.fn(), stroke: vi.fn(), fill: vi.fn(), closePath: vi.fn(),
    rect: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), fillRect: vi.fn(),
    fillText: vi.fn(), setLineDash: vi.fn(), save: vi.fn(), restore: vi.fn(),
    set fillStyle(_v: string) {}, set strokeStyle(_v: string) {},
    set lineWidth(_v: number) {}, set globalAlpha(_v: number) {},
    set font(_v: string) {}, set textAlign(_v: string) {},
  } as unknown as CanvasRenderingContext2D)
})

describe('MapTab', () => {
  it('shows loading spinner while fetching frames for a confirmed session', async () => {
    const pending = vi.fn(() => new Promise<Response>(() => {}))
    mockReplayFetch(existingOperator, pending)
    renderWithProviders(<MapTab runId="r1" />)
    await waitFor(() => expect(pending.mock.calls).toHaveLength(1))
    expect(document.querySelector('.animate-spin')).toBeInTheDocument()
  })

  it('shows empty state when no frames', async () => {
    mockReplayFetch(existingOperator, async input => {
      const path = String(input).split('?')[0]!
      const body = path.endsWith('/frames') ? { ...FRAMES, frames: [], total_frames: 0 }
        : path.endsWith('/terrain') ? TERRAIN : EVENTS
      return Response.json(body)
    })

    renderWithProviders(<><HistoryControls /><MapTab runId="r1" /></>, { route: '/runs/r1?tick=7' })
    await waitFor(() => {
      expect(screen.getByText('Map data not available for this run.')).toBeInTheDocument()
    })
    expect(screen.getByLabelText('location')).toHaveTextContent('POP /runs/r1?tick=7')
  })

  it('renders tactical map when data available', async () => {
    mockReplayFetch(existingOperator, async input => {
      const path = String(input).split('?')[0]!
      return Response.json(path.endsWith('/frames') ? FRAMES : path.endsWith('/terrain') ? TERRAIN : EVENTS)
    })

    renderWithProviders(<MapTab runId="r1" />)
    await waitFor(() => {
      const canvas = document.querySelector('canvas')
      expect(canvas).toBeInTheDocument()
    })
  })

  it('hydrates each viewer on its own frames and preserves the requested tick across history', async () => {
    const frames = { ...FRAMES, frames: [0, 600].map((tick) => ({
      scope: 'PRIVILEGED_ENGINE', viewer_side: null, tick, units: [],
    })), total_frames: 2 }
    mockReplayFetch(existingOperator, async (input) => {
      const path = String(input).split('?')[0]!
      const body = path.endsWith('/frames') ? frames : path.endsWith('/terrain') ? TERRAIN : EVENTS
      return new Response(JSON.stringify(body))
    })
    const search = '?tab=map&extra=a&tick=7&extra=b'
    renderWithProviders(<>
      <HistoryControls />
      <Routes>
        <Route path="/runs/:runId" element={<MapTab runId="r/1" result={{
          scenario: 'empty frames', seed: 1, ticks_executed: 600, duration_s: 600,
          victory: { status: 'max_ticks' }, sides: {},
        }} />} />
        <Route path="/map/:runId" element={<FullscreenMapPage />} />
      </Routes>
    </>, { route: `/runs/r%2F1${search}` })

    const location = screen.getByLabelText('location')
    const fullscreen = await screen.findByRole('link', { name: /fullscreen/i })
    expect(screen.getByLabelText('Timeline scrubber')).toHaveValue('3') // displayed tick 6
    expect(location).toHaveTextContent(`POP /runs/r%2F1${search}`)
    expect(fullscreen).toHaveAttribute('href', `/map/r%2F1${search}`)
    fireEvent.click(fullscreen)
    expect(await screen.findByLabelText('Timeline scrubber')).toHaveValue('0') // displayed tick 0
    expect(screen.getByLabelText('Timeline scrubber')).toHaveAccessibleDescription('Tick 0 — Frame 1/2 — Elapsed time unavailable')
    expect(location).toHaveTextContent(`PUSH /map/r%2F1${search}`)

    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    const committed = search.replace('tick=7', 'tick=600')
    expect(location).toHaveTextContent(`REPLACE /map/r%2F1${committed}`)
    expect(screen.getByLabelText('Timeline scrubber')).toHaveValue('1')
    fireEvent.click(screen.getByText('History back'))
    expect(location).toHaveTextContent(`POP /runs/r%2F1${search}`)
    expect(await screen.findByLabelText('Timeline scrubber')).toHaveValue('3')
    fireEvent.click(screen.getByText('History forward'))
    expect(location).toHaveTextContent(`POP /map/r%2F1${committed}`)
    expect(await screen.findByLabelText('Timeline scrubber')).toHaveValue('1')
    fireEvent.click(screen.getByRole('link', { name: /back to run/i }))
    expect(location).toHaveTextContent(`PUSH /runs/r%2F1${committed}`)

    fireEvent.change(await screen.findByLabelText('Timeline scrubber'), { target: { value: '4' } })
    expect(location).toHaveTextContent(`REPLACE /runs/r%2F1${search.replace('tick=7', 'tick=8')}`)
    fireEvent.change(screen.getByLabelText('Timeline scrubber'), { target: { value: '171' } })
    expect(location).toHaveTextContent('tick=342')
    expect(screen.getByText(/Frame 172\/301/)).toHaveTextContent(
      'Tick 342 — Estimated elapsed (run average): 00:05:42 — Recorded duration: 00:10:00',
    )
    expect(screen.getByLabelText('Timeline scrubber')).toHaveAccessibleDescription(/Estimated elapsed \(run average\): 00:05:42/)
  })

  it('exposes keyboard shortcut affordance in FullscreenMapPage header and modal', async () => {
    mockReplayFetch(existingOperator, async (input) => {
      const path = String(input).split('?')[0]!
      const body = path.endsWith('/frames') ? FRAMES : path.endsWith('/terrain') ? TERRAIN : EVENTS
      return Response.json(body)
    })
    renderWithProviders(
      <Routes>
        <Route path="/map/:runId" element={<FullscreenMapPage />} />
      </Routes>,
      { route: '/map/r1?tick=0' },
    )
    expect(await screen.findByText(/Press \? for keyboard shortcuts/i)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Keyboard shortcuts' }))
    expect(await screen.findByText('Keyboard Shortcuts')).toBeInTheDocument()
    expect(screen.getByText('Play / Pause')).toBeInTheDocument()
  })
})
