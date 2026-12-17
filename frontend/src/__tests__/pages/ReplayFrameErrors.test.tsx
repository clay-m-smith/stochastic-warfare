// @vitest-environment-options {"url":"http://sw-replay.localhost/"}
import { QueryCache } from '@tanstack/react-query'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FullscreenMapPage } from '../../pages/map/FullscreenMapPage'
import { RunDetailPage } from '../../pages/runs/RunDetailPage'
import { renderWithProviders } from '../helpers'
import { existingOperator, installReplayLocksFixture, mockReplayFetch, operatorStatus } from '../replaySessionFixture'

const grid = {
  width_cells: 2, height_cells: 2, cell_size: 1, origin_easting: 0, origin_northing: 0,
  extent: [0, 0, 2, 2], land_cover: [], objectives: [],
}
const scope = { scope: 'PRIVILEGED_ENGINE', viewer_side: null }
const side = { scope: 'SIDE_FOW', viewer_side: 'Desk' }
const card = { id: 'index-card', type: 'Receipt', side: 'Desk', x: 1, y: 1, domain: 0, status: 0, heading: 0 }
const cardFrame = {
  ...scope, tick: 0, units: [card], detected: {}, tracks: [], targeting: [], targeting_outcomes: [],
  side_targeting: [], side_targeting_outcomes: [],
}
const framesUrl = '/api/runs/desk/frames?scope=PRIVILEGED_ENGINE'
const auxUrls = ['/api/runs/desk/terrain', '/api/runs/desk/events?limit=10000']
const diagnostic = 'internal fixture diagnostic'
const deniedMessage = 'Replay frames are restricted or unavailable.'
const failureMessage = 'Unable to load replay frames.'
const emptyMessage = 'Map data not available for this run.'

function mountViewer(
  route: string,
  respondToFrames: () => Response | Promise<Response>,
  session: (method: string) => Response | Promise<Response> = existingOperator,
  respondToEvents: () => Response | Promise<Response> = () => Response.json({ events: [], total: 0, offset: 0, limit: 10000 }),
) {
  const urls: string[] = []
  mockReplayFetch(session, async input => {
    const url = String(input)
    // The real embedded route first loads ordinary run metadata, not the replay.
    if (url === '/api/runs/desk') return Response.json({
      run_id: 'desk', scenario_name: 'Filing desk', status: 'completed', result: null,
      seed: 1, max_ticks: 1, created_at: '2026-01-01T00:00:00Z', completed_at: null,
    })
    urls.push(url)
    switch (url) {
      case framesUrl: return respondToFrames()
      case '/api/runs/desk/terrain': return Response.json(grid)
      case '/api/runs/desk/events?limit=10000': return respondToEvents()
      default: throw new Error(`Unexpected fixture request: ${url}`)
    }
  })
  renderWithProviders(
    <Routes>
      <Route path="/runs/:runId" element={<RunDetailPage />} />
      <Route path="/map/:runId" element={<FullscreenMapPage />} />
    </Routes>,
    { route },
  )
  return { urls }
}

installReplayLocksFixture()
beforeEach(() => {
  // jsdom has no layout or canvas painting; keep the real selection and query lifecycles.
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

describe.each(['/runs/desk?tab=map', '/map/desk'])('replay frame results at %s', route => {
  it('offers only granted sides and never mounts unscoped readers for a player', async () => {
    const urls: string[] = []
    let sides = ['Desk', 'Library']
    mockReplayFetch(() => Response.json({
      authenticated: true, role: 'player', session_tag: 'player-test', sides,
      expires_at: new Date(Date.now() + 600_000).toISOString(),
    }), async input => {
      const url = String(input)
      urls.push(url)
      if (url !== '/api/runs/desk/frames?scope=SIDE_FOW&side=Desk') throw new Error('Unexpected unscoped read')
      if (urls.length === 1) return new Response(null, { status: 503 })
      return Response.json({ ...side, frames: [{ ...cardFrame, ...side }], total_frames: 1 })
    })
    renderWithProviders(<Routes>
      <Route path="/runs/:runId" element={<RunDetailPage />} /><Route path="/map/:runId" element={<FullscreenMapPage />} />
    </Routes>, { route })
    const select = await screen.findByLabelText('Granted side')
    expect(urls).toEqual([])
    fireEvent.change(select, { target: { value: 'Desk' } })
    expect(await screen.findByRole('alert')).toHaveTextContent('Unable to load replay frames')
    expect(screen.queryByRole('region', { name: 'Authorized replay map' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('region', { name: 'Authorized replay map' })).toBeVisible()
    expect(screen.getByRole('list', { name: 'Own units at this tick' })).toHaveTextContent(card.id)
    fireEvent.focus(window)
    await waitFor(() => expect(urls).toHaveLength(3))
    expect(await screen.findByRole('region', { name: 'Authorized replay map' })).toBeVisible()
    expect(screen.getByLabelText('Granted side')).toHaveValue('Desk')
    sides = []
    fireEvent.focus(window)
    expect(await screen.findByRole('alert')).toHaveTextContent('No side is granted')
    expect(screen.queryByText(card.id, { exact: false })).not.toBeInTheDocument()
    expect(urls).toEqual(Array(3).fill('/api/runs/desk/frames?scope=SIDE_FOW&side=Desk'))
  })

  it('clears selected unit and opaque track state when a multi-side player switches granted sides', async () => {
    const urls: string[] = []
    const deskTrack = {
      track_id: 'fow-track-0001',
      reporting_side: 'Desk',
      easting_m: 20,
      northing_m: 30,
      velocity_east_mps: 0,
      velocity_north_mps: 0,
      position_uncertainty_m: 10,
      status: 'CONFIRMED',
      identification_level: 'DETECTED',
      domain_estimate: 'GROUND',
      type_estimate: null,
      specific_estimate: null,
      confidence: 0.75,
      first_detected_time_s: 0,
      last_sensor_contact_time_s: 5,
    }
    const libraryUnit = { ...card, id: 'library-unit', side: 'Library' }
    mockReplayFetch(() => Response.json({
      authenticated: true, role: 'player', session_tag: 'multi-side-player', sides: ['Desk', 'Library'],
      expires_at: new Date(Date.now() + 600_000).toISOString(),
    }), async input => {
      const url = String(input)
      urls.push(url)
      if (url === '/api/runs/desk/frames?scope=SIDE_FOW&side=Desk') {
        return Response.json({
          ...side,
          frames: [{ ...cardFrame, ...side, detected: { Desk: ['fow-track-0001'] }, tracks: [deskTrack] }],
          total_frames: 1,
        })
      }
      if (url === '/api/runs/desk/frames?scope=SIDE_FOW&side=Library') {
        return Response.json({
          scope: 'SIDE_FOW',
          viewer_side: 'Library',
          frames: [{ ...cardFrame, scope: 'SIDE_FOW', viewer_side: 'Library', units: [libraryUnit], detected: { Library: [] }, tracks: [] }],
          total_frames: 1,
        })
      }
      throw new Error(`Unexpected unscoped read: ${url}`)
    })
    renderWithProviders(<Routes>
      <Route path="/runs/:runId" element={<RunDetailPage />} /><Route path="/map/:runId" element={<FullscreenMapPage />} />
    </Routes>, { route })

    const select = await screen.findByLabelText('Granted side')
    fireEvent.change(select, { target: { value: 'Desk' } })
    fireEvent.click(await screen.findByRole('button', { name: 'fow-track-0001' }))
    expect(screen.getByTestId('track-sidebar')).toHaveTextContent('fow-track-0001')

    fireEvent.change(select, { target: { value: 'Library' } })
    expect(await screen.findByRole('button', { name: 'library-unit' })).toBeVisible()
    expect(screen.queryByTestId('track-sidebar')).not.toBeInTheDocument()
    expect(screen.queryByText('fow-track-0001')).not.toBeInTheDocument()
    expect(screen.queryByText(card.id)).not.toBeInTheDocument()
    expect(urls).toEqual([
      '/api/runs/desk/frames?scope=SIDE_FOW&side=Desk',
      '/api/runs/desk/frames?scope=SIDE_FOW&side=Library',
    ])
  })
  it('keeps authorized retained-frame playback when event evidence fails', async () => {
    mountViewer(route, () => Response.json({
      ...scope, frames: [cardFrame, { ...cardFrame, tick: 4 }], total_frames: 2,
    }), existingOperator, () => new Response(null, { status: 503 }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Showing recorded frames only')
    expect(screen.getByRole('application', { name: 'Tactical map' })).toBeInTheDocument()
    expect(screen.getByLabelText('Timeline scrubber')).toHaveAttribute('max', '1')
    fireEvent.click(screen.getByRole('button', { name: 'Step forward' }))
    expect(screen.getByText(/^Tick 4 —/)).toBeVisible()
  })
  it('the replay viewer reads nothing until the paired session is confirmed, and withdraws the selected record on logout', async () => {
    let confirm!: (response: Response) => void
    const confirmation = new Promise<Response>(resolve => { confirm = resolve })
    const session = vi.fn<(method: string) => Promise<Response> | Response>()
      .mockImplementationOnce(() => Response.json({ authenticated: false }))
      .mockImplementationOnce(() => operatorStatus())
      .mockReturnValueOnce(confirmation)
      .mockImplementationOnce(() => new Response(null, { status: 204 }))
    const { urls } = mountViewer(route, () => Response.json({
      ...scope, frames: [cardFrame], total_frames: 1,
    }), session)
    const input = await screen.findByLabelText('Pairing code')
    expect(session.mock.calls).toEqual([['GET']])
    expect(urls).toEqual([])
    expect(screen.queryByRole('application')).not.toBeInTheDocument()
    fireEvent.change(input, { target: { value: 'fixture-form-value' } })
    fireEvent.click(screen.getByRole('button', { name: 'Sign in to replay' }))
    await waitFor(() => expect(session.mock.calls).toEqual([['GET'], ['POST'], ['GET']]))
    expect(urls).toEqual([])
    await act(async () => { confirm(operatorStatus()) })

    const canvas = await screen.findByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })
    expect(urls[0]).toBe(framesUrl)
    expect(urls.slice(1).sort()).toEqual([...auxUrls].sort())
    fireEvent.click(canvas, { clientX: canvas.width / 2, clientY: canvas.height / 2 })
    expect(screen.getByText(card.id)).toBeVisible()
    const reads = [...urls]
    fireEvent.click(screen.getByRole('button', { name: 'Sign out of replay' }))
    expect(screen.queryByRole('application')).not.toBeInTheDocument()
    expect(screen.queryByText(card.id)).not.toBeInTheDocument()
    expect(await screen.findByLabelText('Pairing code')).toBeVisible()
    expect(session.mock.calls).toEqual([['GET'], ['POST'], ['GET'], ['DELETE']])
    expect(urls).toEqual(reads)
  })

  it.each([
    ['401', () => Response.json({ detail: diagnostic }, { status: 401 }), deniedMessage],
    ['403', () => Response.json({ detail: diagnostic }, { status: 403 }), deniedMessage],
    ['server error', () => Response.json({ detail: diagnostic }, { status: 503 }), failureMessage],
    ['invalid JSON', () => new Response('{'), failureMessage],
    ['invalid envelope', () => Response.json({ frames: [], total_frames: 0 }), failureMessage],
    ['missing frame records', () => Response.json({
      ...scope, frames: [{ ...scope, tick: 0 }], total_frames: 1,
    }), failureMessage],
  ] as const)('distinguishes %s from legitimate empty frames', async (_, response, message) => {
    const { urls } = mountViewer(route, response)
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(screen.queryByText(emptyMessage)).not.toBeInTheDocument()
    expect(screen.queryByText(diagnostic, { exact: false })).not.toBeInTheDocument()
    expect(screen.queryByRole('application')).not.toBeInTheDocument()
    expect(urls).toEqual([framesUrl])
  })

  it('does not fetch unscoped terrain or events while waiting for frames', async () => {
    const { urls } = mountViewer(route, () => new Promise<Response>(() => {}))
    await waitFor(() => expect(urls).toEqual([framesUrl]))
    expect(document.querySelector('.animate-spin')).toBeInTheDocument()
    expect(urls).toEqual([framesUrl])
  })

  it('rejects a side reply to the operator request without fetching or displaying unrestricted overlays', async () => {
    const { urls } = mountViewer(route, () => Response.json({
      ...side, frames: [{ ...cardFrame, ...side }], total_frames: 1,
    }))
    expect(await screen.findByRole('alert')).toHaveTextContent(failureMessage)
    expect(screen.queryByRole('application')).not.toBeInTheDocument()
    expect(screen.queryByText(card.id)).not.toBeInTheDocument()
    expect(urls).toEqual([framesUrl])
  })

  it('preserves the empty state on successful reads with no frames', async () => {
    const { urls } = mountViewer(route, () => Response.json({ ...scope, frames: [], total_frames: 0 }))
    expect(await screen.findByText(emptyMessage)).toBeVisible()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(urls).toEqual([framesUrl])
  })

  it('removes the map and selected card when a refetch is denied', async () => {
    const response = vi.fn()
      .mockReturnValueOnce(Response.json({
        ...scope, frames: [cardFrame], total_frames: 1,
      }))
      .mockImplementation(() => Response.json({ detail: diagnostic }, { status: 403 }))
    // Observe (do not replace) the client actually used to build the mounted query.
    const build = vi.spyOn(QueryCache.prototype, 'build')
    const { urls } = mountViewer(route, response)
    const canvas = await screen.findByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })
    fireEvent.click(canvas, { clientX: canvas.width / 2, clientY: canvas.height / 2 })
    expect(screen.getByText(card.id)).toBeVisible()
    expect(urls[0]).toBe(framesUrl)
    expect([...urls.slice(1)].sort()).toEqual([...auxUrls].sort())

    const beforeRefetch = [...urls]
    const queryClient = build.mock.calls.find(([, opts]) => opts.queryKey?.[2] === 'frames')?.[0]
    expect(queryClient).toBeDefined()
    await act(async () => {
      await queryClient!.refetchQueries({ type: 'active', queryKey: ['runs', 'desk', 'frames'] })
    })

    expect(await screen.findByRole('alert')).toHaveTextContent(deniedMessage)
    expect(screen.queryByText(diagnostic, { exact: false })).not.toBeInTheDocument()
    expect(screen.queryByRole('application')).not.toBeInTheDocument()
    expect(screen.queryByText(card.id)).not.toBeInTheDocument()
    expect(screen.queryByTestId('unit-sidebar')).not.toBeInTheDocument()
    expect(urls).toEqual([...beforeRefetch, framesUrl])
  })
})

it('withdraws on a stalled grant check and recovers automatically from fresh grants', async () => {
  vi.useFakeTimers()
  const active = () => Response.json({
    authenticated: true, role: 'player', session_tag: 'temporary', sides: ['Desk'],
    expires_at: new Date(Date.now() + 600_000).toISOString(),
  })
  const stalled = () => new Promise<Response>(() => {})
  mockReplayFetch(vi.fn().mockImplementationOnce(active).mockImplementationOnce(stalled).mockImplementationOnce(stalled)
    .mockImplementation(active), async input => {
    expect(String(input)).toBe('/api/runs/desk/frames?scope=SIDE_FOW&side=Desk')
    return Response.json({ ...side, frames: [{ ...cardFrame, ...side }], total_frames: 1 })
  })
  renderWithProviders(<Routes><Route path="/map/:runId" element={<FullscreenMapPage />} /></Routes>, { route: '/map/desk' })
  const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  await vi.waitFor(async () => {
    await advance(1)
    expect(screen.getByRole('region', { name: 'Authorized replay map' })).toBeVisible()
  })
  await advance(5_000)
  await advance(4_000)
  expect(screen.getByRole('alert')).toHaveTextContent('Cannot verify the replay session')
  expect(screen.queryByRole('region', { name: 'Authorized replay map' })).not.toBeInTheDocument()
  expect(screen.queryByText(card.id, { exact: false })).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Retry session check' }))
  expect(screen.getByRole('status')).toHaveTextContent('Checking replay session')
  await advance(4_000)
  expect(screen.getByRole('alert')).toHaveTextContent('Cannot verify the replay session')
  await advance(5_000)
  await vi.waitFor(async () => {
    await advance(1)
    expect(screen.getByRole('region', { name: 'Authorized replay map' })).toBeVisible()
  })
})

it('retires the selected record on a quiet session replacement and hides the new map at expiry', async () => {
  vi.useFakeTimers()
  const session = vi.fn().mockImplementationOnce(() => operatorStatus())
    .mockImplementationOnce(() => operatorStatus('replacement', 30_000))
  const frameFor = (id: string) => Response.json({
    ...scope, frames: [{ ...cardFrame, units: [{ ...card, id }] }], total_frames: 1,
  })
  let resolveReplacement!: (value: Response) => void
  const replacement = new Promise<Response>(resolve => { resolveReplacement = resolve })
  const frames = vi.fn().mockImplementationOnce(() => frameFor(card.id)).mockReturnValueOnce(replacement)
  const { urls } = mountViewer('/map/desk', frames, session)
  const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  async function selectCard() {
    // Deliver React Query's notifications for frames and the dependent terrain reader.
    const canvas = await vi.waitFor(async () => {
      await advance(1)
      return screen.getByRole<HTMLCanvasElement>('application', { name: 'Tactical map' })
    })
    fireEvent.click(canvas, { clientX: canvas.width / 2, clientY: canvas.height / 2 })
  }
  await selectCard()
  expect(screen.getByText(card.id)).toBeVisible()
  const reads = [...urls]
  await advance(60_000)
  expect(session.mock.calls).toEqual([['GET'], ['GET']])
  expect(screen.queryByText(card.id)).not.toBeInTheDocument()
  expect(screen.queryByRole('application')).not.toBeInTheDocument()
  expect(urls).toEqual([...reads, framesUrl])
  await act(async () => { resolveReplacement(frameFor('replacement-card')) })
  await selectCard()
  expect(screen.getByText('replacement-card')).toBeVisible()
  expect(screen.queryByText(card.id)).not.toBeInTheDocument()
  expect(urls.slice(reads.length + 1).sort()).toEqual([...auxUrls].sort())
  const beforeExpiry = [...urls]
  await advance(30_000)
  expect(screen.getByRole('alert')).toHaveTextContent('Replay session expired.')
  expect(screen.getByLabelText('Pairing code')).toBeVisible()
  expect(screen.queryByRole('application')).not.toBeInTheDocument()
  expect(screen.queryByText('replacement-card')).not.toBeInTheDocument()
  expect(urls).toEqual(beforeExpiry)
})
