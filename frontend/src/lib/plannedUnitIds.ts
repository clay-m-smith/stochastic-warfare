/**
 * Deterministic initial and reinforcement runtime unit identity derivation.
 *
 * Matches production `RuntimeForceBuilder.initial_specs` and
 * `ScenarioLoader._planned_unit_sides` exactly:
 * - Initial:       `${side}_${unit_type}_${unit_index:04d}`
 * - Reinforcement: `reinforce_${side}_${wave_ordinal:04d}_${unit_type}_${unit_index:04d}`
 */

export interface PlannedUnitEntry {
  unitId: string
  side: string
  unitType: string
  phase: 'initial' | 'reinforcement'
  waveOrdinal?: number
  arrivalTimeS?: number
}

export interface PlannedRosterTopology {
  units: PlannedUnitEntry[]
  sides: string[]
  error: string | null
}

function isNonEmptyTrimmedString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value === value.trim()
}

function pad4(index: number): string {
  return String(index).padStart(4, '0')
}

export function derivePlannedUnits(config: Record<string, unknown>): PlannedRosterTopology {
  const rawSides = config.sides
  if (rawSides === undefined) {
    return { units: [], sides: [], error: null }
  }
  if (!Array.isArray(rawSides)) {
    return { units: [], sides: [], error: 'Scenario sides are malformed.' }
  }

  const units: PlannedUnitEntry[] = []
  const sides: string[] = []
  const seenSides = new Set<string>()
  const seenUnitIds = new Set<string>()

  for (const rawSide of rawSides) {
    if (!rawSide || typeof rawSide !== 'object' || Array.isArray(rawSide)) {
      return { units: [], sides: [], error: 'Scenario contains a malformed side entry.' }
    }
    const sideRecord = rawSide as Record<string, unknown>
    if (!isNonEmptyTrimmedString(sideRecord.side)) {
      return { units: [], sides: [], error: 'Scenario side name must be a non-empty trimmed string.' }
    }
    const side = sideRecord.side
    if (seenSides.has(side)) {
      return { units: [], sides: [], error: `Duplicate scenario side '${side}'.` }
    }
    seenSides.add(side)
    sides.push(side)

    const rawUnits = sideRecord.units
    if (rawUnits === undefined) continue
    if (!Array.isArray(rawUnits)) {
      return { units: [], sides, error: `Side '${side}' units must be a list.` }
    }

    let unitIndex = 0
    for (const rawEntry of rawUnits) {
      if (!rawEntry || typeof rawEntry !== 'object' || Array.isArray(rawEntry)) {
        return { units: [], sides, error: `Side '${side}' contains a malformed unit group.` }
      }
      const entry = rawEntry as Record<string, unknown>
      if (!isNonEmptyTrimmedString(entry.unit_type)) {
        return { units: [], sides, error: `Side '${side}' contains an invalid unit_type.` }
      }
      const count = entry.count === undefined ? 1 : entry.count
      if (typeof count !== 'number' || !Number.isInteger(count) || count <= 0) {
        return { units: [], sides, error: `Side '${side}' unit '${entry.unit_type}' count must be a positive integer.` }
      }
      for (let i = 0; i < count; i += 1) {
        const unitId = `${side}_${entry.unit_type}_${pad4(unitIndex)}`
        if (seenUnitIds.has(unitId)) {
          return { units: [], sides, error: `Duplicate planned unit ID '${unitId}'.` }
        }
        seenUnitIds.add(unitId)
        units.push({
          unitId,
          side,
          unitType: entry.unit_type,
          phase: 'initial',
        })
        unitIndex += 1
      }
    }
  }

  const rawReinforcements = config.reinforcements
  if (rawReinforcements !== undefined) {
    if (!Array.isArray(rawReinforcements)) {
      return { units: [], sides, error: 'Scenario reinforcements must be a list.' }
    }
    for (let waveOrdinal = 0; waveOrdinal < rawReinforcements.length; waveOrdinal += 1) {
      const rawWave = rawReinforcements[waveOrdinal]
      if (!rawWave || typeof rawWave !== 'object' || Array.isArray(rawWave)) {
        return { units: [], sides, error: `Reinforcement wave ${waveOrdinal} is malformed.` }
      }
      const wave = rawWave as Record<string, unknown>
      if (!isNonEmptyTrimmedString(wave.side)) {
        return { units: [], sides, error: `Reinforcement wave ${waveOrdinal} has an invalid side.` }
      }
      if (!Array.isArray(wave.units)) {
        return { units: [], sides, error: `Reinforcement wave ${waveOrdinal} units must be a list.` }
      }
      const arrivalTimeS = typeof wave.arrival_time_s === 'number' && Number.isFinite(wave.arrival_time_s)
        ? wave.arrival_time_s
        : undefined
      let unitIndex = 0
      for (const rawEntry of wave.units) {
        if (!rawEntry || typeof rawEntry !== 'object' || Array.isArray(rawEntry)) {
          return { units: [], sides, error: `Reinforcement wave ${waveOrdinal} contains a malformed unit entry.` }
        }
        const entry = rawEntry as Record<string, unknown>
        if (!isNonEmptyTrimmedString(entry.unit_type)) {
          return { units: [], sides, error: `Reinforcement wave ${waveOrdinal} contains an invalid unit_type.` }
        }
        const count = entry.count === undefined ? 1 : entry.count
        if (typeof count !== 'number' || !Number.isInteger(count) || count <= 0) {
          return { units: [], sides, error: `Reinforcement wave ${waveOrdinal} unit count must be a positive integer.` }
        }
        for (let i = 0; i < count; i += 1) {
          const unitId = `reinforce_${wave.side}_${pad4(waveOrdinal)}_${entry.unit_type}_${pad4(unitIndex)}`
          if (seenUnitIds.has(unitId)) {
            return { units: [], sides, error: `Duplicate planned unit ID '${unitId}'.` }
          }
          seenUnitIds.add(unitId)
          units.push({
            unitId,
            side: wave.side,
            unitType: entry.unit_type,
            phase: 'reinforcement',
            waveOrdinal,
            arrivalTimeS,
          })
          unitIndex += 1
        }
      }
    }
  }

  return { units, sides, error: null }
}
