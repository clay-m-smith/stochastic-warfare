// @vitest-environment-options {"url":"http://sw-replay.localhost/"}
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { Link, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { PrintReportPage } from '../../pages/runs/PrintReportPage'
import { RunDetailPage } from '../../pages/runs/RunDetailPage'
import { renderWithProviders } from '../helpers'
import { existingOperator, installReplayLocksFixture, mockReplayFetch } from '../replaySessionFixture'

installReplayLocksFixture()

const report = (narrative: string) => Response.json({ narrative, tick_count: 0 })
const narrative = vi.fn<(url: string, init?: RequestInit) => Response | Promise<Response>>()
const frames = vi.fn<() => Response>()
const events = vi.fn<(init?: RequestInit) => Promise<Response>>()
const createUrl = vi.fn<(_blob: Blob) => string>()
const revokeUrl = vi.fn()
const downloads: string[] = []

function pendingResponse() {
  let resolve!: (value: Response) => void
  const promise = new Promise<Response>(r => { resolve = r })
  return { promise, resolve }
}

beforeEach(() => {
  narrative.mockReset().mockImplementation(() => report('Public filing note'))
  frames.mockReset()
  events.mockReset()
  downloads.length = 0
  createUrl.mockReset().mockReturnValue('blob:test-report')
  revokeUrl.mockClear()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = createUrl
    static revokeObjectURL = revokeUrl
  })
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    expect(this.href).toBe('blob:test-report')
    downloads.push(this.download)
  })
  mockReplayFetch(existingOperator, async (input, init) => {
    const url = String(input)
    if (/\/narrative(?:\?|$)/.test(url)) return narrative(url, init)
    if (url === '/api/runs/intake/frames?scope=PRIVILEGED_ENGINE') return frames()
    if (url.includes('/events?')) return events(init)
    if (url.endsWith('/analytics/summary')) return Response.json(null)
    const id = /^\/api\/runs\/(intake|archive)$/.exec(url)?.[1]
    if (!id) throw new Error(`Unexpected fixture request: ${url}`)
    return Response.json({
      run_id: id, scenario_name: `Public ${id}`, status: 'completed', result: null,
      seed: 1, max_ticks: 1, created_at: '2026-01-01T00:00:00Z', completed_at: null,
    })
  })
})
afterEach(() => { vi.unstubAllGlobals() })

async function mountPage() {
  renderWithProviders(<>
    <Link to="/runs/archive">Next run</Link>
    <Routes>
      <Route path="/runs/:runId" element={<RunDetailPage />} />
      <Route path="/runs/:runId/print" element={<PrintReportPage />} />
    </Routes>
  </>, { route: '/runs/intake' })
  await screen.findByRole('heading', { name: 'Public intake' })
}

function exportAction(name = 'Download Narrative') {
  fireEvent.click(screen.getByRole('button', { name: 'Export' }))
  fireEvent.click(screen.getByRole('menuitem', { name }))
}

it.each([
  ['empty', 'Map data not available for this run.'],
  ['denied', 'Replay frames are restricted or unavailable.'],
])('does not read narrative on Results, menu open, or a Map with %s frames', async (kind, message) => {
  frames.mockImplementation(() => kind === 'denied'
    ? Response.json({}, { status: 403 })
    : Response.json({ scope: 'PRIVILEGED_ENGINE', viewer_side: null, frames: [] }))
  await mountPage()
  expect(narrative).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Export' }))
  expect(screen.getByRole('menuitem', { name: 'Download Narrative' })).toBeVisible()
  expect(narrative).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Export' }))
  fireEvent.click(screen.getByRole('tab', { name: 'Map' }))
  await screen.findByText(message)
  expect(narrative).not.toHaveBeenCalled()

  fireEvent.click(screen.getByRole('tab', { name: 'Narrative' }))
  await screen.findByText('Public filing note')
  expect(narrative.mock.calls.map(([url]) => url)).toEqual(['/api/runs/intake/narrative?style=full'])
  expect(downloads).toEqual([])
})

it('offers one unchanged text file for a repeated click, without interrupting a pending CSV', async () => {
  const text = '  Public filing — café\r\nSecond line.\n'
  const reply = pendingResponse()
  const csv = pendingResponse()
  narrative.mockReturnValue(reply.promise)
  events.mockReturnValue(csv.promise)
  await mountPage()
  exportAction('Export Events CSV')
  exportAction()
  expect(screen.getByText('Preparing narrative download…')).toHaveAttribute('role', 'status')
  exportAction()
  expect(narrative).toHaveBeenCalledTimes(1)
  expect(narrative).toHaveBeenCalledWith('/api/runs/intake/narrative', { signal: expect.any(AbortSignal) })
  expect(downloads).toEqual([])

  await act(async () => reply.resolve(report(text)))
  expect(downloads).toEqual(['Public intake_narrative.txt'])
  expect(createUrl).toHaveBeenCalledTimes(1)
  expect(revokeUrl).toHaveBeenCalledWith('blob:test-report')
  const blob = createUrl.mock.calls[0]![0]
  expect(blob.type).toBe('text/plain')
  const actualText = new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
  await expect(actualText).resolves.toBe(text)
  expect(screen.getByText('Preparing retained events CSV…')).toHaveAttribute('role', 'status')
  expect(events.mock.calls[0]?.[0]?.signal?.aborted).toBe(false)
  await act(async () => csv.resolve(Response.json({ events: [], total: 0, offset: 0, limit: 10_000 })))
  expect(downloads).toEqual(['Public intake_narrative.txt', 'Public intake_events.csv'])
  expect(screen.getByText('Exported 0 of 0 retained events')).toHaveAttribute('role', 'status')
})

it.each([401, 403, 200])('rejects a %i response containing only diagnostic detail, unlike a clean empty narrative', async status => {
  narrative.mockReturnValueOnce(Response.json({ detail: 'Internal test detail' }, { status }))
    .mockReturnValueOnce(report(''))
  await mountPage()
  exportAction()
  expect(await screen.findByRole('alert')).toHaveTextContent('Unable to download the narrative.')
  expect(screen.queryByText(/internal test detail/i)).not.toBeInTheDocument()
  exportAction()
  expect(await screen.findByText('No narrative available to download.')).toHaveAttribute('role', 'status')
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(createUrl).not.toHaveBeenCalled()
  expect(downloads).toEqual([])
})

it.each(['success', 'failure'])('discards a previous run’s late narrative %s during the next download', async outcome => {
  const old = pendingResponse()
  const current = pendingResponse()
  narrative.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
  await mountPage()
  exportAction()
  fireEvent.click(screen.getByRole('link', { name: 'Next run' }))
  await screen.findByRole('heading', { name: 'Public archive' })
  expect(narrative.mock.calls[0]?.[1]?.signal?.aborted).toBe(true)
  expect(screen.queryByText('Preparing narrative download…')).not.toBeInTheDocument()
  exportAction()
  await act(async () => old.resolve(outcome === 'success' ? report('Earlier notice') : Response.error()))
  expect(screen.getByText('Preparing narrative download…')).toHaveAttribute('role', 'status')
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(createUrl).not.toHaveBeenCalled()
  exportAction()
  expect(narrative.mock.calls.map(([url]) => url)).toEqual([
    '/api/runs/intake/narrative', '/api/runs/archive/narrative',
  ])
  await act(async () => current.resolve(report('Current notice')))
  expect(downloads).toEqual(['Public archive_narrative.txt'])
})

it('cancels a pending download but preserves the Print page’s own narrative request', async () => {
  const pending = pendingResponse()
  narrative.mockReturnValueOnce(pending.promise).mockReturnValueOnce(report('Notice for printing'))
  const print = vi.spyOn(window, 'print').mockImplementation(() => {})
  await mountPage()
  exportAction()
  exportAction('Print Report')
  await screen.findByText('Notice for printing')
  expect(narrative.mock.calls[0]?.[1]?.signal?.aborted).toBe(true)
  await act(async () => pending.resolve(report('Late filing notice')))
  expect(createUrl).not.toHaveBeenCalled()
  expect(downloads).toEqual([])
  await waitFor(() => expect(print).toHaveBeenCalledTimes(1))
})
