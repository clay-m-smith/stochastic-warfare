import type { AnalysisBatchProvenance, UnitCommandAssignment } from '../types/analysis'

type ExactSchools = ReadonlyMap<string, string>

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** These are authored exact-unit entries, not a prediction of resolved profile defaults. */
export function readExactSchools(config: unknown): ExactSchools | null {
  if (!record(config)) return null
  const school = config.school_config
  if (school == null) return new Map()
  if (!record(school)) return null
  if (Object.keys(school).some(key => key !== 'unit_assignments')) return null
  if (!('unit_assignments' in school)) return new Map()
  if (!record(school.unit_assignments)) return null
  const entries = new Map<string, string>()
  for (const [id, value] of Object.entries(school.unit_assignments)) {
    if (!id || id.trim() !== id || typeof value !== 'string' || !value || value.trim() !== value) return null
    entries.set(id, value)
  }
  return entries
}

/** Call only after validateBatchDetail: initial records agree across seeds; arrivals are per-run. */
export function checkStoredSchools(expected: ExactSchools, provenance: AnalysisBatchProvenance) {
  const observed = new Map<string, Map<string | null, number>>()
  const count = ({ unit_id: id, doctrine_school_id: school }: UnitCommandAssignment, iterations: number) => {
    const values = observed.get(id) ?? new Map<string | null, number>()
    values.set(school, (values.get(school) ?? 0) + iterations)
    observed.set(id, values)
  }
  for (const row of provenance.initial_unit_assignments) count(row, provenance.runs.length)
  for (const run of provenance.runs) {
    for (const row of run.runtime_provenance.arriving_unit_assignments) count(row, 1)
  }
  // Include all previewed IDs and every non-null runtime assignment, even if the
  // source changed or a profile supplied a school absent from the exact-unit list.
  const ids = new Set(expected.keys())
  for (const [id, values] of observed) {
    if (values.size > 1 || !values.has(null)) ids.add(id)
  }
  return Array.from(ids, id => ({
    id, preview: expected.get(id), values: observed.get(id),
  }))
}
