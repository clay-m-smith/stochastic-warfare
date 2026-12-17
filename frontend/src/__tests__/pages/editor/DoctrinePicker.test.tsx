import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { useReducer } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { editorReducer } from '../../../hooks/useScenarioEditor'
import { DoctrinePicker } from '../../../pages/editor/DoctrinePicker'

const MOCK_SCHOOLS = [
  { school_id: 'maneuverist', display_name: 'Maneuver Warfare', description: '', ooda_multiplier: 1.2, risk_tolerance: 'high' },
  { school_id: 'attrition', display_name: 'Attrition', description: '', ooda_multiplier: 0.9, risk_tolerance: 'low' },
]

function StatefulDoctrinePicker({ initialConfig }: { initialConfig: Record<string, unknown> }) {
  const [state, dispatch] = useReducer(editorReducer, {
    config: structuredClone(initialConfig),
    validationErrors: [],
    isDirty: false,
  })
  return (
    <>
      <DoctrinePicker config={state.config} dispatch={dispatch} />
      <output data-testid="config-json">{JSON.stringify(state.config)}</output>
    </>
  )
}

function renderStateful(initialConfig: Record<string, unknown>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json(MOCK_SCHOOLS))
  return render(
    <QueryClientProvider client={qc}>
      <StatefulDoctrinePicker initialConfig={initialConfig} />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('DoctrinePicker', () => {
  it('assigns canonical exact-unit school_config.unit_assignments across initial and arriving units with zero proxy fields', async () => {
    renderStateful({
      sides: [
        { side: 'blue', units: [{ unit_type: 'm1a2', count: 2 }] },
        { side: 'red', units: [{ unit_type: 't72m', count: 1 }] },
      ],
      reinforcements: [
        { side: 'blue', arrival_time_s: 120, units: [{ unit_type: 'm1a2', count: 1 }] },
      ],
    })

    await screen.findByLabelText('Doctrinal school for blue_m1a2_0000')
    await screen.findAllByRole('option', { name: /Maneuver Warfare/ })
    expect(screen.getByLabelText('Doctrinal school for reinforce_blue_0000_m1a2_0000')).toBeInTheDocument()

    // Side-wide exact-unit policy applies maneuverist to all planned blue units (initial + arriving).
    const blueSideSelect = screen.getByLabelText('Apply school to all blue units')
    fireEvent.change(blueSideSelect, { target: { value: 'maneuverist' } })
    fireEvent.click(screen.getByRole('button', { name: 'Apply to all blue units' }))

    // Individual unit override on red_t72m_0000.
    fireEvent.change(screen.getByLabelText('Doctrinal school for red_t72m_0000'), {
      target: { value: 'attrition' },
    })

    const saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.school_config).toEqual({
      unit_assignments: {
        blue_m1a2_0000: 'maneuverist',
        blue_m1a2_0001: 'maneuverist',
        reinforce_blue_0000_m1a2_0000: 'maneuverist',
        red_t72m_0000: 'attrition',
      },
    })
    // Zero legacy proxy fields!
    expect(saved.school_config).not.toHaveProperty('side_defaults')
    expect(saved.school_config).not.toHaveProperty('blue_school')
    expect(saved.school_config).not.toHaveProperty('red_school')
    expect(saved.school_config).not.toHaveProperty('enable_schools')
  })

  it('flags legacy proxy keys and stale out-of-roster unit assignments with explicit cleanup controls', async () => {
    renderStateful({
      sides: [
        { side: 'blue', units: [{ unit_type: 'm1a2', count: 1 }] },
        { side: 'red', units: [{ unit_type: 't72m', count: 1 }] },
      ],
      school_config: {
        side_defaults: { blue: 'maneuverist' },
        unit_assignments: {
          ghost_unit_9999: 'attrition',
        },
      },
    })

    const alerts = await screen.findAllByRole('alert')
    expect(alerts.some((a) => /Unsupported proxy or unknown keys.*side_defaults/i.test(a.textContent ?? ''))).toBe(true)
    expect(alerts.some((a) => /ghost_unit_9999/.test(a.textContent ?? ''))).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    const afterStale = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(afterStale.school_config.unit_assignments).toEqual({})
    expect(afterStale.school_config).not.toHaveProperty('side_defaults')
  })
})
