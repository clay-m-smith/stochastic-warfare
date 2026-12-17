import { createElement } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, expectTypeOf, it, vi } from 'vitest'
import { useRunFrames } from '../../hooks/useMap'
import type { FramesData, PrivilegedFramesData, RunFramesParams, SideFowFramesData } from '../../types/map'

const PRIVILEGED_FRAMES: PrivilegedFramesData = {
  scope: 'PRIVILEGED_ENGINE',
  viewer_side: null,
  frames: [],
  total_frames: 0,
}

const SIDE_FOW_FRAMES: SideFowFramesData = {
  scope: 'SIDE_FOW',
  viewer_side: 'Desk',
  frames: [{
    scope: 'SIDE_FOW', viewer_side: 'Desk', tick: 1,
    units: [{ id: 'book', side: 'Desk', x: 0, y: 0, status: 0, domain: 0, heading: 0, type: 'book' }],
    detected: {}, targeting: [], targeting_outcomes: [], tracks: [], side_targeting: [], side_targeting_outcomes: [],
  }],
  total_frames: 1,
}

function createWrapper(queryClient: QueryClient) {
  return ({ children }: { children: React.ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children)
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('useRunFrames', () => {
  it('reads by request intent, not by the scope of an earlier response', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('Unexpected read'))
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const wrapper = createWrapper(queryClient)
    const range = { start_tick: 1, end_tick: 2 }
    const library: SideFowFramesData = { ...SIDE_FOW_FRAMES, viewer_side: 'Library', frames: [], total_frames: 0 }
    const cases: [string, RunFramesParams | undefined, string, FramesData][] = [
      ['r1', undefined, '', SIDE_FOW_FRAMES],
      ['r1', { scope: 'PRIVILEGED_ENGINE' }, '?scope=PRIVILEGED_ENGINE', PRIVILEGED_FRAMES],
      ['r1', range, '?start_tick=1&end_tick=2', SIDE_FOW_FRAMES],
      ['r1', { ...range, scope: 'PRIVILEGED_ENGINE' }, '?start_tick=1&end_tick=2&scope=PRIVILEGED_ENGINE', PRIVILEGED_FRAMES],
      ['r1', { scope: 'SIDE_FOW', side: 'Desk' }, '?scope=SIDE_FOW&side=Desk', SIDE_FOW_FRAMES],
      ['r1', { scope: 'SIDE_FOW', side: 'Library' }, '?scope=SIDE_FOW&side=Library', library],
      ['r2', undefined, '', PRIVILEGED_FRAMES],
    ]
    for (const [i, [runId, params, query, reply]] of cases.entries()) {
      fetch.mockResolvedValueOnce(new Response(JSON.stringify(reply)))
      const read = renderHook(() => useRunFrames(runId, params), { wrapper })
      await waitFor(() => expect(read.result.current.isSuccess).toBe(true))
      expect(fetch).toHaveBeenNthCalledWith(i + 1, `/api/runs/${runId}/frames${query}`)
      expect(read.result.current.data).toEqual(reply)
      read.unmount()
    }
    const cached = renderHook(() => useRunFrames('r1'), { wrapper })
    expectTypeOf(cached.result.current.data).toEqualTypeOf<FramesData | undefined>()
    expect(cached.result.current.data).toEqual(SIDE_FOW_FRAMES)
    expect(fetch).toHaveBeenCalledTimes(cases.length)
  })

  it('does not publish a different side as a successful narrow query', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(SIDE_FOW_FRAMES)))
    const wrapper = createWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
    const read = renderHook(() => useRunFrames('r1', { scope: 'SIDE_FOW', side: 'Library' }), { wrapper })
    await waitFor(() => expect(read.result.current.isError).toBe(true))
    expect(read.result.current.data).toBeUndefined()
    expect(fetch.mock.calls).toEqual([['/api/runs/r1/frames?scope=SIDE_FOW&side=Library']])
  })

  it('rejects malformed request intent even with a warm implicit page', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(PRIVILEGED_FRAMES)),
    )
    const wrapper = createWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }))
    const valid = renderHook(() => useRunFrames('index'), { wrapper })
    await waitFor(() => expect(valid.result.current.isSuccess).toBe(true))
    valid.unmount()
    for (const params of [{ scope: NaN }, { scope: null }, { side: 'Library' }, { start_tick: NaN }]) {
      const malformed = renderHook(() => useRunFrames('index', params as unknown as RunFramesParams), { wrapper })
      await waitFor(() => expect(malformed.result.current.isError).toBe(true))
      expect(malformed.result.current.data).toBeUndefined()
      malformed.unmount()
    }
    expect(fetch.mock.calls).toEqual([['/api/runs/index/frames']])
  })
})
