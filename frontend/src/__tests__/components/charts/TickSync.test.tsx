import { describe, it, expect, vi, beforeEach } from 'vitest'
import { transferableAbortController } from 'node:util'
import { act, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { createMemoryRouter, MemoryRouter, RouterProvider, useLocation, useNavigationType, useParams } from 'react-router-dom'
import { renderWithProviders } from '../../helpers'
import { ChartsTab } from '../../../pages/runs/tabs/ChartsTab'
import type { RunResult } from '../../../types/api'
import { createReplayLocationReader, parseReplayTick, ReplayLocationReader, useReplayCursor } from '../../../hooks/useReplayCursor'
import { usePlayback } from '../../../hooks/usePlayback'

const clickPoint = { x: 2.25 as unknown }
// Mock react-plotly.js
vi.mock('react-plotly.js', () => ({
  default: (props: Record<string, unknown>) => {
    const { data, layout, onClick } = props as {
      data: unknown[]
      layout: Record<string, unknown>
      onClick?: (e: unknown) => void
    }
    return (
      <div
        data-testid="mock-plot"
        data-layout={JSON.stringify(layout)}
        data-has-onclick={onClick ? 'true' : 'false'}
        onClick={() => {
          if (onClick) {
            onClick({ points: [{ x: clickPoint.x, y: 5 }] })
          }
        }}
      >
        Plot ({(data as unknown[]).length} traces)
      </div>
    )
  },
}))

beforeEach(() => {
  vi.restoreAllMocks()
  clickPoint.x = 2.25
  // Mock fetch for events endpoint
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    if (!String(input).includes('/events')) return new Response('null')
    return new Response(
      JSON.stringify({
        events: [
          { tick: 0, event_type: 'UnitDestroyedEvent', source: 'unit-r1', data: { unit_id: 'r1', side: 'red', unit_type: 'tank' } },
          { tick: 5, event_type: 'EngagementResolvedEvent', source: 'combat', data: { attacker: 'b1', target: 'r1', hit: true, weapon: 'M256' } },
        ],
        total: 2,
        offset: 0,
        limit: 10000,
      }),
      { status: 200 },
    )
  })
})

const RESULT: RunResult = {
  scenario: 'test',
  seed: 42,
  ticks_executed: 100,
  duration_s: 5.0,
  victory: { status: 'max_ticks' },
  sides: {
    blue: { total: 5, active: 4, disabled: 0, destroyed: 1 },
    red: { total: 5, active: 3, disabled: 0, destroyed: 2 },
  },
}

function LocationReadout() {
  const location = useLocation()
  const action = useNavigationType()
  return <output aria-label="location">{action} {location.search}</output>
}

const frames = [6, 8, 8, 10].map((tick) => ({ tick }))
function CursorProbe() {
  const { runId } = useParams()
  const cursor = useReplayCursor(runId)
  const { currentFrame, seekTo } = usePlayback(frames, cursor)
  return <>
    <output aria-label="frame">{currentFrame}</output>
    {frames.map((_, i) => <button key={i} onClick={() => seekTo(i)}>frame {i}</button>)}
  </>
}

function mockHostAbortController() {
  // Data router constructs a host Request; its signal must be in that realm.
  return vi.spyOn(globalThis, 'AbortController').mockImplementation(
    function () { return transferableAbortController() },
  )
}

function renderCursorProbe() {
  const controller = mockHostAbortController()
  const router = createMemoryRouter([{ path: '/runs/:runId', element: <CursorProbe /> }], {
    initialEntries: [{ pathname: '/runs/a', search: '?tick=6&tag=keep', hash: '#view', state: { tag: 'kept' } }],
  })
  const readLocation = createReplayLocationReader(router)
  render(
    <ReplayLocationReader.Provider value={readLocation}>
      <RouterProvider router={router} />
    </ReplayLocationReader.Provider>,
  )
  return {
    router,
    seek: (i: number) => screen.getByRole('button', { name: `frame ${i}` }).click(),
    dispose: () => { router.dispose(); controller.mockRestore() },
  }
}

describe('TickSync', () => {
  it('all charts receive onClick handler', async () => {
    renderWithProviders(<ChartsTab runId="run1" result={RESULT} />, { route: '/runs/run1?tab=charts' })

    const plots = await screen.findAllByTestId('mock-plot')
    expect(plots.length).toBeGreaterThanOrEqual(1)

    for (const plot of plots) {
      expect(plot.getAttribute('data-has-onclick')).toBe('true')
    }
  })

  it('all charts receive shapes in layout when tick is set', async () => {
    renderWithProviders(<ChartsTab runId="run1" result={RESULT} />, { route: '/runs/run1?tab=charts&tick=50' })

    const plots = await screen.findAllByTestId('mock-plot')
    expect(plots.length).toBeGreaterThanOrEqual(1)

    for (const plot of plots) {
      const layout = JSON.parse(plot.getAttribute('data-layout') || '{}')
      expect(layout.shapes).toBeDefined()
      expect(layout.shapes.length).toBe(1)
      // tick=50, dt=5.0/100=0.05, so time_s = 50*0.05 = 2.5
      expect(layout.shapes[0].x0).toBe(2.5)
    }
  })

  it('charts have no shapes when no tick is set', async () => {
    renderWithProviders(<ChartsTab runId="run1" result={RESULT} />, { route: '/runs/run1?tab=charts' })

    const plots = await screen.findAllByTestId('mock-plot')
    expect(plots.length).toBeGreaterThanOrEqual(1)

    for (const plot of plots) {
      const layout = JSON.parse(plot.getAttribute('data-layout') || '{}')
      if (layout.shapes) {
        expect(layout.shapes).toHaveLength(0)
      }
    }
  })

  it('replaces only the cursor using the chart display scale', async () => {
    renderWithProviders(
      <><ChartsTab runId="run1" result={RESULT} /><LocationReadout /></>,
      { route: '/runs/run1?tab=charts&tag=x' },
    )

    const plots = await screen.findAllByTestId('mock-plot')
    for (const x of [NaN, Infinity, -0.001, '2.25', Number.MAX_VALUE]) {
      clickPoint.x = x
      fireEvent.click(plots[0]!)
      expect(screen.getByLabelText('location')).toHaveTextContent('POP ?tab=charts&tag=x')
    }
    clickPoint.x = 2.25
    fireEvent.click(plots[0]!)
    expect(screen.getByLabelText('location')).toHaveTextContent('REPLACE ?tab=charts&tag=x&tick=45')
    expect(JSON.parse(plots[0]!.getAttribute('data-layout')!).shapes[0].x0).toBe(2.25)
  })

  it('marks the requested tick on a tick axis without navigating on invalid coordinates', async () => {
    vi.mocked(fetch).mockImplementation(async (input) => Response.json(String(input).includes('/events')
      ? { events: [{ tick: 3, event_type: 'CardFiled', source: 'desk', data: {} }], total: 1 } : null))
    renderWithProviders(<>
      <ChartsTab runId="run1" result={{ ...RESULT, duration_s: 0 }} />
      <LocationReadout />
    </>, { route: '/runs/run1?tick=3' })
    const [plot] = await screen.findAllByTestId('mock-plot')
    const layout = JSON.parse(plot!.getAttribute('data-layout')!)
    expect(layout.xaxis.title.text).toBe('Tick')
    expect(layout.shapes).toMatchObject([{ x0: 3, x1: 3 }])
    expect(screen.getByLabelText('location')).toHaveTextContent('POP ?tick=3')
    for (const x of [undefined, NaN, Infinity, -1, 2.25, '3', Number.MAX_SAFE_INTEGER + 1]) {
      clickPoint.x = x
      fireEvent.click(plot!)
      expect(screen.getByLabelText('location')).toHaveTextContent('POP ?tick=3')
    }
  })

  it('recognizes only a single unsigned safe decimal tick', () => {
    const tick = (query: string) => parseReplayTick(new URLSearchParams(query))
    for (const invalid of ['', 'tick=', 'tick=1&tick=1', 'tick=%201', 'tick=1e1', 'tick=2.1',
      'tick=-1', 'tick=%2B1', 'tick=0x10', 'tick=NaN', 'tick=9007199254740992']) {
      expect(tick(invalid)).toBeNull()
    }
    expect(tick('tick=0')).toBe(0)
    expect(tick('tick=9007199254740991')).toBe(Number.MAX_SAFE_INTEGER)
  })

  it('rejects a delayed cursor commit after the run changes', () => {
    const { result, rerender } = renderHook((runId) => useReplayCursor(runId), {
      initialProps: 'first', wrapper: MemoryRouter,
    })
    const staleCommit = result.current.commitTick
    rerender('second')
    act(() => { staleCommit(20) })
    expect(result.current.requestedTick).toBeNull()
    act(() => { result.current.commitTick(7) })
    expect(result.current.requestedTick).toBe(7)
  })

  it.each([3, 0])('settles the last same-turn selection at frame %i', async (last) => {
    const { router, seek, dispose } = renderCursorProbe()
    try {
      await act(async () => {
        seek(1)
        expect(screen.getByLabelText('frame')).toHaveTextContent('0')
        seek(last)
      })
      expect(router.state.location.search).toBe(`?tick=${frames[last]!.tick}&tag=keep`)
      expect(router.state.location.hash).toBe('#view')
      expect(router.state.location.state).toEqual({ tag: 'kept' })
      expect(screen.getByLabelText('frame')).toHaveTextContent(String(last))
    } finally {
      dispose()
    }
  })

  it.each([
    { external: false, last: 3, tick: '10' },
    { external: false, last: 0, tick: '6' },
    { external: false, last: 2, tick: '8' },
    { external: true, last: 3, tick: '8' },
  ])('settles frame $last during local replace delivery (external=$external)', async ({ external, last, tick }) => {
    const { router, seek, dispose } = renderCursorProbe()
    let delivered = false
    let externalKey: string | undefined
    const unsubscribe = router.subscribe(({ location }) => {
      if (!delivered && location.search === '?tick=8&tag=keep') {
        delivered = true
        if (external) {
          // Same URL and state, but this extra key was not issued by playback.
          const { pathname, search, hash, state } = location
          void router.navigate({ pathname, search, hash }, { replace: true, state })
          externalKey = router.state.location.key
          expect(externalKey).not.toBe(location.key)
        }
        // The router already moved; React still presents the outgoing controls.
        seek(last)
      }
    })
    try {
      await act(async () => { seek(1) })
      expect(delivered).toBe(true)
      const actualTick = new URLSearchParams(router.state.location.search).get('tick')
      const index = Number(screen.getByLabelText('frame').textContent)
      expect(String(frames[index]!.tick)).toBe(actualTick)
      if (external) expect(router.state.location.key).toBe(externalKey)
      expect(actualTick).toBe(tick)
      expect(index).toBe(external ? 1 : last)
      expect(router.state.location.hash).toBe('#view')
      expect(router.state.location.state).toEqual({ tag: 'kept' })
    } finally {
      unsubscribe()
      dispose()
    }
  })

  it('hydrates a same-URL external replacement despite stale duplicate selections', async () => {
    const { router, seek, dispose } = renderCursorProbe()
    try {
      await act(async () => { seek(2) })
      expect(router.state.historyAction).toBe('REPLACE')
      expect(screen.getByLabelText('frame')).toHaveTextContent('2')
      // Same run, same URL, different key. A rejected duplicate selection
      // must not keep index 2 instead of hydrating the external entry to 1.
      let externalKey: string | undefined
      await act(async () => {
        seek(3)
        const external = router.navigate('/runs/a?tick=8&tag=keep#view', { replace: true })
        externalKey = router.state.location.key
        seek(3)
        seek(2)
        await external
      })
      expect(router.state.location.key).toBe(externalKey)
      expect(router.state.location.search).toBe('?tick=8&tag=keep')
      expect(screen.getByLabelText('frame')).toHaveTextContent('1')
    } finally {
      dispose()
    }
  })

  it('does not replace a Back destination before React commits the new location', async () => {
    const controller = mockHostAbortController()
    function ReplayButton() {
      const { runId } = useParams()
      const { commitTick } = useReplayCursor(runId)
      return <button onClick={() => commitTick(99)}>{runId}</button>
    }
    const router = createMemoryRouter([{ path: '/runs/:runId', element: <ReplayButton /> }], {
      initialEntries: ['/runs/first?tick=2&tag=keep', '/runs/second?tick=8&tag=old'],
    })
    const readLocation = createReplayLocationReader(router)
    render(
      <ReplayLocationReader.Provider value={readLocation}>
        <RouterProvider router={router} />
      </ReplayLocationReader.Provider>,
    )
    const outgoingButton = screen.getByRole('button', { name: 'second' })
    let delivered = false
    const unsubscribe = router.subscribe(({ location }) => {
      if (!delivered && location.pathname === '/runs/first') {
        delivered = true
        outgoingButton.click()
      }
    })
    try {
      await act(async () => { await router.navigate(-1) })
      expect(delivered).toBe(true)
      expect(router.state.location.pathname).toBe('/runs/first')
      expect(router.state.location.search).toBe('?tick=2&tag=keep')
    } finally {
      unsubscribe()
      router.dispose()
      controller.mockRestore()
    }
  })
})
