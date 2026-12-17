import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createTestQueryClient, renderWithProviders } from '../helpers'
import { BatchPanel } from '../../pages/analysis/BatchPanel'
import { completedBatchDetail } from '../fixtures/analysis'
import type { BatchDetail } from '../../types/api'

vi.mock('../../components/charts/PlotlyChart', () => ({
  PlotlyChart: () => <div data-testid="plotly-chart" />,
}))

const MOCK_SCENARIOS = [
  { name: '73_easting', display_name: '73 Easting', era: 'modern', duration_hours: 4, sides: ['blue', 'red'], terrain_type: 'desert', has_ew: false, has_cbrn: false, has_escalation: false, has_schools: false, has_space: false, has_dew: false },
]

beforeEach(() => {
  vi.restoreAllMocks()
  class MockWebSocket {
    onopen: (() => void) | null = null
    onmessage: (() => void) | null = null
    onclose: (() => void) | null = null
    onerror: (() => void) | null = null

    constructor(_url: string) {}

    close() {}
  }
  vi.stubGlobal('WebSocket', MockWebSocket)
})

const FORM_SETTINGS = 'Settings this panel will submit'
const RESULT_SETTINGS = 'Settings for this result'

function mockCompletedBatch(
  detail: BatchDetail,
  acknowledge: () => string | Promise<string> = () => detail.batch_id,
  config: unknown = {},
) {
  let acknowledgedId: string | null = null
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) => {
    const path = typeof url === 'string' ? url : url.toString()
    if (path === '/api/scenarios') {
      return new Response(JSON.stringify(MOCK_SCENARIOS), { status: 200 })
    }
    if (path === '/api/scenarios/73_easting') {
      return Response.json({ name: '73_easting', config })
    }
    if (path === '/api/runs/batch') {
      acknowledgedId = await acknowledge()
      return new Response(JSON.stringify({ batch_id: acknowledgedId, status: 'pending' }), {
        status: 202,
      })
    }
    if (acknowledgedId && path === `/api/runs/batch/${acknowledgedId}`) {
      return new Response(JSON.stringify(detail), { status: 200 })
    }
    return new Response(JSON.stringify({ detail: 'unexpected request' }), { status: 404 })
  })
}

async function submitThreeIterationBatch(seed?: number) {
  const user = userEvent.setup()
  await screen.findByText('73 Easting')
  await user.selectOptions(screen.getByRole('combobox'), '73_easting')
  const numberInputs = screen.getAllByRole('spinbutton')
  await user.clear(numberInputs[0]!)
  await user.type(numberInputs[0]!, '3')
  if (seed !== undefined) {
    await user.clear(numberInputs[1]!)
    await user.type(numberInputs[1]!, String(seed))
  }
  await user.click(screen.getByRole('button', { name: 'Run Batch' }))
  return user
}

describe('BatchPanel', () => {
  it('renders the form', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(MOCK_SCENARIOS), { status: 200 }),
    )
    renderWithProviders(<BatchPanel />)
    await waitFor(() => {
      expect(screen.getByText('Monte Carlo Batch')).toBeInTheDocument()
    })
    expect(screen.getByText('Run Batch')).toBeInTheDocument()
  })

  it('disables submit without a scenario and rejects cached data without a submission', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setQueryData(['batch', null], completedBatchDetail())
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(MOCK_SCENARIOS), { status: 200 }),
    )
    renderWithProviders(<BatchPanel />, { queryClient })
    await waitFor(() => {
      expect(screen.getByText('Run Batch')).toBeDisabled()
    })
    expect(screen.getByRole('alert')).toHaveTextContent('no matching submission')
    expect(screen.queryByRole('region', { name: RESULT_SETTINGS })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Batch provenance')).not.toBeInTheDocument()
  })

  it('enables submit when scenario is selected', async () => {
    const user = userEvent.setup()
    mockCompletedBatch(completedBatchDetail())
    renderWithProviders(<BatchPanel />)
    await waitFor(() => {
      expect(screen.getByText('73 Easting')).toBeInTheDocument()
    })
    // Button is disabled before selection
    expect(screen.getByText('Run Batch')).toBeDisabled()
    // Select scenario
    const selects = screen.getAllByRole('combobox')
    await user.selectOptions(selects[0]!, '73_easting')
    // Button should now be enabled
    await waitFor(() => {
      expect(screen.getByText('Run Batch')).not.toBeDisabled()
    })
  })

  it('does not represent unreadable exact-unit policy as an empty policy', async () => {
    const fetchMock = mockCompletedBatch(completedBatchDetail(), undefined, {
      school_config: { unit_assignments: ['invalid'] },
    })
    renderWithProviders(<BatchPanel />)
    await screen.findByText('73 Easting')
    await userEvent.selectOptions(screen.getByRole('combobox'), '73_easting')
    await screen.findByText(/Scenario policy unavailable/)
    expect(screen.getByRole('button', { name: 'Run Batch' })).toBeDisabled()
    expect(fetchMock.mock.calls.some(([url]) => url === '/api/runs/batch')).toBe(false)
  })

  it('shows iterations and seed inputs', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(MOCK_SCENARIOS), { status: 200 }),
    )
    renderWithProviders(<BatchPanel />)
    await waitFor(() => {
      expect(screen.getByText('Iterations')).toBeInTheDocument()
    })
    expect(screen.getByText('Base Seed')).toBeInTheDocument()
    expect(screen.getByText('Max Ticks')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: FORM_SETTINGS })).toHaveTextContent(
      'Base seed (editable): 42. Iterations: 10. Max ticks: 10000.',
    )
  })

  it('shows the submitted settings and evidence after the form changes during submission', async () => {
    const detail = completedBatchDetail()
    detail.base_seed = 71
    const provenance = detail.provenance!
    provenance.base_seed = 71
    provenance.seeds = [71, 72, 73]
    provenance.runs.forEach((run, index) => { run.seed = provenance.seeds[index]! })
    let acknowledge!: (id: string) => void
    const batchId = new Promise<string>((resolve) => { acknowledge = resolve })
    const source = { school_config: { unit_assignments: { 'blue-batch-0001': 'maneuverist' } } }
    const fetchMock = mockCompletedBatch(detail, () => batchId, source)
    const queryClient = createTestQueryClient()
    renderWithProviders(<BatchPanel />, { queryClient })

    const user = await submitThreeIterationBatch(71)
    const preview = screen.getByRole('region', { name: FORM_SETTINGS })
    expect(preview).toHaveTextContent('blue-batch-0001: maneuverist')
    expect(preview).toHaveTextContent('Base seed (editable): 71. Iterations: 3. Max ticks: 10000.')
    expect(preview).toHaveTextContent(
      'Metrics in request order: blue_active, blue_destroyed, red_active, red_destroyed.',
    )
    const seedInput = screen.getAllByRole('spinbutton')[1]!
    await user.clear(seedInput)
    await user.type(seedInput, '90')
    expect(preview).toHaveTextContent('Base seed (editable): 90.')
    queryClient.setQueryData(['scenarios', '73_easting'], { name: '73_easting', config: {} })
    await waitFor(() => expect(preview).toHaveTextContent('none specified'))
    expect(screen.queryByRole('region', { name: RESULT_SETTINGS })).not.toBeInTheDocument()
    acknowledge(detail.batch_id)

    const result = await screen.findByRole('region', { name: RESULT_SETTINGS })
    expect(result).toHaveTextContent('blue-batch-0001: maneuverist (3/3 iterations)')
    expect(result).toHaveTextContent('Base seed (editable): 71. Iterations: 3. Max ticks: 10000.')
    expect(result).toHaveTextContent('Batch ID: batch-1. Scenario: 73_easting.')
    expect(result).toHaveTextContent(
      'Metrics in request order: blue_active, blue_destroyed, red_active, red_destroyed.',
    )
    await screen.findByLabelText('Batch provenance')
    expect(screen.getByText('raw: [1,2,3]')).toBeInTheDocument()
    expect(screen.getAllByTestId('plotly-chart')).toHaveLength(4)
    expect(screen.getByText('71, 72, 73')).toBeInTheDocument()
    expect(screen.getByText('1'.repeat(40), { exact: false })).toBeInTheDocument()
    expect(screen.getByText('6'.repeat(64))).toBeInTheDocument()
    expect(screen.getByText('7'.repeat(64))).toBeInTheDocument()
    expect(screen.getByText('8'.repeat(64))).toBeInTheDocument()
    const submittedRequest = fetchMock.mock.calls.find(([url]) => (
      (typeof url === 'string' ? url : url.toString()) === '/api/runs/batch'
    ))
    expect(JSON.parse(String(submittedRequest?.[1]?.body))).toEqual({
      scenario: '73_easting',
      base_seed: 71,
      num_iterations: 3,
      max_ticks: 10000,
      metrics: [
        'blue_active',
        'blue_destroyed',
        'red_active',
        'red_destroyed',
      ],
    })
  })

  it('restores the acknowledged result after a failed repeat and switches only on acknowledgment', async () => {
    const previous = completedBatchDetail()
    let failRepeat!: (error: Error) => void
    const repeatId = new Promise<string>((_, reject) => { failRepeat = reject })
    let acknowledgeRetry!: (id: string) => void
    const retryId = new Promise<string>((resolve) => { acknowledgeRetry = resolve })
    const acknowledge = vi.fn<() => Promise<string>>()
      .mockResolvedValueOnce(previous.batch_id)
      .mockReturnValueOnce(repeatId)
      .mockReturnValueOnce(retryId)
    const fetchMock = mockCompletedBatch(previous, acknowledge)
    const queryClient = createTestQueryClient()
    renderWithProviders(<BatchPanel />, { queryClient })
    const user = await submitThreeIterationBatch()
    await screen.findByRole('region', { name: RESULT_SETTINGS })

    const seedInput = screen.getAllByRole('spinbutton')[1]!
    await user.clear(seedInput)
    await user.type(seedInput, '90')
    fetchMock.mockClear()
    await user.click(screen.getByRole('button', { name: 'Run Batch' }))
    expect(await screen.findByRole('button', { name: 'Submitting...' })).toBeDisabled()
    expect(screen.queryByRole('region', { name: RESULT_SETTINGS })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Batch provenance')).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    await queryClient.invalidateQueries({ queryKey: ['batch', previous.batch_id] })
    expect(fetchMock.mock.calls.map(([url]) => url)).not.toContain(`/api/runs/batch/${previous.batch_id}`)
    failRepeat(new Error('Repeat submission failed'))

    expect(await screen.findByText('Repeat submission failed')).toBeInTheDocument()
    const restored = await screen.findByRole('region', { name: RESULT_SETTINGS })
    expect(restored).toHaveTextContent(`Batch ID: ${previous.batch_id}.`)
    expect(restored).toHaveTextContent('Base seed (editable): 42. Iterations: 3. Max ticks: 10000.')
    expect(screen.getByRole('region', { name: FORM_SETTINGS })).toHaveTextContent('Base seed (editable): 90.')
    expect(screen.getByLabelText('Batch provenance')).toBeInTheDocument()

    await user.clear(seedInput)
    await user.type(seedInput, '42')
    // A disabled query may still expose cached data; it must not be displayed mid-POST.
    queryClient.setQueryData(['batch', null], previous)
    await user.click(screen.getByRole('button', { name: 'Run Batch' }))
    expect(await screen.findByRole('button', { name: 'Submitting...' })).toBeDisabled()
    expect(screen.queryByRole('region', { name: RESULT_SETTINGS })).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    // The next GET returns the old batch, identical in all settings but ID.
    acknowledgeRetry('batch-2')
    expect(await screen.findByRole('alert')).toHaveTextContent('does not match the submitted request')
    expect(screen.queryByRole('region', { name: RESULT_SETTINGS })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Batch provenance')).not.toBeInTheDocument()
    expect(screen.queryByText('Repeat submission failed')).not.toBeInTheDocument()

    const next = { ...previous, batch_id: 'batch-3' }
    mockCompletedBatch(next)
    await user.click(screen.getByRole('button', { name: 'Run Batch' }))
    expect(await screen.findByRole('region', { name: RESULT_SETTINGS })).toHaveTextContent('Batch ID: batch-3.')
    expect(screen.getByLabelText('Batch provenance')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it.each(['raw evidence', 'ordered metrics'])('rejects completed response missing %s', async (missing) => {
    const detail = completedBatchDetail()
    if (missing === 'raw evidence') detail.raw_metrics = null
    else Object.assign(detail, { ordered_metrics: null })
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        missing === 'raw evidence'
          ? 'Completed batch rejected: completed batch is missing raw-vector or provenance evidence'
          : 'Completed batch rejected: completed batch metric order is invalid',
      )
    })
    expect(screen.queryByText('Distribution')).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: RESULT_SETTINGS })).not.toBeInTheDocument()
  })

  it('visibly rejects a completed response with a partial raw vector', async () => {
    const detail = completedBatchDetail()
    detail.raw_metrics!.red_destroyed = [1, 2]
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'raw metric red_destroyed must contain exactly 3 values',
      )
    })
    expect(screen.queryByText('Distribution')).not.toBeInTheDocument()
  })

  it('rejects provenance with the submitted scenario directory but a wrong filename', async () => {
    const detail = completedBatchDetail()
    detail.provenance!.scenario_path = (
      '/data/scenarios/73_easting/not-the-scenario.yaml'
    )
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Completed batch rejected: completed batch provenance identity is inconsistent',
      )
    })
    expect(screen.queryByText('Distribution')).not.toBeInTheDocument()
  })

  it('rejects a bare submitted scenario ID as resolved provenance', async () => {
    const detail = completedBatchDetail()
    detail.provenance!.scenario_path = '73_easting'
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Completed batch rejected: completed batch provenance identity is inconsistent',
      )
    })
    expect(screen.queryByText('Distribution')).not.toBeInTheDocument()
  })

  it('rejects a self-consistent metric subset that differs from the submitted contract', async () => {
    const detail = completedBatchDetail()
    detail.ordered_metrics = ['red_destroyed']
    detail.metrics = { red_destroyed: detail.metrics!.red_destroyed! }
    detail.raw_metrics = { red_destroyed: detail.raw_metrics!.red_destroyed! }
    detail.provenance!.ordered_metrics = ['red_destroyed']
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Completed batch rejected: completed batch does not match the submitted request',
      )
    })
    expect(screen.queryByText('Distribution')).not.toBeInTheDocument()
  })

  it('accepts additive reinforcement assignments with new IDs on authored sides', async () => {
    const detail = completedBatchDetail()
    for (const run of detail.provenance!.runs) {
      run.runtime_provenance = {
        ...run.runtime_provenance,
        arriving_unit_assignments: [{
          unit_id: `blue-reinforcement-${run.seed}`,
          side: 'blue',
          commander_profile_id: 'joint_campaign',
          doctrine_school_id: 'maneuverist',
        }],
      }
    }
    const arrival = detail.provenance!.runs[0]!.runtime_provenance.arriving_unit_assignments[0]!
    mockCompletedBatch(detail, undefined, {
      school_config: { unit_assignments: { [arrival.unit_id]: 'maneuverist', 'late-desk': 'unused' } },
    })
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await screen.findByLabelText('Batch provenance')
    const result = screen.getByRole('region', { name: RESULT_SETTINGS })
    expect(result).toHaveTextContent(`${arrival.unit_id}: maneuverist (1/3 iterations)`)
    expect(result).toHaveTextContent('late-desk: not observed in these iterations')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByText('raw: [1,2,3]')).toBeInTheDocument()
  })

  it('exposes stored schools even when the named scenario no longer matches the preview', async () => {
    mockCompletedBatch(completedBatchDetail(), undefined, {
      school_config: { unit_assignments: { 'blue-batch-0001': 'another-school' } },
    })
    renderWithProviders(<BatchPanel />)
    await submitThreeIterationBatch()
    const result = await screen.findByRole('region', { name: RESULT_SETTINGS })
    expect(result).toHaveTextContent(
      'blue-batch-0001: maneuverist (3/3 iterations) — preview specified another-school.',
    )
    expect(result).toHaveTextContent(
      'blue-batch-0002: maneuverist (3/3 iterations) — no exact-unit entry in the preview',
    )
    expect(screen.getByLabelText('Batch provenance')).toBeInTheDocument()
  })

  it('rejects zero-tick evidence for a supposedly terminal run', async () => {
    const detail = completedBatchDetail()
    detail.provenance!.runs[0]!.ticks_executed = 0
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Completed batch rejected: batch run 0 is incomplete',
      )
    })
  })

  it('rejects an unsupported terminal condition', async () => {
    const detail = completedBatchDetail()
    detail.provenance!.runs[0]!.condition_type = 'fabricated_terminal'
    mockCompletedBatch(detail)
    renderWithProviders(<BatchPanel />)

    await submitThreeIterationBatch()

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Completed batch rejected: batch run 0 is incomplete',
      )
    })
  })
})
