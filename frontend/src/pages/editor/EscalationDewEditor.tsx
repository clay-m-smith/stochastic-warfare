import { useState, type Dispatch } from 'react'
import {
  DEW_ALLOWED_KEYS,
  DEW_FIELD_SPECS,
  ESCALATION_ALLOWED_KEYS,
  ESCALATION_DEFAULT_THRESHOLDS,
  ESCALATION_DEFAULT_WEIGHTS,
  RETIRED_DEW_KEYS,
  RETIRED_ESCALATION_KEYS,
} from '../../lib/editorConfigCapabilities'
import type { EditorAction } from '../../types/editor'

interface EscalationDewEditorProps {
  config: Record<string, unknown>
  dispatch: Dispatch<EditorAction>
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

function parseFiniteNumber(raw: string): number | null {
  if (raw.trim() === '') return null
  const num = Number(raw)
  return Number.isFinite(num) ? num : null
}

function EscalationPanel({
  escalation,
  dispatch,
}: {
  escalation: Record<string, unknown>
  dispatch: Dispatch<EditorAction>
}) {
  const unknownKeys = Object.keys(escalation).filter((k) => !ESCALATION_ALLOWED_KEYS.has(k))
  const retiredKeys = unknownKeys.filter((k) => RETIRED_ESCALATION_KEYS.has(k))

  const cooldown =
    typeof escalation.cooldown_s === 'number' ? escalation.cooldown_s : 3600
  const hysteresis =
    typeof escalation.hysteresis_factor === 'number' ? escalation.hysteresis_factor : 0.7

  const rawWeights = asRecord(escalation.desperation_weights)
  const weights = {
    casualty: typeof rawWeights?.casualty === 'number' ? rawWeights.casualty : ESCALATION_DEFAULT_WEIGHTS.casualty,
    supply: typeof rawWeights?.supply === 'number' ? rawWeights.supply : ESCALATION_DEFAULT_WEIGHTS.supply,
    morale: typeof rawWeights?.morale === 'number' ? rawWeights.morale : ESCALATION_DEFAULT_WEIGHTS.morale,
    stalemate: typeof rawWeights?.stalemate === 'number' ? rawWeights.stalemate : ESCALATION_DEFAULT_WEIGHTS.stalemate,
    political: typeof rawWeights?.political === 'number' ? rawWeights.political : ESCALATION_DEFAULT_WEIGHTS.political,
    stalemate_normalize_s:
      typeof rawWeights?.stalemate_normalize_s === 'number'
        ? rawWeights.stalemate_normalize_s
        : ESCALATION_DEFAULT_WEIGHTS.stalemate_normalize_s,
  }
  const weightSum =
    weights.casualty + weights.supply + weights.morale + weights.stalemate + weights.political
  const weightSumValid = Math.abs(weightSum - 1.0) <= 1e-6

  const currentThresholds = Array.isArray(escalation.entry_thresholds)
    ? (escalation.entry_thresholds as number[])
    : [...ESCALATION_DEFAULT_THRESHOLDS]
  const canonicalThresholdText = currentThresholds.join(', ')
  const [draftThresholdText, setDraftThresholdText] = useState<string | null>(null)
  const [thresholdError, setThresholdError] = useState<string | null>(null)
  const thresholdText = draftThresholdText ?? canonicalThresholdText

  const setField = (field: string, value: unknown) => {
    dispatch({ type: 'SET_OPTIONAL_CONFIG_FIELD', block: 'escalation_config', field, value })
  }

  const updateWeight = (field: keyof typeof weights, raw: string) => {
    const parsed = parseFiniteNumber(raw)
    if (parsed === null) return
    setField('desperation_weights', { ...weights, [field]: parsed })
  }

  const handleThresholdsChange = (raw: string) => {
    const parts = raw.split(',').map((t) => t.trim())
    if (parts.length !== ESCALATION_DEFAULT_THRESHOLDS.length) {
      setDraftThresholdText(raw)
      setThresholdError('Expected exactly 11 thresholds (levels 0..10), starting at 0.')
      return
    }
    if (parts.some((p) => p === '')) {
      setDraftThresholdText(raw)
      setThresholdError('All entry thresholds must be finite numbers.')
      return
    }
    const nums = parts.map((p) => Number(p))
    if (nums.some((n) => !Number.isFinite(n))) {
      setDraftThresholdText(raw)
      setThresholdError('All entry thresholds must be finite numbers.')
      return
    }
    if (nums[0] !== 0) {
      setDraftThresholdText(raw)
      setThresholdError('First threshold (level 0) must be 0.')
      return
    }
    for (let i = 1; i < nums.length; i += 1) {
      if (nums[i]! < nums[i - 1]!) {
        setDraftThresholdText(raw)
        setThresholdError('Entry thresholds must be nondecreasing.')
        return
      }
    }
    setDraftThresholdText(null)
    setThresholdError(null)
    setField('entry_thresholds', nums)
  }

  return (
    <div className="mt-4 rounded-lg border border-red-200 bg-red-50/30 p-3 dark:border-red-900/50 dark:bg-red-950/20">
      <div className="mb-2 flex items-center justify-between">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-red-800 dark:text-red-300">
          Escalation Ladder Configuration
        </h4>
        {unknownKeys.length > 0 && (
          <button
            type="button"
            onClick={() =>
              dispatch({
                type: 'REMOVE_OPTIONAL_CONFIG_KEYS',
                block: 'escalation_config',
                keys: unknownKeys,
              })
            }
            className="rounded border border-red-400 px-2 py-0.5 text-xs text-red-700 hover:bg-red-100 dark:text-red-300"
          >
            Remove unsupported keys
          </button>
        )}
      </div>

      {unknownKeys.length > 0 && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Unsupported/retired escalation_config keys detected:{' '}
          {unknownKeys.join(', ')}
          {retiredKeys.length > 0 ? ' (retired enable_* switches are rejected by production)' : ''}.
        </p>
      )}

      <div className="grid gap-3 sm:grid-cols-2">
        <label className="block text-xs">
          <span className="text-gray-700 dark:text-gray-300">Cooldown (seconds, &gt;= 0)</span>
          <input
            type="number"
            aria-label="Escalation cooldown_s"
            min={0}
            step={60}
            value={cooldown}
            onChange={(e) => {
              const v = parseFiniteNumber(e.target.value)
              if (v !== null && v >= 0) setField('cooldown_s', v)
            }}
            className="mt-1 block w-full rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
          />
        </label>
        <label className="block text-xs">
          <span className="text-gray-700 dark:text-gray-300">Hysteresis Factor ([0, 1])</span>
          <input
            type="number"
            aria-label="Escalation hysteresis_factor"
            min={0}
            max={1}
            step={0.05}
            value={hysteresis}
            onChange={(e) => {
              const v = parseFiniteNumber(e.target.value)
              if (v !== null && v >= 0 && v <= 1) setField('hysteresis_factor', v)
            }}
            className="mt-1 block w-full rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
          />
        </label>
      </div>

      <details className="mt-3 text-xs">
        <summary className="cursor-pointer font-medium text-gray-700 dark:text-gray-300">
          Desperation Weights &amp; Entry Thresholds
        </summary>
        <div className="mt-2 space-y-2">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
            {(['casualty', 'supply', 'morale', 'stalemate', 'political'] as const).map((field) => (
              <label key={field} className="block">
                <span className="capitalize text-gray-600 dark:text-gray-400">{field} weight</span>
                <input
                  type="number"
                  aria-label={`Escalation ${field} weight`}
                  min={0}
                  max={1}
                  step={0.05}
                  value={weights[field]}
                  onChange={(e) => updateWeight(field, e.target.value)}
                  className="mt-0.5 block w-full rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                />
              </label>
            ))}
            <label className="block">
              <span className="text-gray-600 dark:text-gray-400">Stalemate normalize (s)</span>
              <input
                type="number"
                aria-label="Escalation stalemate_normalize_s"
                min={1}
                step={3600}
                value={weights.stalemate_normalize_s}
                onChange={(e) => updateWeight('stalemate_normalize_s', e.target.value)}
                className="mt-0.5 block w-full rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
              />
            </label>
          </div>
          {!weightSumValid && (
            <p role="alert" className="text-xs text-red-600 dark:text-red-400">
              Desperation weights must sum to 1.0 (currently {weightSum.toFixed(3)}).
            </p>
          )}
          <label className="block">
            <span className="text-gray-600 dark:text-gray-400">
              Entry Thresholds (11 nondecreasing values starting at 0)
            </span>
            <input
              type="text"
              aria-label="Escalation entry_thresholds"
              value={thresholdText}
              onChange={(e) => handleThresholdsChange(e.target.value)}
              className="mt-0.5 block w-full rounded border-gray-300 font-mono text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
            />
          </label>
          {thresholdError && (
            <p role="alert" className="text-xs text-red-600 dark:text-red-400">
              {thresholdError}
            </p>
          )}
        </div>
      </details>
    </div>
  )
}

function DewPanel({
  dew,
  dispatch,
}: {
  dew: Record<string, unknown>
  dispatch: Dispatch<EditorAction>
}) {
  const unknownKeys = Object.keys(dew).filter((k) => !DEW_ALLOWED_KEYS.has(k))
  const retiredKeys = unknownKeys.filter((k) => RETIRED_DEW_KEYS.has(k))

  return (
    <div className="mt-4 rounded-lg border border-orange-200 bg-orange-50/30 p-3 dark:border-orange-900/50 dark:bg-orange-950/20">
      <div className="mb-2 flex items-center justify-between">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-orange-800 dark:text-orange-300">
          Directed Energy Weapons Configuration
        </h4>
        {unknownKeys.length > 0 && (
          <button
            type="button"
            onClick={() =>
              dispatch({
                type: 'REMOVE_OPTIONAL_CONFIG_KEYS',
                block: 'dew_config',
                keys: unknownKeys,
              })
            }
            className="rounded border border-orange-400 px-2 py-0.5 text-xs text-orange-800 hover:bg-orange-100 dark:text-orange-300"
          >
            Remove retired keys
          </button>
        )}
      </div>

      {unknownKeys.length > 0 && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Unsupported/retired dew_config keys detected: {unknownKeys.join(', ')}
          {retiredKeys.length > 0 ? ' (retired enable_* / dead DEW keys are rejected by production)' : ''}.
        </p>
      )}

      <div className="grid gap-3 sm:grid-cols-2">
        {DEW_FIELD_SPECS.map((spec) => {
          const current =
            typeof dew[spec.key] === 'number' ? (dew[spec.key] as number) : spec.defaultValue
          return (
            <label key={spec.key} className="block text-xs">
              <span className="text-gray-700 dark:text-gray-300">{spec.label}</span>
              <input
                type="number"
                aria-label={`DEW ${spec.key}`}
                min={spec.min}
                max={spec.max}
                step={spec.step}
                value={current}
                onChange={(e) => {
                  const v = parseFiniteNumber(e.target.value)
                  if (v === null) return
                  if (spec.strictlyPositive && v <= 0) return
                  if (!spec.strictlyPositive && v < spec.min) return
                  if (spec.max !== undefined && v > spec.max) return
                  dispatch({
                    type: 'SET_OPTIONAL_CONFIG_FIELD',
                    block: 'dew_config',
                    field: spec.key,
                    value: v,
                  })
                }}
                className="mt-1 block w-full rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
              />
            </label>
          )
        })}
      </div>
    </div>
  )
}

export function EscalationDewEditor({ config, dispatch }: EscalationDewEditorProps) {
  const escalation = asRecord(config.escalation_config)
  const dew = asRecord(config.dew_config)

  if (!escalation && !dew) return null

  return (
    <>
      {escalation && <EscalationPanel escalation={escalation} dispatch={dispatch} />}
      {dew && <DewPanel dew={dew} dispatch={dispatch} />}
    </>
  )
}
