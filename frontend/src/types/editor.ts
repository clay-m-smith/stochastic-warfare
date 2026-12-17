// Types for the scenario editor (Phase 36)
import type {
  OpenApiMaterializedSchema,
  OpenApiSchema,
} from './openapi.generated'

export type RunFromConfigRequest = OpenApiSchema<'RunFromConfigRequest'>
export type ValidateConfigResponse =
  OpenApiMaterializedSchema<'ValidateConfigResponse'>

export interface EditorUnitEntry {
  unit_type: string
  count: number
}

export type MoraleInitial =
  | 'STEADY'
  | 'SHAKEN'
  | 'BROKEN'
  | 'ROUTED'
  | 'SURRENDERED'

export interface EditorSideConfig {
  side: string
  units: EditorUnitEntry[]
  experience_level?: number
  morale_initial?: MoraleInitial
  commander_profile?: string
}

export interface EditorState {
  config: Record<string, unknown>
  validationErrors: string[]
  isDirty: boolean
}

export type EditorAction =
  | { type: 'INIT'; config: Record<string, unknown> }
  | { type: 'SET_FIELD'; path: string[]; value: unknown }
  | { type: 'SET_TERRAIN_FIELD'; field: string; value: unknown }
  | { type: 'SET_WEATHER_FIELD'; field: string; value: unknown }
  | { type: 'UPDATE_SIDE'; sideIndex: number; side: EditorSideConfig }
  | { type: 'ADD_UNIT'; sideIndex: number; unit_type: string }
  | { type: 'REMOVE_UNIT'; sideIndex: number; unitIndex: number }
  | { type: 'SET_UNIT_COUNT'; sideIndex: number; unitIndex: number; count: number }
  | { type: 'TOGGLE_CONFIG'; key: string; enabled: boolean }
  | { type: 'SET_COMMANDER_PROFILE'; sideIndex: number; profileId: string }
  | { type: 'CLEAR_ALL_COMMANDER_PROFILES' }
  | { type: 'SET_UNIT_SCHOOL'; unitId: string; schoolId: string }
  | { type: 'SET_SIDE_UNIT_SCHOOLS'; unitIds: string[]; schoolId: string }
  | { type: 'SET_SPACE_CONFIG'; spaceConfig: Record<string, unknown> | null; enableSpaceEffects?: boolean }
  | { type: 'SET_OPTIONAL_CONFIG_FIELD'; block: 'escalation_config' | 'dew_config'; field: string; value: unknown }
  | { type: 'REMOVE_OPTIONAL_CONFIG_KEYS'; block: 'escalation_config' | 'dew_config'; keys: string[] }
  | { type: 'SET_CALIBRATION'; key: string; value: number | boolean }
  | { type: 'SET_SIDE_CALIBRATION'; side: string; field: string; value: number }
  | { type: 'SET_VICTORY_WEIGHT'; key: string; value: number }
  | { type: 'SET_VALIDATION'; errors: string[] }
