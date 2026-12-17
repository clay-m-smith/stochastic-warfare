/**
 * Authoritative optional-subsystem defaults and Phase 137 strict field contracts
 * for the scenario editor. Zero retired `enable_*` markers or proxy defaults.
 */

export const CONFIG_DEFAULTS: Readonly<Record<string, Readonly<Record<string, unknown>>>> = {
  ew_config: { enable_ew: true },
  cbrn_config: { enable_cbrn: true },
  escalation_config: {},
  dew_config: {},
  school_config: { unit_assignments: {} },
}

export const CONFIG_CREATION_LIMITATIONS: Readonly<Record<string, string>> = {
  space_config:
    'Space requires explicit catalog constellation IDs matching scenario sides. Select compatible catalog constellations in the Space Configuration panel below.',
}

export function configCreationLimitation(key: string): string | undefined {
  return CONFIG_CREATION_LIMITATIONS[key]
}

export const ESCALATION_DEFAULT_THRESHOLDS: readonly number[] = [
  0.0, 0.15, 0.25, 0.35, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95,
]

export const ESCALATION_DEFAULT_WEIGHTS = {
  casualty: 0.3,
  supply: 0.2,
  morale: 0.2,
  stalemate: 0.15,
  political: 0.15,
  stalemate_normalize_s: 259200.0,
} as const

export const ESCALATION_ALLOWED_KEYS = new Set([
  'entry_thresholds',
  'hysteresis_factor',
  'desperation_weights',
  'cooldown_s',
])

export const RETIRED_ESCALATION_KEYS = new Set(['enable_escalation'])

export interface DewFieldSpec {
  key: string
  label: string
  defaultValue: number
  min: number
  max?: number
  step: number
  strictlyPositive?: boolean
}

export const DEW_FIELD_SPECS: readonly DewFieldSpec[] = [
  { key: 'cooldown_multiplier', label: 'Cooldown Multiplier', defaultValue: 1.5, min: 0.05, step: 0.1, strictlyPositive: true },
  { key: 'min_transmittance', label: 'Min Transmittance', defaultValue: 0.01, min: 0, max: 1, step: 0.01 },
  { key: 'default_target_thermal_mass_kj', label: 'Default Target Thermal Mass (kJ)', defaultValue: 50.0, min: 1, step: 5, strictlyPositive: true },
  { key: 'base_extinction_per_km', label: 'Base Extinction (/km)', defaultValue: 0.2, min: 0, step: 0.05 },
  { key: 'humidity_extinction_coeff', label: 'Humidity Extinction Coeff', defaultValue: 0.5, min: 0, step: 0.05 },
  { key: 'precipitation_extinction_coeff', label: 'Precipitation Extinction Coeff', defaultValue: 0.02, min: 0, step: 0.01 },
  { key: 'fog_extinction_per_km', label: 'Fog Extinction (/km)', defaultValue: 10.0, min: 0, step: 0.5 },
  { key: 'hpm_reference_range_m', label: 'HPM Reference Range (m)', defaultValue: 300.0, min: 1, step: 25, strictlyPositive: true },
  { key: 'hpm_shielding_reduction', label: 'HPM Shielding Reduction', defaultValue: 0.3, min: 0, max: 1, step: 0.05 },
  { key: 'hpm_base_pk', label: 'HPM Base Pk', defaultValue: 0.9, min: 0, max: 1, step: 0.05 },
]

export const DEW_ALLOWED_KEYS = new Set(DEW_FIELD_SPECS.map((spec) => spec.key))

export const RETIRED_DEW_KEYS = new Set([
  'enable_dew',
  'enable_laser',
  'dew_fire_probability',
  'armored_target_thermal_mass_kj',
])
