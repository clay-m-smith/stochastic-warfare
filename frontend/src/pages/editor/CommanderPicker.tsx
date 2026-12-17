import type { Dispatch } from 'react'
import { useCommanderChoices } from '../../hooks/useMeta'
import type { EditorAction } from '../../types/editor'

interface CommanderPickerProps {
  config: Record<string, unknown>
  dispatch: Dispatch<EditorAction>
}

interface SideSummary {
  index: number
  name: string
  profileId: string
}

function readSides(config: Record<string, unknown>): SideSummary[] {
  if (!Array.isArray(config.sides)) return []
  return (config.sides as Record<string, unknown>[]).map((side, index) => ({
    index,
    name: typeof side?.side === 'string' && side.side ? side.side : `Side ${index + 1}`,
    profileId: typeof side?.commander_profile === 'string' ? side.commander_profile : '',
  }))
}

export function CommanderPicker({ config, dispatch }: CommanderPickerProps) {
  const sourceEra = config.era
  const effectiveEra =
    sourceEra === undefined ? 'modern' : typeof sourceEra === 'string' ? sourceEra : ''
  const { data, isPending, isError } = useCommanderChoices(effectiveEra)
  // A failed refetch can leave a previous catalog in the query cache.
  const choices = !isError && Array.isArray(data) ? data : undefined
  const choiceById = new Map((choices ?? []).map((c) => [c.profile_id, c]))

  const sides = readSides(config)
  const populated = sides.filter((s) => s.profileId.length > 0)
  const missingSides = sides.filter((s) => s.profileId.length === 0)
  const hasPartialAssignment = populated.length > 0 && missingSides.length > 0
  const hasCommanderConfig = config.commander_config != null
  const hasCommanderConfigWithoutSides = hasCommanderConfig && populated.length === 0

  const incompatibleSides =
    choices !== undefined
      ? populated.filter((s) => !choiceById.has(s.profileId))
      : []

  const schoolPrereqSides =
    choices !== undefined
      ? populated.filter((s) => choiceById.get(s.profileId)?.requires_school === true)
      : []
  const missingSchoolRegistry = schoolPrereqSides.length > 0 && config.school_config == null

  return (
    <section>
      <div className="mb-3 flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">
          Commander Profiles
        </h3>
        {(populated.length > 0 || hasCommanderConfig) && (
          <button
            type="button"
            onClick={() => dispatch({ type: 'CLEAR_ALL_COMMANDER_PROFILES' })}
            className="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700 hover:bg-gray-50 dark:border-gray-600 dark:text-gray-300 dark:hover:bg-gray-700"
          >
            Clear all commander profiles
          </button>
        )}
      </div>

      {!effectiveEra && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Scenario era is invalid; cannot load era-qualified commander profiles.
        </p>
      )}
      {effectiveEra && isError && (
        <p role="alert" className="mb-2 text-xs text-amber-700 dark:text-amber-400">
          Commander catalog unavailable for era {JSON.stringify(effectiveEra)}. Existing authored profiles are preserved.
        </p>
      )}

      {sides.length === 0 ? (
        <p className="text-xs text-gray-500 dark:text-gray-400">No scenario sides declared.</p>
      ) : (
        <div className="grid gap-3 sm:grid-cols-2">
          {sides.map((side) => {
            const listed = side.profileId ? choiceById.get(side.profileId) : undefined
            let unlistedLabel: string | undefined
            if (side.profileId && !listed) {
              const status = choices
                ? `not available in era ${JSON.stringify(effectiveEra)}`
                : isError
                  ? 'catalog unavailable'
                  : isPending
                    ? 'catalog loading'
                    : 'unverified'
              unlistedLabel = `${side.profileId} (${status})`
            }
            const selectId = `commander-profile-${side.index}`
            return (
              <div key={`${side.index}-${side.name}`} className="block">
                <label
                  htmlFor={selectId}
                  className="text-sm font-medium text-gray-700 dark:text-gray-300"
                >
                  {side.name} Commander
                </label>
                <select
                  id={selectId}
                  aria-label={`Commander profile for ${side.name}`}
                  value={side.profileId}
                  onChange={(e) =>
                    dispatch({
                      type: 'SET_COMMANDER_PROFILE',
                      sideIndex: side.index,
                      profileId: e.target.value,
                    })
                  }
                  className="mt-1 block w-full rounded border-gray-300 text-sm shadow-sm dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                >
                  <option value="">None (no commander profile)</option>
                  {unlistedLabel && (
                    <option value={side.profileId} disabled>
                      {unlistedLabel}
                    </option>
                  )}
                  {(choices ?? []).map((choice) => (
                    <option key={choice.profile_id} value={choice.profile_id}>
                      {choice.display_name} ({choice.profile_id})
                      {choice.requires_school ? ' [requires schools]' : ''}
                    </option>
                  ))}
                </select>
              </div>
            )
          })}
        </div>
      )}

      {hasPartialAssignment && (
        <p role="alert" className="mt-2 text-xs text-red-600 dark:text-red-400">
          Commander profiles must be populated for every side or cleared on all sides. Missing:{' '}
          {missingSides.map((s) => s.name).join(', ')}.
        </p>
      )}

      {hasCommanderConfigWithoutSides && (
        <p role="alert" className="mt-2 text-xs text-red-600 dark:text-red-400">
          commander_config requires canonical commander_profile values on every side. Assign every side or clear all commander profiles.
        </p>
      )}

      {incompatibleSides.length > 0 && (
        <p role="alert" className="mt-2 text-xs text-red-600 dark:text-red-400">
          Incompatible with era {JSON.stringify(effectiveEra)}:{' '}
          {incompatibleSides.map((s) => `${s.name} (${s.profileId})`).join(', ')}. Select an era-valid profile for each side or clear all commander profiles.
        </p>
      )}

      {missingSchoolRegistry && (
        <div role="alert" className="mt-2 flex flex-wrap items-center gap-2 text-xs text-amber-700 dark:text-amber-400">
          <span>
            Selected commander profile(s) ({schoolPrereqSides.map((s) => s.profileId).join(', ')}) require an enabled Doctrinal Schools registry.
          </span>
          <button
            type="button"
            onClick={() => dispatch({ type: 'TOGGLE_CONFIG', key: 'school_config', enabled: true })}
            className="rounded border border-amber-500 px-2 py-0.5 text-xs font-medium text-amber-800 hover:bg-amber-50 dark:text-amber-300 dark:hover:bg-amber-900/30"
          >
            Enable Doctrinal Schools
          </button>
        </div>
      )}
    </section>
  )
}
