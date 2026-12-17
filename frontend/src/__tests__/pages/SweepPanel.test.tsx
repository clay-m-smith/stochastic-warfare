import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as analysisHooks from '../../hooks/useAnalysis'
import { SweepPanel } from '../../pages/analysis/SweepPanel'
import { renderWithProviders } from '../helpers'
import { evidenceBatch } from '../fixtures/analysis'
import type { SweepResult } from '../../types/analysis'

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

function sweepResult(): SweepResult {
  const seeds = [42, 43, 44]
  const blueValues = [0, 0, 0]
  const firstValues = [1, 2, 3]
  const secondValues = [2, 4, 6]
  const secondBatch = evidenceBatch(
    'point-1',
    [
      ['blue_destroyed', blueValues],
      ['red_destroyed', secondValues],
    ],
    seeds,
    10000,
    { unitsPerSide: 10 },
  )
  secondBatch.config_fingerprint = '9'.repeat(64)
  for (const run of secondBatch.runs) {
    run.config_fingerprint = secondBatch.config_fingerprint
  }
  return {
    scenario: '73_easting',
    parameter_name: 'hit_probability_modifier',
    ordered_metrics: ['blue_destroyed', 'red_destroyed'],
    base_seed: 42,
    seeds,
    max_ticks: 10000,
    source_fingerprint: 'a'.repeat(64),
    data_root: '/data',
    points: [
      {
        parameter_value: 1,
        metric_results: [
          {
            metric: 'blue_destroyed',
            mean: 0,
            std: 0,
            min: 0,
            max: 0,
            values: blueValues,
          },
          {
            metric: 'red_destroyed',
            mean: 2,
            std: 1,
            min: 1,
            max: 3,
            values: firstValues,
          },
        ],
        batch: evidenceBatch(
          'point-0',
          [
            ['blue_destroyed', blueValues],
            ['red_destroyed', firstValues],
          ],
          seeds,
          10000,
          { unitsPerSide: 10 },
        ),
      },
      {
        parameter_value: 2,
        metric_results: [
          {
            metric: 'blue_destroyed',
            mean: 0,
            std: 0,
            min: 0,
            max: 0,
            values: blueValues,
          },
          {
            metric: 'red_destroyed',
            mean: 4,
            std: 2,
            min: 2,
            max: 6,
            values: secondValues,
          },
        ],
        batch: secondBatch,
      },
    ],
  }
}

function mockSweep(response?: unknown) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) => {
    const path = typeof url === 'string' ? url : url.toString()
    if (path.includes('/scenarios')) {
      return new Response(JSON.stringify(MOCK_SCENARIOS), { status: 200 })
    }
    return new Response(JSON.stringify(response), { status: 200 })
  })
}

async function fillSweepForm(values: string) {
  const user = userEvent.setup()
  await screen.findByText('73 Easting')
  await user.selectOptions(screen.getByRole('combobox'), '73_easting')
  await user.type(
    screen.getByPlaceholderText('e.g. hit_probability_modifier'),
    'hit_probability_modifier',
  )
  await user.type(
    screen.getByPlaceholderText('e.g. 100, 500, 1000, 2000'),
    values,
  )
  return user
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('SweepPanel', () => {
  it.each(['1,,2', '1,not-a-number,2', '1,Infinity'])(
    'rejects every malformed CSV token without sending %s',
    async (values) => {
      const fetchSpy = mockSweep()
      renderWithProviders(<SweepPanel />)
      const user = await fillSweepForm(values)

      await user.click(screen.getByRole('button', { name: 'Run Sweep' }))

      expect(
        screen.getByRole('alert'),
      ).toHaveTextContent('Every sweep value must be a non-empty finite number.')
      expect(
        fetchSpy.mock.calls.some(([url]) => String(url).includes('/analysis/sweep')),
      ).toBe(false)
    },
  )

  it('renders complete raw vectors and revision fingerprints from valid evidence', async () => {
    const response = sweepResult()
    const fetchSpy = mockSweep(response)
    renderWithProviders(<SweepPanel />)
    const user = await fillSweepForm('1,2')
    const numberInputs = screen.getAllByRole('spinbutton')
    await user.clear(numberInputs[0]!)
    await user.type(numberInputs[0]!, '3')

    const preview = screen.getByRole('region', { name: 'Settings this panel will submit' })
    expect(preview).toHaveTextContent('Base seed (fixed): 42. Iterations: 3. Max ticks: 10000.')
    expect(preview).toHaveTextContent('Metrics in request order: blue_destroyed, red_destroyed.')
    await user.click(screen.getByRole('button', { name: 'Run Sweep' }))

    await screen.findByLabelText('Sweep raw vectors and provenance')
    fireEvent.change(numberInputs[0]!, { target: { value: '7' } })
    await user.selectOptions(screen.getByRole('combobox'), '')
    expect(preview).toHaveTextContent('Iterations: 7.')
    expect(preview).toHaveTextContent('None selected')
    const returned = screen.getByRole('region', { name: 'Settings for this result' })
    expect(returned).toHaveTextContent('Scenario: 73_easting.')
    expect(returned).toHaveTextContent('Parameter: hit_probability_modifier. Values in request order: 1, 2.')
    expect(returned).toHaveTextContent('Base seed (fixed): 42. Iterations: 3. Max ticks: 10000.')
    expect(returned).toHaveTextContent('Metrics in request order: blue_destroyed, red_destroyed.')
    expect(returned).not.toHaveTextContent('Family alpha')
    expect(screen.getByText('red_destroyed raw: [1,2,3]')).toBeInTheDocument()
    expect(screen.getByText('red_destroyed raw: [2,4,6]')).toBeInTheDocument()
    expect(
      screen.getByText('a'.repeat(64)),
    ).toBeInTheDocument()
    expect(
      screen.getByText(`Config SHA-256: ${'6'.repeat(64)}`),
    ).toBeInTheDocument()
    expect(
      screen.getByText(`Config SHA-256: ${'9'.repeat(64)}`),
    ).toBeInTheDocument()
    expect(
      screen.getAllByText(`Worktree SHA-256: ${'f'.repeat(64)}`),
    ).toHaveLength(2)
    expect(screen.getAllByTestId('plotly-chart')).toHaveLength(2)
    expect(fetchSpy).toHaveBeenCalledWith('/api/analysis/sweep', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scenario: '73_easting',
        parameter_name: 'hit_probability_modifier',
        values: [1, 2],
        metrics: ['blue_destroyed', 'red_destroyed'],
        num_iterations: 3,
        base_seed: 42,
        max_ticks: 10000,
      }),
    })
  })

  it.each(['missing statistics', 'null point', 'null metric'])('visibly rejects %s instead of plotting zeros', async (failure) => {
    const response = sweepResult()
    const malformedMetric = response.points[0]!.metric_results[0] as unknown as {
      mean?: number
      std?: number
    }
    delete malformedMetric.mean
    delete malformedMetric.std
    if (failure === 'null point') Object.assign(response.points, { 0: null })
    if (failure === 'null metric') Object.assign(response.points[0]!.metric_results, { 0: null })
    mockSweep(response)
    renderWithProviders(<SweepPanel />)
    const user = await fillSweepForm('1,2')
    const numberInputs = screen.getAllByRole('spinbutton')
    await user.clear(numberInputs[0]!)
    await user.type(numberInputs[0]!, '3')

    await user.click(screen.getByRole('button', { name: 'Run Sweep' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Sweep result rejected:')
    })
    expect(
      screen.queryByLabelText('Sweep raw vectors and provenance'),
    ).not.toBeInTheDocument()
    expect(screen.queryByTestId('plotly-chart')).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Settings for this result' })).not.toBeInTheDocument()
  })

  it.each([
    ['missing scenario', 'sweep scenario does not match the submitted request'],
    ['mismatched top-level scenario', 'sweep scenario does not match the submitted request'],
    ['a different scenario', 'scenario does not match the submitted request'],
    ['swapped point payloads', 'sweep point 0 batch variant ID does not match the submitted position'],
    ['duplicate point IDs', 'sweep point 1 batch variant ID does not match the submitted position'],
  ])('rejects self-consistent evidence with %s', async (failure, message) => {
    const response = sweepResult()
    if (failure === 'missing scenario') {
      delete (response as Partial<SweepResult>).scenario
    } else if (failure === 'mismatched top-level scenario') {
      response.scenario = 'wrong_scenario'
    } else if (failure === 'a different scenario') {
      for (const point of response.points) {
        point.batch.scenario_path = '/data/scenarios/wrong_scenario/scenario.yaml'
      }
    } else if (failure === 'swapped point payloads') {
      const swapped = [...response.points].reverse()
      response.points = response.points.map((point, index) => ({
        ...swapped[index]!,
        parameter_value: point.parameter_value,
      }))
    } else {
      const batch = response.points[1]!.batch
      batch.variant_id = response.points[0]!.batch.variant_id
      for (const run of batch.runs) run.variant_id = batch.variant_id
    }
    mockSweep(response)
    renderWithProviders(<SweepPanel />)
    const user = await fillSweepForm('1,2')
    const numberInputs = screen.getAllByRole('spinbutton')
    await user.clear(numberInputs[0]!)
    await user.type(numberInputs[0]!, '3')

    await user.click(screen.getByRole('button', { name: 'Run Sweep' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(message)
    })
    expect(
      screen.queryByLabelText('Sweep raw vectors and provenance'),
    ).not.toBeInTheDocument()
    expect(screen.queryByTestId('plotly-chart')).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Settings for this result' })).not.toBeInTheDocument()
  })

  it('rejects otherwise valid mutation data when this panel has no submission', async () => {
    const response = sweepResult()
    mockSweep(response)
    vi.spyOn(analysisHooks, 'useSweep')
    vi.mocked(analysisHooks.useSweep, { partial: true }).mockReturnValue({ data: response })
    renderWithProviders(<SweepPanel />)

    await screen.findByText('73 Easting')
    expect(screen.getByRole('alert')).toHaveTextContent('no matching sweep was submitted')
    expect(screen.queryByRole('region', { name: 'Settings for this result' })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Sweep raw vectors and provenance')).not.toBeInTheDocument()
    expect(screen.queryByTestId('plotly-chart')).not.toBeInTheDocument()
  })
})
