import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as analysisHooks from '../../hooks/useAnalysis'
import { ComparePanel } from '../../pages/analysis/ComparePanel'
import { compareResult } from '../fixtures/analysis'
import { renderWithProviders } from '../helpers'
import type { CompareResult } from '../../types/analysis'

vi.mock('../../components/charts/PlotlyChart', () => ({
  PlotlyChart: () => <div data-testid="plotly-chart" />,
}))

const MOCK_SCENARIOS = [
  {
    name: '73_easting',
    display_name: '73 Easting',
    era: 'modern',
    duration_hours: 4,
    sides: ['blue', 'red'],
    terrain_type: 'desert',
    has_ew: false,
    has_cbrn: false,
    has_escalation: false,
    has_schools: false,
    has_space: false,
    has_dew: false,
  },
]

function mockCompare(response: CompareResult | Promise<CompareResult>) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) => {
    const path = typeof url === 'string' ? url : url.toString()
    if (path.includes('/scenarios')) {
      return new Response(JSON.stringify(MOCK_SCENARIOS), { status: 200 })
    }
    return new Response(JSON.stringify(await response), { status: 200 })
  })
}

async function selectScenario() {
  const user = userEvent.setup()
  await screen.findByText('73 Easting')
  await user.selectOptions(screen.getByRole('combobox'), '73_easting')
  return user
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('ComparePanel', () => {
  it('binds response labels, metrics, seeds, and raw production evidence to the request', async () => {
    const response = compareResult()
    response.batch_a.max_ticks = 8000
    response.batch_b.max_ticks = 8000
    let finish!: (response: CompareResult) => void
    const fetchSpy = mockCompare(new Promise<CompareResult>((resolve) => { finish = resolve }))
    renderWithProviders(<ComparePanel />)

    const user = await selectScenario()
    const tickLimit = screen.getByDisplayValue('10000')
    fireEvent.change(tickLimit, { target: { value: '8000' } })
    const preview = screen.getByRole('region', { name: 'Settings this panel will submit' })
    expect(preview).toHaveTextContent('Base seed (fixed): 42. Iterations: 10. Max ticks: 8000.')
    expect(preview).toHaveTextContent('Metrics in request order: blue_destroyed, red_destroyed.')
    expect(preview).toHaveTextContent('Family alpha (fixed): 0.05.')
    await user.click(screen.getByRole('button', { name: 'Run Comparison' }))

    // The next form edits are not the request whose response is still in flight.
    fireEvent.change(tickLimit, { target: { value: '7000' } })
    await user.selectOptions(screen.getByRole('combobox'), '')
    expect(preview).toHaveTextContent('Max ticks: 7000.')
    expect(preview).toHaveTextContent('None selected')
    expect(screen.queryByRole('region', { name: 'Settings for this result' })).not.toBeInTheDocument()

    finish(response)
    const returned = await screen.findByRole('region', { name: 'Settings for this result' })
    expect(returned).toHaveTextContent('Base seed (fixed): 42. Iterations: 10. Max ticks: 8000.')
    expect(returned).toHaveTextContent('Metrics in request order: blue_destroyed, red_destroyed.')
    expect(returned).toHaveTextContent('Family alpha (fixed): 0.05.')
    expect(returned).toHaveTextContent('Scenario: 73_easting.')
    await screen.findByLabelText('Comparison raw vectors and provenance')
    expect(
      screen.getByText('Config A raw red_destroyed: [1,2,3,4,5,6,7,8,9,10]'),
    ).toBeInTheDocument()
    expect(
      screen.getByText('Config B raw red_destroyed: [2,3,4,5,6,7,8,9,10,11]'),
    ).toBeInTheDocument()
    expect(screen.getByText('Common seeds: 42, 43, 44, 45, 46, 47, 48, 49, 50, 51')).toBeInTheDocument()

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith('/api/analysis/compare', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          scenario: '73_easting',
          overrides_a: {},
          overrides_b: {},
          label_a: 'Config A',
          label_b: 'Config B',
          metrics: ['blue_destroyed', 'red_destroyed'],
          num_iterations: 10,
          base_seed: 42,
          max_ticks: 8000,
          alpha: 0.05,
        }),
      })
    })
  })

  it.each(['label', 'family alpha', 'metric alpha', 'null metric'])('rejects invalid %s', async (field) => {
    const response = compareResult()
    if (field === 'label') response.label_a = 'Stale label'
    else if (field === 'family alpha') response.alpha = 0.050000000000001
    else if (field === 'null metric') Object.assign(response.metrics, { 0: null })
    else response.metrics[0]!.alpha = 0.050000000000001
    mockCompare(response)
    renderWithProviders(<ComparePanel />)

    const user = await selectScenario()
    await user.click(screen.getByRole('button', { name: 'Run Comparison' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        field === 'null metric' ? 'comparison statistic order is inconsistent' :
          field === 'metric alpha' ? /comparison metric .* alpha is inconsistent/ :
            'Comparison result rejected: comparison response does not match the submitted request',
      )
    })
    expect(
      screen.queryByLabelText('Comparison raw vectors and provenance'),
    ).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Settings for this result' })).not.toBeInTheDocument()
  })

  it('rejects otherwise valid mutation data when this panel has no submission', async () => {
    const response = compareResult()
    mockCompare(response)
    vi.spyOn(analysisHooks, 'useCompare')
    vi.mocked(analysisHooks.useCompare, { partial: true }).mockReturnValue({ data: response })
    renderWithProviders(<ComparePanel />)

    await screen.findByText('73 Easting')
    expect(screen.getByRole('alert')).toHaveTextContent('no matching comparison was submitted')
    expect(screen.queryByRole('region', { name: 'Settings for this result' })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Comparison raw vectors and provenance')).not.toBeInTheDocument()
  })
})
