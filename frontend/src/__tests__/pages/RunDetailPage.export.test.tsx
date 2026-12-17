import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { Link, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import * as runs from '../../api/runs'
import { RunDetailPage } from '../../pages/runs/RunDetailPage'
import type { EventsResponse, RunDetail } from '../../types/api'
import { renderWithProviders } from '../helpers'

vi.mock('../../pages/runs/tabs/ResultsTab', () => ({ ResultsTab: () => null }))

const row = { tick: 5, timestamp: null, event_type: 'Note', source: 'example', data: {} }
const page = {
  events: [{ ...row, source: 'É,"A"\r\nB', data: { shelf: [3, null] } }, { ...row, tick: 2 }],
  total: 2, offset: 0, limit: 10_000,
}

function pendingPage() {
  let resolve!: (value: EventsResponse) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<EventsResponse>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const makeUrl = vi.fn((_blob: Blob | MediaSource) => 'blob:library-export')
const downloads: string[] = []
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  downloads.length = 0
  makeUrl.mockClear()
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = makeUrl
    static revokeObjectURL = vi.fn()
  })
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push(this.download)
  })
  vi.spyOn(runs, 'fetchRun').mockImplementation(async (id): Promise<RunDetail> => ({
    run_id: id, scenario_name: id, scenario_path: '', seed: 1, max_ticks: 1,
    created_at: '2026-01-01T00:00:00Z', started_at: null, completed_at: null,
    config_overrides: {}, status: 'completed', result: null, error_message: null,
  }))
  vi.spyOn(runs, 'fetchRunNarrative').mockResolvedValue({ narrative: '', tick_count: 0 })
})
afterEach(() => { vi.unstubAllGlobals() })

async function renderPage() {
  renderWithProviders(<>
    <Link to="/runs/next">Next run</Link>
    <Routes><Route path="/runs/:runId" element={<RunDetailPage />} /></Routes>
  </>, { route: '/runs/example' })
  await screen.findByRole('heading', { name: 'example' })
}

function clickCsv() {
  fireEvent.click(screen.getByRole('button', { name: 'Export' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Export Events CSV' }))
}

it('reads only on click and downloads the retained rows in order, once', async () => {
  const pending = pendingPage()
  const read = vi.spyOn(runs, 'fetchRunEvents').mockReturnValue(pending.promise)
  await renderPage()
  expect(read).not.toHaveBeenCalled()

  clickCsv()
  expect(screen.getByRole('status')).toHaveTextContent(/preparing/i)
  clickCsv()
  expect(read).toHaveBeenCalledTimes(1)
  expect(read).toHaveBeenCalledWith('example', { offset: 0, limit: 10_000 }, expect.any(AbortSignal))
  expect(makeUrl).not.toHaveBeenCalled()

  await act(async () => pending.resolve(page))
  expect(makeUrl).toHaveBeenCalledTimes(1)
  expect(downloads).toEqual(['example_events.csv'])
  const blob = makeUrl.mock.calls[0]![0] as Blob
  expect(blob.type).toBe('text/csv')
  const text = new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
  await expect(text).resolves.toBe('tick,event_type,source,data\n5,Note,"É,""A""\r\nB","{""shelf"":[3,null]}"\n2,Note,example,{}')
  expect(screen.getByRole('status')).toHaveTextContent('Exported 2 of 2 retained events')
})

it('announces a malformed final page without downloading the prefix', async () => {
  vi.spyOn(runs, 'fetchRunEvents')
    .mockResolvedValueOnce({ ...page, events: Array(10_000).fill(row), total: 10_001 })
    .mockResolvedValueOnce({ ...page, events: [], total: 10_001, offset: 10_000 })
  await renderPage()
  clickCsv()
  expect(await screen.findByRole('alert')).toHaveTextContent(/export failed.*offset 10000/i)
  expect(makeUrl).not.toHaveBeenCalled()
})

it.each(['success', 'failure'])('ignores a previous run’s late page-two %s', async (outcome) => {
  const pending = pendingPage()
  const reads = vi.spyOn(runs, 'fetchRunEvents')
    .mockResolvedValueOnce({ ...page, events: Array(10_000).fill(row), total: 20_001 })
    .mockReturnValueOnce(pending.promise)
    .mockResolvedValue(page)
  await renderPage()
  clickCsv()
  await waitFor(() => expect(reads).toHaveBeenCalledTimes(2))
  expect(makeUrl).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('link', { name: 'Next run' }))
  await screen.findByRole('heading', { name: 'next' })
  expect(reads.mock.calls[1]?.[2]?.aborted).toBe(true)
  expect(screen.queryByText(/preparing/i)).not.toBeInTheDocument()
  clickCsv()
  await screen.findByText('Exported 2 of 2 retained events')

  await act(async () => {
    if (outcome === 'success') pending.resolve({ ...page, events: Array(10_000).fill(row), total: 20_001, offset: 10_000 })
    else pending.reject(new Error('Old run failure'))
  })
  expect(makeUrl).toHaveBeenCalledTimes(1)
  expect(reads.mock.calls.map(([id]) => id)).toEqual(['example', 'example', 'next'])
  expect(downloads).toEqual(['next_events.csv'])
  expect(screen.getByRole('status')).toHaveTextContent('Exported 2 of 2 retained events')
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})
