import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { CommanderPicker } from '../../../pages/editor/CommanderPicker'
import { editorReducer } from '../../../hooks/useScenarioEditor'
import { useReducer } from 'react'

const MODERN_COMMANDERS = [
  { profile_id: 'aggressive_armor', display_name: 'Aggressive Armor Commander', requires_school: false },
  { profile_id: 'balanced_default', display_name: 'Balanced Commander', requires_school: false },
]

const WW2_COMMANDERS = [
  ...MODERN_COMMANDERS,
  { profile_id: 'aggressive_patton', display_name: 'Aggressive Patton-type Commander', requires_school: false },
  { profile_id: 'operational_zhukov', display_name: 'Operational Zhukov-type Commander', requires_school: true },
]

function mockCommanderApi() {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = String(input)
    if (url === '/api/meta/commanders?era=ww2') {
      return Response.json(WW2_COMMANDERS)
    }
    if (url === '/api/meta/commanders?era=modern') {
      return Response.json(MODERN_COMMANDERS)
    }
    return Response.json({ detail: 'Invalid era ID.' }, { status: 400 })
  })
}

function StatefulCommanderPicker({ initialConfig }: { initialConfig: Record<string, unknown> }) {
  const [state, dispatch] = useReducer(editorReducer, {
    config: structuredClone(initialConfig),
    validationErrors: [],
    isDirty: false,
  })
  return (
    <>
      <button
        type="button"
        onClick={() => dispatch({ type: 'SET_FIELD', path: ['era'], value: 'modern' })}
      >
        Switch to modern
      </button>
      <CommanderPicker config={state.config} dispatch={dispatch} />
      <output data-testid="config-json">{JSON.stringify(state.config)}</output>
    </>
  )
}

function renderStateful(initialConfig: Record<string, unknown>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <StatefulCommanderPicker initialConfig={initialConfig} />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('CommanderPicker', () => {
  it('loads era-specific commanders, warns on partial assignment, and binds canonical sides[].commander_profile', async () => {
    mockCommanderApi()
    renderStateful({
      era: 'ww2',
      sides: [
        { side: 'blue', units: [{ unit_type: 'sherman_m4a3', count: 1 }] },
        { side: 'red', units: [{ unit_type: 'panther', count: 1 }] },
      ],
    })

    const blueSelect = await screen.findByLabelText('Commander profile for blue')
    const redSelect = screen.getByLabelText('Commander profile for red')
    await screen.findAllByRole('option', { name: /Aggressive Patton-type Commander/ })

    // Assigning only one side warns that all sides must be assigned or cleared.
    fireEvent.change(blueSelect, { target: { value: 'aggressive_patton' } })
    expect(screen.getByRole('alert')).toHaveTextContent(/Missing: red/i)

    // Assigning the second side resolves partial warning; requires_school triggers school prompt.
    fireEvent.change(redSelect, { target: { value: 'operational_zhukov' } })
    expect(screen.queryByText(/Missing: red/i)).not.toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent(/require an enabled Doctrinal Schools registry/i)

    fireEvent.click(screen.getByRole('button', { name: 'Enable Doctrinal Schools' }))
    const saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.sides[0].commander_profile).toBe('aggressive_patton')
    expect(saved.sides[1].commander_profile).toBe('operational_zhukov')
    expect(saved.school_config).toEqual({ unit_assignments: {} })
  })

  it('preserves draft and flags incompatible profiles across an era switch with atomic clear recovery', async () => {
    mockCommanderApi()
    renderStateful({
      era: 'ww2',
      sides: [
        { side: 'blue', commander_profile: 'aggressive_patton', units: [{ unit_type: 'sherman_m4a3', count: 1 }] },
        { side: 'red', commander_profile: 'balanced_default', units: [{ unit_type: 'panther', count: 1 }] },
      ],
      commander_config: { ooda_speed_base_mult: 1.0 },
    })

    await screen.findAllByRole('option', { name: /Aggressive Patton-type Commander/ })
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()

    // Switch era from ww2 to modern: aggressive_patton is not in modern catalog!
    fireEvent.click(screen.getByRole('button', { name: 'Switch to modern' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/Incompatible with era "modern": blue \(aggressive_patton\)/)

    // Atomic clear restores all-side validity and removes commander_config.
    fireEvent.click(screen.getByRole('button', { name: 'Clear all commander profiles' }))
    const saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.sides[0].commander_profile).toBeUndefined()
    expect(saved.sides[1].commander_profile).toBeUndefined()
    expect(saved.commander_config).toBeUndefined()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('preserves existing profiles when the commander catalog endpoint fails', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ detail: 'unavailable' }, { status: 503 }))
    renderStateful({
      era: 'modern',
      sides: [
        { side: 'blue', commander_profile: 'aggressive_armor', units: [] },
        { side: 'red', commander_profile: 'balanced_default', units: [] },
      ],
    })

    expect(await screen.findByRole('alert')).toHaveTextContent(/Commander catalog unavailable/i)
    expect(screen.getByLabelText('Commander profile for blue')).toHaveValue('aggressive_armor')
    expect(screen.getByLabelText('Commander profile for red')).toHaveValue('balanced_default')
  })
})
