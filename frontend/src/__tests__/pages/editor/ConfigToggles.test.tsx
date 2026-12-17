import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { useReducer } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { editorReducer } from '../../../hooks/useScenarioEditor'
import { ConfigToggles } from '../../../pages/editor/ConfigToggles'

const MOCK_ERAS = [
  { name: 'MODERN', value: 'modern', disabled_modules: [] },
  { name: 'WW2', value: 'ww2', disabled_modules: ['space', 'gps'] },
]

const MOCK_SPACE_CATALOG = {
  constellations: [
    {
      constellation_id: 'glonass',
      display_name: 'GLONASS',
      side: 'red',
      constellation_type: 'GLONASS',
      sensor_type: 'none',
      num_satellites: 24,
      supports_imint_fusion: false,
      min_altitude_km: 19137,
      max_altitude_km: 19137,
      satellite_ids: ['glonass_p0_s0'],
    },
    {
      constellation_id: 'worldview3_reference_optical',
      display_name: 'WorldView-3 Public Reference Optical',
      side: 'blue',
      constellation_type: 'IMAGING_OPTICAL',
      sensor_type: 'optical',
      num_satellites: 1,
      supports_imint_fusion: true,
      min_altitude_km: 617,
      max_altitude_km: 617,
      satellite_ids: ['worldview3_reference_optical_p0_s0'],
    },
  ],
  asat_weapons: [
    {
      weapon_id: 'nudol_asat',
      display_name: 'PL-19 Nudol',
      asat_type: 'DIRECT_ASCENT_KKV',
      production_supported: true,
      min_altitude_km: 200,
      max_altitude_km: 1500,
    },
    {
      weapon_id: 'ground_laser_dazzle',
      display_name: 'Ground-Based Laser Dazzle',
      asat_type: 'GROUND_LASER_DAZZLE',
      production_supported: false,
      min_altitude_km: 200,
      max_altitude_km: 2000,
    },
  ],
}

function mockCatalogApi(spaceCatalog: unknown = MOCK_SPACE_CATALOG) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = String(input)
    if (url === '/api/meta/eras') return Response.json(MOCK_ERAS)
    if (url === '/api/meta/space-catalog') {
      if (spaceCatalog instanceof Response) return spaceCatalog
      return Response.json(spaceCatalog)
    }
    return Response.json([])
  })
}

function StatefulConfigToggles({ initialConfig }: { initialConfig: Record<string, unknown> }) {
  const [state, dispatch] = useReducer(editorReducer, {
    config: structuredClone(initialConfig),
    validationErrors: [],
    isDirty: false,
  })
  return (
    <>
      <ConfigToggles config={state.config} dispatch={dispatch} />
      <output data-testid="config-json">{JSON.stringify(state.config)}</output>
    </>
  )
}

function renderStateful(initialConfig: Record<string, unknown>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <StatefulConfigToggles initialConfig={initialConfig} />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.restoreAllMocks()
})

describe('ConfigToggles', () => {
  it('enables catalog-backed Space configuration only via explicit compatible catalog IDs and binds IMINT fusion + ASAT', async () => {
    mockCatalogApi()
    renderStateful({
      era: 'modern',
      duration_hours: 4,
      sides: [
        { side: 'blue', units: [{ unit_type: 'm1a2', count: 1 }] },
        { side: 'red', units: [{ unit_type: 't72m', count: 1 }] },
      ],
    })

    // Bare Space checkbox stays disabled until explicit catalog constellation selection.
    expect(screen.getByLabelText('Space')).toBeDisabled()

    const wv3 = await screen.findByLabelText(/WorldView-3 Public Reference Optical/)
    fireEvent.click(wv3)
    expect(screen.getByLabelText('Space')).toBeChecked()
    expect(screen.getByLabelText('Space')).toBeEnabled()

    // Enable IMINT fusion -> automatically binds enable_space_effects=true.
    fireEvent.click(screen.getByLabelText('IMINT fusion for worldview3_reference_optical'))
    let saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.space_config).toEqual({
      enable_space: true,
      constellation_ids: ['worldview3_reference_optical'],
      imint_fusion_constellation_ids: ['worldview3_reference_optical'],
    })
    expect(saved.calibration_overrides).toEqual({ enable_space_effects: true })

    // Schedule a compatible KKV ASAT order from opposing side (red -> blue WorldView-3 @ 617km).
    fireEvent.change(screen.getByLabelText('ASAT asset side'), { target: { value: 'red' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add ASAT Order' }))
    saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.space_config.enable_asat).toBe(true)
    expect(saved.space_config.asat_assets).toEqual([
      { asset_id: 'red_nudol_asat_1', weapon_id: 'nudol_asat', side: 'red', rounds_available: 1 },
    ])
    expect(saved.space_config.asat_orders).toEqual([
      {
        order_id: 'asat_order_1',
        asset_id: 'red_nudol_asat_1',
        target_satellite_id: 'worldview3_reference_optical_p0_s0',
        execute_at_s: 600,
      },
    ])

    // Clearing ASAT removes enable_asat, asat_assets, and asat_orders while preserving constellations.
    fireEvent.click(screen.getByRole('button', { name: 'Clear ASAT orders' }))
    saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.space_config).toEqual({
      enable_space: true,
      constellation_ids: ['worldview3_reference_optical'],
      imint_fusion_constellation_ids: ['worldview3_reference_optical'],
    })

    // Unchecking Space removes space_config cleanly.
    fireEvent.click(screen.getByLabelText('Space'))
    saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.space_config).toBeUndefined()
  })

  it('blocks Space creation when era disables space or when no catalog constellations match scenario sides', async () => {
    mockCatalogApi()
    renderStateful({
      era: 'ww2',
      sides: [
        { side: 'blue', units: [] },
        { side: 'red', units: [] },
      ],
    })
    expect(await screen.findByRole('alert')).toHaveTextContent(/Space is disabled in era "ww2"/i)
    expect(screen.queryByLabelText(/WorldView-3/)).not.toBeInTheDocument()
  })

  it('disables unselected incompatible constellations and accurately reflects selected incompatible IDs', async () => {
    mockCatalogApi()
    renderStateful({
      era: 'modern',
      sides: [
        { side: 'allies', units: [] },
        { side: 'axis', units: [] },
      ],
      space_config: {
        enable_space: true,
        constellation_ids: ['worldview3_reference_optical'],
      },
    })
    expect(await screen.findByText(/No catalog constellations match scenario sides/i)).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent(/incompatible with scenario sides.*worldview3_reference_optical/i)

    // Selected incompatible constellation accurately reflects checked=true and can be unchecked,
    // while unselected incompatible constellation remains checked=false and disabled.
    const wv3 = screen.getByLabelText(/WorldView-3/)
    const glonass = screen.getByLabelText(/GLONASS/)
    expect(wv3).toBeChecked()
    expect(wv3).toBeEnabled()
    expect(glonass).not.toBeChecked()
    expect(glonass).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Add ASAT Order' })).not.toBeInTheDocument()

    fireEvent.click(wv3)
    const saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.space_config).toBeUndefined()
    expect(screen.getByLabelText(/WorldView-3/)).not.toBeChecked()
    expect(screen.getByLabelText(/WorldView-3/)).toBeDisabled()
  })

  it('aligns Escalation and DEW controls with strict Phase 137 schemas without retired markers', async () => {
    mockCatalogApi()
    renderStateful({
      era: 'modern',
      sides: [
        { side: 'blue', units: [] },
        { side: 'red', units: [] },
      ],
    })

    // Toggle Escalation and DEW on -> presence-only {} without enable_* markers.
    fireEvent.click(screen.getByLabelText('Escalation'))
    fireEvent.click(screen.getByLabelText('Directed Energy'))
    let saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.escalation_config).toEqual({})
    expect(saved.dew_config).toEqual({})

    // Edit real Phase 137 fields.
    fireEvent.change(screen.getByLabelText('Escalation cooldown_s'), { target: { value: '1800' } })
    fireEvent.change(screen.getByLabelText('Escalation hysteresis_factor'), { target: { value: '0.65' } })
    fireEvent.change(screen.getByLabelText('DEW cooldown_multiplier'), { target: { value: '2.5' } })
    fireEvent.change(screen.getByLabelText('DEW min_transmittance'), { target: { value: '0.05' } })

    saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.escalation_config).toEqual({ cooldown_s: 1800, hysteresis_factor: 0.65 })
    expect(saved.dew_config).toEqual({ cooldown_multiplier: 2.5, min_transmittance: 0.05 })
    expect(saved.escalation_config).not.toHaveProperty('enable_escalation')
    expect(saved.dew_config).not.toHaveProperty('enable_dew')
    expect(saved.dew_config).not.toHaveProperty('dew_fire_probability')
  })

  it('detects and removes retired Escalation/DEW keys from imported drafts', async () => {
    mockCatalogApi()
    renderStateful({
      era: 'modern',
      sides: [{ side: 'blue', units: [] }, { side: 'red', units: [] }],
      escalation_config: { enable_escalation: true, cooldown_s: 900 },
      dew_config: { enable_dew: true, dew_fire_probability: 0.5, cooldown_multiplier: 2 },
    })

    const alerts = await screen.findAllByRole('alert')
    expect(alerts.some((a) => /enable_escalation/.test(a.textContent ?? ''))).toBe(true)
    expect(alerts.some((a) => /enable_dew, dew_fire_probability/.test(a.textContent ?? ''))).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Remove unsupported keys' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remove retired keys' }))

    const saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.escalation_config).toEqual({ cooldown_s: 900 })
    expect(saved.dew_config).toEqual({ cooldown_multiplier: 2 })
  })

  it('rejects empty threshold tokens without coercing to 0 and accepts valid monotonic thresholds', async () => {
    mockCatalogApi()
    renderStateful({
      era: 'modern',
      sides: [{ side: 'blue', units: [] }, { side: 'red', units: [] }],
      escalation_config: {},
    })

    const thresholdInput = screen.getByLabelText('Escalation entry_thresholds') as HTMLInputElement
    const partial = '0, , 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.90, 0.95'
    fireEvent.change(thresholdInput, { target: { value: partial } })

    expect(thresholdInput.value).toBe(partial)
    expect(screen.getByRole('alert')).toHaveTextContent('All entry thresholds must be finite numbers.')
    let saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.escalation_config).toEqual({})

    const valid = '0, 0.12, 0.24, 0.36, 0.48, 0.6, 0.7, 0.8, 0.88, 0.94, 0.99'
    fireEvent.change(thresholdInput, { target: { value: valid } })

    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    saved = JSON.parse(screen.getByTestId('config-json').textContent!)
    expect(saved.escalation_config.entry_thresholds).toEqual([
      0, 0.12, 0.24, 0.36, 0.48, 0.6, 0.7, 0.8, 0.88, 0.94, 0.99,
    ])
  })
})
