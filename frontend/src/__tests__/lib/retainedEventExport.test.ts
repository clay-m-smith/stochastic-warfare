import { afterEach, describe, expect, it, vi } from 'vitest'
import { readRetainedEventCsv } from '../../lib/retainedEventExport'
import type { EventItem, EventsResponse } from '../../types/api'

const limit = 10_000
const row: EventItem = { tick: 2, timestamp: null, event_type: 'Note', source: 'A', data: {} }
const fullPage = Array.from({ length: limit }, (_, i) => i === 0 ? { ...row, source: 'B' } : row)
const first: EventsResponse = { events: fullPage, total: limit + 2, offset: 0, limit }
const last: EventsResponse = { events: [row, { ...row, tick: 1 }], total: first.total, offset: limit, limit }

function text(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
}

function serve(...pages: unknown[]) {
  const fetch = vi.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('Unexpected request'))
  for (const page of pages) {
    fetch.mockResolvedValueOnce(new Response(JSON.stringify(page)))
  }
  return fetch
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('readRetainedEventCsv', () => {
  it('reads every unfiltered page, preserving stored order and duplicates across the boundary', async () => {
    const fetch = serve(first, last)
    const { signal } = new AbortController()
    const result = await readRetainedEventCsv('r1', signal)
    expect(result.count).toBe(first.total)
    expect(result.expectedCount).toBe(first.total)
    expect(result.blob.type).toBe('text/csv')
    await expect(text(result.blob)).resolves.toBe(
      'tick,event_type,source,data\n2,Note,B,{}' + '\n2,Note,A,{}'.repeat(limit) + '\n1,Note,A,{}',
    )
    expect(fetch.mock.calls).toEqual([
      ['/api/runs/r1/events?offset=0&limit=10000', { signal }],
      ['/api/runs/r1/events?offset=10000&limit=10000', { signal }],
    ])
  })

  it.each([0, limit])('finishes after one request for %i retained events', async (total) => {
    const events = fullPage.slice(0, total)
    const fetch = serve({ events, total, offset: 0, limit })
    const result = await readRetainedEventCsv('r1')
    expect(result.count).toBe(total)
    expect(result.expectedCount).toBe(total)
    const lines = (await text(result.blob)).split('\n')
    expect(lines[0]).toBe('tick,event_type,source,data')
    expect(lines).toHaveLength(total + 1)
    expect(fetch).toHaveBeenCalledTimes(1)
  })

  it('rejects a later transport failure instead of returning the first page', async () => {
    const failure = new Error('Connection interrupted')
    const fetch = serve(first).mockRejectedValueOnce(failure)
    await expect(readRetainedEventCsv('r1')).rejects.toBe(failure)
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it.each([
    ['changed total', { ...last, total: limit + 3 }],
    ['wrong offset', { ...last, offset: 0 }],
    ['wrong limit', { ...last, limit: 2 }],
    ['short page', { ...last, events: [row] }],
    ['empty page', { ...last, events: [] }],
    ['extra row', { ...last, events: [row, row, row] }],
    ['non-array events', { ...last, events: { length: 2 } }],
  ])('rejects a later page with %s', async (_reason, badPage) => {
    const fetch = serve(first, badPage)
    await expect(readRetainedEventCsv('r1')).rejects.toThrow()
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it.each([-1, 0.5, Number.MAX_SAFE_INTEGER + 1, undefined])('rejects invalid total %s', async (total) => {
    const fetch = serve({ events: [], total, offset: 0, limit })
    await expect(readRetainedEventCsv('r1')).rejects.toThrow(/total/i)
    expect(fetch).toHaveBeenCalledTimes(1)
  })

  it('rejects malformed event rows inside a page instead of exporting corrupt CSV', async () => {
    const fetch = serve({
      events: [{ tick: 'bad', timestamp: null, event_type: 'Note', source: 'A', data: {} }],
      total: 1,
      offset: 0,
      limit,
    })
    await expect(readRetainedEventCsv('r1')).rejects.toThrow(/Malformed retained event row at index 0/i)
    expect(fetch).toHaveBeenCalledTimes(1)
  })
})
