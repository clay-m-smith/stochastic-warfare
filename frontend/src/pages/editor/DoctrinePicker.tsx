import { useState, type Dispatch } from 'react'
import { useSchools } from '../../hooks/useMeta'
import { derivePlannedUnits, type PlannedUnitEntry } from '../../lib/plannedUnitIds'
import type { EditorAction } from '../../types/editor'

interface DoctrinePickerProps {
  config: Record<string, unknown>
  dispatch: Dispatch<EditorAction>
}

interface ParsedSchoolConfig {
  present: boolean
  assignments: Record<string, string>
  legacyOrUnknownKeys: string[]
  malformed: boolean
}

function inspectSchoolConfig(raw: unknown): ParsedSchoolConfig {
  if (raw == null) {
    return { present: false, assignments: {}, legacyOrUnknownKeys: [], malformed: false }
  }
  if (typeof raw !== 'object' || Array.isArray(raw)) {
    return { present: true, assignments: {}, legacyOrUnknownKeys: [], malformed: true }
  }
  const obj = raw as Record<string, unknown>
  const legacyOrUnknownKeys = Object.keys(obj).filter((k) => k !== 'unit_assignments')
  const rawAssignments = obj.unit_assignments
  if (rawAssignments === undefined) {
    return { present: true, assignments: {}, legacyOrUnknownKeys, malformed: false }
  }
  if (!rawAssignments || typeof rawAssignments !== 'object' || Array.isArray(rawAssignments)) {
    return { present: true, assignments: {}, legacyOrUnknownKeys, malformed: true }
  }
  const assignments: Record<string, string> = {}
  for (const [unitId, schoolId] of Object.entries(rawAssignments as Record<string, unknown>)) {
    if (typeof schoolId === 'string') {
      assignments[unitId] = schoolId
    }
  }
  return { present: true, assignments, legacyOrUnknownKeys, malformed: false }
}

export function DoctrinePicker({ config, dispatch }: DoctrinePickerProps) {
  const { data, isPending, isError } = useSchools()
  const schools = !isError && Array.isArray(data) ? data : undefined
  const schoolById = new Map((schools ?? []).map((s) => [s.school_id, s]))

  const [sideDraftSelection, setSideDraftSelection] = useState<Record<string, string>>({})

  const topology = derivePlannedUnits(config)
  const parsed = inspectSchoolConfig(config.school_config)
  const plannedIdSet = new Set(topology.units.map((u) => u.unitId))
  const staleUnitIds = Object.keys(parsed.assignments).filter((id) => !plannedIdSet.has(id))

  const unitsBySide = new Map<string, PlannedUnitEntry[]>()
  for (const side of topology.sides) {
    unitsBySide.set(side, [])
  }
  for (const unit of topology.units) {
    const bucket = unitsBySide.get(unit.side) ?? []
    bucket.push(unit)
    unitsBySide.set(unit.side, bucket)
  }

  const assignedInitial = topology.units.filter(
    (u) => u.phase === 'initial' && Boolean(parsed.assignments[u.unitId]),
  ).length
  const assignedArriving = topology.units.filter(
    (u) => u.phase === 'reinforcement' && Boolean(parsed.assignments[u.unitId]),
  ).length
  const totalAssigned = Object.keys(parsed.assignments).length

  return (
    <section>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">
            Doctrinal Schools
          </h3>
          <p className="text-xs text-gray-500 dark:text-gray-400">
            Writes canonical <code>school_config.unit_assignments</code> for exact initial and arriving unit IDs.
            {totalAssigned > 0 && (
              <span> ({assignedInitial} initial, {assignedArriving} arriving assigned)</span>
            )}
          </p>
        </div>
        {parsed.present && (
          <button
            type="button"
            onClick={() => dispatch({ type: 'TOGGLE_CONFIG', key: 'school_config', enabled: false })}
            className="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700 hover:bg-gray-50 dark:border-gray-600 dark:text-gray-300 dark:hover:bg-gray-700"
          >
            Remove school_config
          </button>
        )}
      </div>

      {isError && (
        <p role="alert" className="mb-2 text-xs text-amber-700 dark:text-amber-400">
          Doctrinal school catalog unavailable. Existing exact assignments are preserved.
        </p>
      )}

      {parsed.malformed && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Current school_config is malformed; remove school_config and reassign exact units.
        </p>
      )}

      {parsed.legacyOrUnknownKeys.length > 0 && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Unsupported proxy or unknown keys in school_config: {parsed.legacyOrUnknownKeys.join(', ')}. Production only accepts canonical unit_assignments.
        </p>
      )}

      {staleUnitIds.length > 0 && (
        <div role="alert" className="mb-3 rounded border border-amber-300 bg-amber-50 p-2 text-xs text-amber-900 dark:border-amber-700 dark:bg-amber-900/20 dark:text-amber-200">
          <div className="font-medium">
            Assignments referencing unit IDs not in the planned roster ({staleUnitIds.length}):
          </div>
          <ul className="mt-1 space-y-1">
            {staleUnitIds.map((unitId) => (
              <li key={unitId} className="flex items-center justify-between gap-2 font-mono">
                <span>{unitId}: {parsed.assignments[unitId]}</span>
                <button
                  type="button"
                  onClick={() => dispatch({ type: 'SET_UNIT_SCHOOL', unitId, schoolId: '' })}
                  className="rounded border border-amber-500 px-1.5 py-0.5 font-sans text-[11px] hover:bg-amber-100 dark:hover:bg-amber-900/40"
                >
                  Remove
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {topology.error ? (
        <p role="alert" className="text-xs text-red-600 dark:text-red-400">
          Cannot derive exact runtime unit IDs: {topology.error}
        </p>
      ) : topology.units.length === 0 ? (
        <p className="text-xs text-gray-500 dark:text-gray-400">
          Add units in Forces to assign exact doctrinal schools.
        </p>
      ) : (
        <div className="space-y-4">
          {Array.from(unitsBySide.entries()).map(([side, sideUnits]) => {
            const sideUnitIds = sideUnits.map((u) => u.unitId)
            const chosenSideSchool = sideDraftSelection[side] ?? ''
            return (
              <div key={side} className="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <span className="text-sm font-medium text-gray-800 dark:text-gray-200">
                    {side} ({sideUnits.length} planned {sideUnits.length === 1 ? 'unit' : 'units'})
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <select
                      aria-label={`Apply school to all ${side} units`}
                      value={chosenSideSchool}
                      onChange={(e) =>
                        setSideDraftSelection((prev) => ({ ...prev, [side]: e.target.value }))
                      }
                      disabled={!schools || schools.length === 0}
                      className="rounded border-gray-300 text-xs shadow-sm dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                    >
                      <option value="">Choose school for side...</option>
                      {(schools ?? []).map((school) => (
                        <option key={school.school_id} value={school.school_id}>
                          {school.display_name || school.school_id}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      disabled={!chosenSideSchool || sideUnitIds.length === 0}
                      onClick={() =>
                        dispatch({
                          type: 'SET_SIDE_UNIT_SCHOOLS',
                          unitIds: sideUnitIds,
                          schoolId: chosenSideSchool,
                        })
                      }
                      className="rounded bg-blue-600 px-2 py-1 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                    >
                      Apply to all {side} units
                    </button>
                    {sideUnitIds.some((id) => Boolean(parsed.assignments[id])) && (
                      <button
                        type="button"
                        onClick={() =>
                          dispatch({
                            type: 'SET_SIDE_UNIT_SCHOOLS',
                            unitIds: sideUnitIds,
                            schoolId: '',
                          })
                        }
                        className="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700 hover:bg-gray-50 dark:border-gray-600 dark:text-gray-300 dark:hover:bg-gray-700"
                      >
                        Clear {side}
                      </button>
                    )}
                  </div>
                </div>

                {sideUnits.length === 0 ? (
                  <p className="text-xs text-gray-400 dark:text-gray-500">No planned units on this side.</p>
                ) : (
                  <div className="space-y-1.5">
                    {sideUnits.map((unit) => {
                      const assigned = parsed.assignments[unit.unitId] ?? ''
                      const listed = assigned ? schoolById.get(assigned) : undefined
                      let unlistedLabel: string | undefined
                      if (assigned && !listed) {
                        const status = schools
                          ? 'not listed in catalog'
                          : isError
                            ? 'catalog unavailable'
                            : isPending
                              ? 'catalog loading'
                              : 'unverified'
                        unlistedLabel = `${assigned} (${status})`
                      }
                      return (
                        <div
                          key={unit.unitId}
                          className="flex flex-wrap items-center justify-between gap-2 text-xs"
                        >
                          <div className="min-w-0 flex-1">
                            <span className="font-mono text-gray-800 dark:text-gray-200">
                              {unit.unitId}
                            </span>
                            {unit.phase === 'reinforcement' && (
                              <span className="ml-1.5 rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] text-indigo-800 dark:bg-indigo-900/40 dark:text-indigo-200">
                                Arriving wave {unit.waveOrdinal}
                                {unit.arrivalTimeS !== undefined ? ` @ ${unit.arrivalTimeS}s` : ''}
                              </span>
                            )}
                          </div>
                          <select
                            aria-label={`Doctrinal school for ${unit.unitId}`}
                            value={assigned}
                            onChange={(e) =>
                              dispatch({
                                type: 'SET_UNIT_SCHOOL',
                                unitId: unit.unitId,
                                schoolId: e.target.value,
                              })
                            }
                            className="rounded border-gray-300 text-xs shadow-sm dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                          >
                            <option value="">Unassigned</option>
                            {unlistedLabel && (
                              <option value={assigned} disabled>
                                {unlistedLabel}
                              </option>
                            )}
                            {(schools ?? []).map((school) => (
                              <option key={school.school_id} value={school.school_id}>
                                {school.display_name || school.school_id} ({school.school_id})
                              </option>
                            ))}
                          </select>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
