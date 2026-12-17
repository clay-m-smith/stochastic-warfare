import { useReducer } from 'react'
import {
  CONFIG_DEFAULTS,
  configCreationLimitation,
} from '../lib/editorConfigCapabilities'
import type { EditorAction, EditorState } from '../types/editor'

function setNested(obj: Record<string, unknown>, path: string[], value: unknown): Record<string, unknown> {
  if (path.length === 0) return obj
  const key = path[0]!
  if (path.length === 1) {
    return { ...obj, [key]: value }
  }
  const rest = path.slice(1)
  const child = (obj[key] as Record<string, unknown>) ?? {}
  return { ...obj, [key]: setNested({ ...child }, rest, value) }
}

function getSides(config: Record<string, unknown>): Record<string, unknown>[] {
  const sides = config.sides
  if (Array.isArray(sides)) return sides as Record<string, unknown>[]
  return []
}

function setSides(config: Record<string, unknown>, sides: Record<string, unknown>[]): Record<string, unknown> {
  return { ...config, sides }
}

function readSchoolAssignments(config: Record<string, unknown>): Record<string, string> {
  const existingSchool = (config.school_config as Record<string, unknown> | undefined) ?? {}
  if (
    existingSchool.unit_assignments
    && typeof existingSchool.unit_assignments === 'object'
    && !Array.isArray(existingSchool.unit_assignments)
  ) {
    return { ...(existingSchool.unit_assignments as Record<string, string>) }
  }
  return {}
}

function applyAction(state: EditorState, action: EditorAction): EditorState {
  switch (action.type) {
    case 'INIT':
      return { config: structuredClone(action.config), validationErrors: [], isDirty: false }

    case 'SET_FIELD':
      return { ...state, config: setNested(state.config, action.path, action.value), isDirty: true }

    case 'SET_TERRAIN_FIELD': {
      const terrain = (state.config.terrain as Record<string, unknown>) ?? {}
      return {
        ...state,
        config: { ...state.config, terrain: { ...terrain, [action.field]: action.value } },
        isDirty: true,
      }
    }

    case 'SET_WEATHER_FIELD': {
      const weather = (state.config.weather_conditions as Record<string, unknown>) ?? {}
      return {
        ...state,
        config: { ...state.config, weather_conditions: { ...weather, [action.field]: action.value } },
        isDirty: true,
      }
    }

    case 'UPDATE_SIDE': {
      const sides = [...getSides(state.config)]
      sides[action.sideIndex] = action.side as unknown as Record<string, unknown>
      return { ...state, config: setSides(state.config, sides), isDirty: true }
    }

    case 'ADD_UNIT': {
      const sides = getSides(state.config).map((s) => ({ ...s }))
      const side = sides[action.sideIndex]
      if (side) {
        const units = [...((side.units as Record<string, unknown>[]) ?? [])]
        units.push({ unit_type: action.unit_type, count: 1 })
        sides[action.sideIndex] = { ...side, units }
      }
      return { ...state, config: setSides(state.config, sides), isDirty: true }
    }

    case 'REMOVE_UNIT': {
      const sides = getSides(state.config).map((s) => ({ ...s }))
      const side = sides[action.sideIndex]
      if (side) {
        const units = [...((side.units as Record<string, unknown>[]) ?? [])]
        units.splice(action.unitIndex, 1)
        sides[action.sideIndex] = { ...side, units }
      }
      return { ...state, config: setSides(state.config, sides), isDirty: true }
    }

    case 'SET_UNIT_COUNT': {
      const sides = getSides(state.config).map((s) => ({ ...s }))
      const side = sides[action.sideIndex]
      if (side) {
        const units = ((side.units as Record<string, unknown>[]) ?? []).map((u) => ({ ...u }))
        if (units[action.unitIndex]) {
          units[action.unitIndex] = { ...units[action.unitIndex], count: action.count }
        }
        sides[action.sideIndex] = { ...side, units }
      }
      return { ...state, config: setSides(state.config, sides), isDirty: true }
    }

    case 'TOGGLE_CONFIG': {
      const next = { ...state.config }
      if (action.enabled) {
        const defaultConfig = CONFIG_DEFAULTS[action.key]
        if (!defaultConfig) {
          const limitation =
            configCreationLimitation(action.key) ??
            `Adding ${action.key} is unsupported because no production default is declared.`
          return { ...state, validationErrors: [limitation] }
        }
        next[action.key] = structuredClone(defaultConfig)
      } else {
        delete next[action.key]
      }
      return { ...state, config: next, isDirty: true }
    }

    case 'SET_COMMANDER_PROFILE': {
      const sides = getSides(state.config).map((s) => ({ ...s }))
      const side = sides[action.sideIndex]
      if (!side) return state
      if (action.profileId) {
        sides[action.sideIndex] = { ...side, commander_profile: action.profileId }
      } else {
        const updated = { ...side }
        delete updated.commander_profile
        sides[action.sideIndex] = updated
      }
      return { ...state, config: setSides(state.config, sides), isDirty: true }
    }

    case 'CLEAR_ALL_COMMANDER_PROFILES': {
      const sides = getSides(state.config).map((s) => {
        const updated = { ...s }
        delete updated.commander_profile
        return updated
      })
      const next = setSides(state.config, sides)
      delete next.commander_config
      return { ...state, config: next, isDirty: true }
    }

    case 'SET_UNIT_SCHOOL': {
      const existingAssignments = readSchoolAssignments(state.config)
      if (action.schoolId) {
        existingAssignments[action.unitId] = action.schoolId
      } else {
        delete existingAssignments[action.unitId]
      }
      return {
        ...state,
        config: {
          ...state.config,
          school_config: { unit_assignments: existingAssignments },
        },
        isDirty: true,
      }
    }

    case 'SET_SIDE_UNIT_SCHOOLS': {
      const existingAssignments = readSchoolAssignments(state.config)
      for (const unitId of action.unitIds) {
        if (action.schoolId) {
          existingAssignments[unitId] = action.schoolId
        } else {
          delete existingAssignments[unitId]
        }
      }
      return {
        ...state,
        config: {
          ...state.config,
          school_config: { unit_assignments: existingAssignments },
        },
        isDirty: true,
      }
    }

    case 'SET_SPACE_CONFIG': {
      const next = { ...state.config }
      if (action.spaceConfig === null) {
        delete next.space_config
      } else {
        next.space_config = structuredClone(action.spaceConfig)
      }
      if (action.enableSpaceEffects) {
        const cal = (next.calibration_overrides as Record<string, unknown>) ?? {}
        next.calibration_overrides = { ...cal, enable_space_effects: true }
      }
      return { ...state, config: next, isDirty: true }
    }

    case 'SET_OPTIONAL_CONFIG_FIELD': {
      const existing =
        state.config[action.block]
        && typeof state.config[action.block] === 'object'
        && !Array.isArray(state.config[action.block])
          ? { ...(state.config[action.block] as Record<string, unknown>) }
          : {}
      if (action.value === undefined) {
        delete existing[action.field]
      } else {
        existing[action.field] = action.value
      }
      return {
        ...state,
        config: { ...state.config, [action.block]: existing },
        isDirty: true,
      }
    }

    case 'REMOVE_OPTIONAL_CONFIG_KEYS': {
      const current = state.config[action.block]
      if (!current || typeof current !== 'object' || Array.isArray(current)) return state
      const updated = { ...(current as Record<string, unknown>) }
      for (const key of action.keys) {
        delete updated[key]
      }
      return {
        ...state,
        config: { ...state.config, [action.block]: updated },
        isDirty: true,
      }
    }

    case 'SET_CALIBRATION': {
      const cal = (state.config.calibration_overrides as Record<string, unknown>) ?? {}
      return {
        ...state,
        config: { ...state.config, calibration_overrides: { ...cal, [action.key]: action.value } },
        isDirty: true,
      }
    }

    case 'SET_SIDE_CALIBRATION': {
      const cal = (state.config.calibration_overrides as Record<string, unknown>) ?? {}
      const so = (cal.side_overrides as Record<string, Record<string, unknown>>) ?? {}
      const sideObj = so[action.side] ?? {}
      return {
        ...state,
        config: {
          ...state.config,
          calibration_overrides: {
            ...cal,
            side_overrides: { ...so, [action.side]: { ...sideObj, [action.field]: action.value } },
          },
        },
        isDirty: true,
      }
    }

    case 'SET_VICTORY_WEIGHT': {
      const cal = (state.config.calibration_overrides as Record<string, unknown>) ?? {}
      const vw = (cal.victory_weights as Record<string, number>) ?? {}
      return {
        ...state,
        config: {
          ...state.config,
          calibration_overrides: {
            ...cal,
            victory_weights: { ...vw, [action.key]: action.value },
          },
        },
        isDirty: true,
      }
    }

    case 'SET_VALIDATION':
      return { ...state, validationErrors: action.errors }

    default:
      return state
  }
}

function editorReducer(state: EditorState, action: EditorAction): EditorState {
  // Count changes and removals can silently rebind a valid ordinal to another
  // group. Do not "repair" this by dropping the user's exact assignment.
  if (action.type === 'SET_UNIT_COUNT' || action.type === 'REMOVE_UNIT') {
    const block = state.config.school_config as { unit_assignments?: Record<string, unknown> } | undefined
    if (block?.unit_assignments && Object.keys(block.unit_assignments).length) {
      return { ...state, validationErrors: [
        'Changing group counts or removing groups can renumber exact units. Remove the school assignments first, edit the roster, then reassign.',
      ] }
    }
  }
  const next = applyAction(state, action)
  // Feedback (including local edit limitations) belongs to one immutable draft.
  return next.config !== state.config && next.validationErrors.length > 0
    ? { ...next, validationErrors: [] }
    : next
}

export function useScenarioEditor(initialConfig: Record<string, unknown>) {
  const [state, dispatch] = useReducer(editorReducer, {
    config: structuredClone(initialConfig),
    validationErrors: [],
    isDirty: false,
  })

  return { state, dispatch, config: state.config }
}

// Export for testing
export { editorReducer }
