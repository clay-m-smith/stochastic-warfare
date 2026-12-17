import { act, fireEvent, screen, within } from '@testing-library/react'
import { Link, Route, Routes, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { RunDetailPage } from '../../pages/runs/RunDetailPage'
import type { AnalyticsSummary } from '../../types/analytics'
import { createTestQueryClient, renderWithProviders } from '../helpers'

// Keep the actual axis, data-table and cursor consumers; only skip Plotly painting.
vi.mock('react-plotly.js', () => ({
  default: ({ data, layout, onClick }: {
    data: { name: string; x: number[]; y: number[] }[]
    layout: { xaxis: { title: { text: string } }; shapes?: { x0: number }[] }
    onClick?: (event: { points: { x?: number }[] }) => void
  }) => data[0]?.name === 'Events' ? (
    <button data-testid="plot" data-axis={layout.xaxis.title.text} data-x={data[0].x.join(',')}
      data-cursor={layout.shapes?.[0]?.x0}
      onClick={() => onClick?.({ points: [{ x: data[0]?.x[1] }] })}>
      {data[0].y.join(',')}
    </button>
  ) : <div data-testid="other-plot" />,
}))

const eventsUrl = '/api/runs/filing/events?limit=10000'
const summaryUrl = '/api/runs/filing/analytics/summary'
const detailUrl = '/api/runs/filing'
const pageRequests = [detailUrl, eventsUrl, summaryUrl].sort()
const empty = 'No retained events for this run.'
const unavailable = 'Unable to load the event page for these charts.'
const stale = 'Could not refresh event rows. Showing the last successful event page.'
const scope = 'Event-derived charts use this page. Server summaries are fetched separately.'

function eventPage(count: number, total?: number, ticks?: number[]) {
  const events = Array.from({ length: count }, (_, i) => ({
    tick: ticks?.[i] ?? 1, timestamp: null, event_type: 'CardFiled', source: 'desk', data: {},
  }))
  return Response.json({ events, total, offset: 0, limit: 10000 })
}

function HistoryProbe() {
  const location = useLocation()
  const action = useNavigationType()
  const navigate = useNavigate()
  return <>
    <output aria-label="Route">{action} {location.search}</output>
    <Link to="?tab=charts&tick=20">Another cursor</Link>
    <button onClick={() => navigate(-1)}>History back</button>
  </>
}

function mountTab(
  response: () => Response,
  result: { duration_s: number; ticks_executed: number } | null = null,
  summary?: AnalyticsSummary,
) {
  const urls: string[] = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async input => {
    const url = String(input)
    urls.push(url)
    if (url === detailUrl) return Response.json({
      run_id: 'filing', scenario_name: 'Filing log', scenario_path: '', seed: 1, max_ticks: 40,
      created_at: '2026-01-01', started_at: null, completed_at: null,
      config_overrides: {}, status: 'completed', result: result && {
        scenario: 'Filing log', seed: 1, victory: { status: 'max_ticks' }, sides: {}, ...result,
      }, error_message: null,
    })
    if (url === eventsUrl) return response()
    if (url === summaryUrl) return summary ? Response.json(summary) : new Response(null, { status: 503 })
    throw new Error(`Unexpected request: ${url}`)
  })
  const queryClient = createTestQueryClient()
  renderWithProviders(<Routes><Route path="/runs/:runId" element={<><HistoryProbe /><RunDetailPage /></>} /></Routes>, {
    route: '/runs/filing?tab=charts', queryClient,
  })
  return { urls, queryClient }
}

describe('Charts tab event-page coverage', () => {
  it('plots counts on the labeled run-average scale without changing the URL tick units', async () => {
    const { urls } = mountTab(() => eventPage(3, 3, [2, 10, 12]), { ticks_executed: 40, duration_s: 100 })
    const plot = await screen.findByTestId('plot')
    expect(plot).toHaveTextContent(/^1,2$/)
    expect(plot).toHaveAttribute('data-x', '0,25')
    expect(plot).toHaveAttribute('data-axis', 'Estimated elapsed time (s, run average)')
    fireEvent.click(screen.getByText('View data table'))
    expect(screen.getByRole('columnheader', { name: 'Estimated elapsed time (s, run average)' })).toBeVisible()
    expect(screen.getByText(/recorded run duration: 100 s/i)).toBeVisible()
    expect(plot).not.toHaveAttribute('data-cursor')
    const route = screen.getByLabelText('Route')
    expect(route).toHaveTextContent('POP ?tab=charts')
    fireEvent.click(plot)
    expect(route).toHaveTextContent('REPLACE ?tab=charts&tick=10')
    expect(plot).toHaveAttribute('data-cursor', '25')
    fireEvent.click(screen.getByText('Another cursor'))
    expect(plot).toHaveAttribute('data-cursor', '50')
    fireEvent.click(screen.getByText('History back'))
    expect(route).toHaveTextContent('POP ?tab=charts&tick=10')
    expect(plot).toHaveAttribute('data-cursor', '25')
    expect(urls.sort()).toEqual(pageRequests)
  })

  it.each([null, { duration_s: 100, ticks_executed: 0 }, { duration_s: -1, ticks_executed: 40 },
    { duration_s: 0, ticks_executed: 40 }, { duration_s: Number.MIN_VALUE, ticks_executed: 40 }])(
    'keeps counts by tick without an elapsed-time scale (%j)', async result => {
      const { urls } = mountTab(() => eventPage(3, 3, [2, 10, 12]), result)
      const plot = await screen.findByTestId('plot')
      expect(plot).toHaveTextContent(/^1,2$/)
      expect(plot).toHaveAttribute('data-x', '0,10')
      expect(plot).toHaveAttribute('data-axis', 'Tick')
      fireEvent.click(screen.getByText('View data table'))
      const table = screen.getByRole('table', { name: /loaded event counts by tick bin/i })
      expect(within(table).getByRole('columnheader', { name: 'Starting tick' })).toBeVisible()
      expect(within(table).getByRole('columnheader', { name: 'Event count' })).toBeVisible()
      expect(within(table).getByRole('row', { name: '10 2' })).toBeVisible()
      expect(screen.getByText(/elapsed time estimates are unavailable/i)).toBeVisible()
      if (result && result.duration_s >= 0) {
        expect(screen.getByText(/elapsed time estimates are unavailable/i))
          .toHaveTextContent(`Recorded run duration: ${result.duration_s} s.`)
      } else {
        expect(screen.queryByText(/recorded run duration/i)).not.toBeInTheDocument()
      }
      expect(plot).not.toHaveAttribute('data-cursor')
      const route = screen.getByLabelText('Route')
      expect(route).toHaveTextContent(/^POP \?tab=charts$/)
      fireEvent.click(plot)
      expect(route).toHaveTextContent('REPLACE ?tab=charts&tick=10')
      expect(plot).toHaveAttribute('data-cursor', '10')
      fireEvent.click(screen.getByText('Another cursor'))
      expect(plot).toHaveAttribute('data-cursor', '20')
      fireEvent.click(screen.getByText('History back'))
      expect(route).toHaveTextContent('POP ?tab=charts&tick=10')
      expect(plot).toHaveAttribute('data-cursor', '10')
      expect(urls.sort()).toEqual(pageRequests)
    },
  )

  it('keeps the untimed summary annotation without drawing its time plot', async () => {
    // Independent server response, not derived from the filing page.
    const { urls } = mountTab(() => eventPage(3, 3, [2, 10, 12]), null, {
      casualties: { total: 0, groups: [] }, engagements: { total: 0, by_type: [] },
      morale: { timeline: [] },
      suppression: { timeline: [{ tick: 10, count: 0 }], peak_tick: 0, peak_suppressed: 0, rout_cascades: 17 },
    })
    expect(await screen.findByTestId('plot')).toHaveAttribute('data-axis', 'Tick')
    expect(screen.getByText(/^17 .* recorded$/)).toBeVisible()
    expect(screen.queryByTestId('other-plot')).not.toBeInTheDocument()
    expect(urls.sort()).toEqual(pageRequests)
  })

  it('labels the capped page without requesting the remaining row', async () => {
    const { urls } = mountTab(() => eventPage(10000, 10001))
    expect(await screen.findByTestId('plot')).toHaveTextContent(/^10000$/)
    expect(screen.getByRole('tab', { name: 'Charts', selected: true })).toBeVisible()
    expect(screen.getByText(/10\D?000 of 10\D?001 retained event rows/)).toHaveTextContent(scope)
    expect(urls.sort()).toEqual(pageRequests)
  })

  it('does not label a complete page as partial', async () => {
    const { urls } = mountTab(() => eventPage(2, 2))
    expect(await screen.findByTestId('plot')).toHaveTextContent(/^2$/)
    expect(screen.queryByText(/retained event rows/)).not.toBeInTheDocument()
    expect(screen.queryByText(empty)).not.toBeInTheDocument()
    expect(urls.sort()).toEqual(pageRequests)
  })

  it('reserves the empty state for an empty page with a verified zero total', async () => {
    mountTab(() => eventPage(0, 0))
    expect(await screen.findByText(empty)).toBeVisible()
    expect(screen.queryByText(/retained event rows/)).not.toBeInTheDocument()
    expect(screen.queryByText(unavailable)).not.toBeInTheDocument()
  })

  it('reports zero returned rows out of a positive total without calling the run empty', async () => {
    mountTab(() => eventPage(0, 7))
    expect(await screen.findByText(/0 of 7 retained event rows/)).toBeVisible()
    expect(screen.queryByText(empty)).not.toBeInTheDocument()
    expect(screen.queryByTestId('plot')).not.toBeInTheDocument()
  })

  it.each([
    ['failed read', () => new Response(null, { status: 503 })],
    ['missing event list', () => Response.json({ total: 0 })],
  ] as const)('does not report zero events on a %s', async (_, response) => {
    const { urls } = mountTab(response)
    expect(await screen.findByText(unavailable)).toBeVisible()
    expect(screen.queryByText(empty)).not.toBeInTheDocument()
    expect(screen.queryByText(/retained event rows/)).not.toBeInTheDocument()
    expect(urls.sort()).toEqual(pageRequests)
  })

  it.each([0, 2])('keeps %i returned rows without assuming a missing total', async count => {
    mountTab(() => eventPage(count))
    expect(await screen.findByText(/retained event total is unavailable/i)).toBeVisible()
    expect(screen.queryByText(empty)).not.toBeInTheDocument()
    if (count) expect(screen.getByTestId('plot')).toHaveTextContent(/^2$/)
    else expect(screen.queryByTestId('plot')).not.toBeInTheDocument()
  })

  it.each([[2, 7], [0, 0]])('identifies cached %i/%i after a failed refresh', async (count, total) => {
    const response = vi.fn()
      .mockReturnValueOnce(eventPage(count, total))
      .mockImplementation(() => new Response(null, { status: 503 }))
    const { urls, queryClient } = mountTab(response)
    if (count) expect(await screen.findByTestId('plot')).toHaveTextContent(/^2$/)
    else expect(await screen.findByText(empty)).toBeVisible()

    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ['runs', 'filing', 'events'] })
    })
    expect(await screen.findByText(stale)).toBeVisible()
    if (count) {
      expect(screen.getByTestId('plot')).toHaveTextContent(/^2$/)
      expect(screen.getByText(/2 of 7 retained event rows/)).toHaveTextContent(scope)
    } else {
      expect(screen.getByText('No retained events as of the last successful read.')).toBeVisible()
      expect(screen.queryByText(empty)).not.toBeInTheDocument()
    }
    expect(urls.sort()).toEqual([...pageRequests, eventsUrl].sort())
  })
})
