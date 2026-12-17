import { useContext, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import yaml from 'js-yaml'
import { ErrorMessage } from '../../components/ErrorMessage'
import { LoadingSpinner } from '../../components/LoadingSpinner'
import { PageHeader } from '../../components/PageHeader'
import { ReplayLocationReader } from '../../hooks/useReplayCursor'
import { useScenario } from '../../hooks/useScenarios'
import { useScenarioEditor } from '../../hooks/useScenarioEditor'
import { submitRunFromConfig, validateConfig } from '../../api/editor'
import { GeneralSection } from './GeneralSection'
import { TerrainSection } from './TerrainSection'
import { WeatherSection } from './WeatherSection'
import { ForceEditor } from './ForceEditor'
import { ConfigToggles } from './ConfigToggles'
import { CalibrationSliders } from './CalibrationSliders'
import { DoctrinePicker } from './DoctrinePicker'
import { CommanderPicker } from './CommanderPicker'
import { VictoryWeightsEditor } from './VictoryWeightsEditor'
import { YamlPreview } from './YamlPreview'
import { TerrainPreview } from './TerrainPreview'
import { ConfigDiff } from './ConfigDiff'

type Phase = 'idle' | 'validating' | 'validating-for-run' | 'submitting' | 'valid'

function validationErrors(result: Awaited<ReturnType<typeof validateConfig>>): string[] {
  if (typeof result?.valid !== 'boolean' || !Array.isArray(result.errors)
    || !result.errors.every(error => typeof error === 'string')
    || (result.valid && result.errors.length > 0)) {
    return ['The validation service returned an unexpected response.']
  }
  if (result.valid) return []
  return result.errors.length ? result.errors : ['Validation failed without an error description.']
}

function EditorContent({ initialConfig, scenarioName }: { initialConfig: Record<string, unknown>; scenarioName: string }) {
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const readLocation = useContext(ReplayLocationReader)
  const paths = readLocation?.paths
  const [original] = useState(initialConfig)
  const { state, dispatch, config } = useScenarioEditor(original)
  const [phase, setPhase] = useState<Phase>('idle')
  const requestOwner = useRef<symbol | null>(null)
  const busy = phase === 'validating' || phase === 'validating-for-run' || phase === 'submitting'

  useLayoutEffect(() => {
    setPhase('idle')
    // Back can restore the original entry before React renders the departure.
    // Observe it at the router, not just at settlement or component cleanup.
    const unsubscribe = paths?.onDeparture(pathname, () => {
      if (requestOwner.current) {
        requestOwner.current = null
        setPhase('idle')
      }
    })
    return () => { unsubscribe?.(); requestOwner.current = null }
  }, [config, pathname, paths])

  const handleAction = async (action: 'validate' | 'run') => {
    const onSource = () => paths?.isCurrent(pathname) ?? (!readLocation || readLocation()?.pathname === pathname)
    if (requestOwner.current !== null || !onSource()) return
    const ticket = Symbol()
    requestOwner.current = ticket
    const stillCurrent = () => requestOwner.current === ticket && onSource()
    setPhase(action === 'run' ? 'validating-for-run' : 'validating')
    dispatch({ type: 'SET_VALIDATION', errors: [] })
    try {
      const result = await validateConfig(config)
      if (!stillCurrent()) return
      const errors = validationErrors(result)
      if (errors.length) {
        dispatch({ type: 'SET_VALIDATION', errors })
        setPhase('idle')
        return
      }
      if (action === 'validate') {
        setPhase('valid')
        return
      }
      setPhase('submitting')
      const receipt = await submitRunFromConfig({ config, seed: 42, max_ticks: 10_000 })
      if (!stillCurrent()) return
      const id = receipt?.run_id
      if (typeof id !== 'string' || !id.trim() || id === '.' || id === '..' || /[/\\]/.test(id)) {
        throw new Error('The submission response did not identify a run.')
      }
      navigate(`/runs/${encodeURIComponent(id)}`)
    } catch (e) {
      if (stillCurrent()) {
        dispatch({ type: 'SET_VALIDATION', errors: [e instanceof Error ? e.message : 'The editor request failed.'] })
        setPhase('idle')
      }
    } finally {
      if (stillCurrent()) requestOwner.current = null
    }
  }

  const handleDownload = () => {
    const yamlText = yaml.dump(config, { noRefs: true, sortKeys: true })
    const blob = new Blob([yamlText], { type: 'text/yaml' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `${(config.name as string) ?? scenarioName ?? 'scenario'}.yaml`
    a.click()
    URL.revokeObjectURL(url)
  }

  return (
    <div>
      <PageHeader title={`Edit: ${(config.name as string) ?? scenarioName}`} />

      <div className="grid gap-6 lg:grid-cols-3">
        {/* Left column: form sections */}
        <div className="space-y-6 lg:col-span-2">
          <GeneralSection config={config} dispatch={dispatch} />
          <TerrainSection config={config} dispatch={dispatch} />
          <WeatherSection config={config} dispatch={dispatch} />
          <ForceEditor config={config} dispatch={dispatch} />
          <DoctrinePicker config={config} dispatch={dispatch} />
          <CommanderPicker config={config} dispatch={dispatch} />
          <ConfigToggles config={config} dispatch={dispatch} />
          <CalibrationSliders config={config} dispatch={dispatch} />
          <VictoryWeightsEditor config={config} dispatch={dispatch} />
        </div>

        {/* Right column: previews (sticky) */}
        <div className="space-y-4 lg:sticky lg:top-4 lg:self-start">
          <TerrainPreview config={config} />
          <ConfigDiff original={original} modified={config} />
          <YamlPreview config={config} />
        </div>
      </div>

      {/* Validation errors */}
      {state.validationErrors.length > 0 && (
        <div className="mt-4 rounded-md bg-red-50 dark:bg-red-900/30 p-4" role="alert" aria-live="assertive">
          <h4 className="text-sm font-medium text-red-800 dark:text-red-300">Editor Errors</h4>
          <ul className="mt-1 list-inside list-disc text-sm text-red-700 dark:text-red-400">
            {state.validationErrors.map((err, i) => (
              <li key={i}>{err}</li>
            ))}
          </ul>
        </div>
      )}
      {phase === 'valid' && !state.validationErrors.length && (
        <p className="mt-4 text-sm" role="status">Schema, era and clock validation passed for this draft.</p>
      )}

      {/* Action bar */}
      <div className="mt-6 flex gap-3 border-t border-gray-200 dark:border-gray-700 pt-4">
        <button
          onClick={() => handleAction('validate')}
          disabled={busy}
          className="rounded-md border border-gray-300 dark:border-gray-600 px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-50"
        >
          {phase === 'validating' ? 'Validating...' : 'Validate'}
        </button>
        <button
          onClick={() => handleAction('run')}
          disabled={busy}
          className="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
        >
          {phase === 'submitting' ? 'Submitting...' : phase === 'validating-for-run' ? 'Validating before run...' : 'Run This Config'}
        </button>
        <button
          onClick={handleDownload}
          className="rounded-md border border-gray-300 dark:border-gray-600 px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700"
        >
          Download YAML
        </button>
      </div>
    </div>
  )
}

export function ScenarioEditorPage() {
  const { name } = useParams<{ name: string }>()
  const { data: scenario, isLoading, error, refetch } = useScenario(name ?? '')

  if (isLoading) return <LoadingSpinner />
  if (!scenario) {
    if (error) return <ErrorMessage message={error.message} onRetry={() => refetch()} />
    return <ErrorMessage message="Scenario not found." />
  }

  return (
    <>
      {error && (
        <ErrorMessage
          variant="warning"
          message={`Source refresh failed: ${error.message}. Your draft is unchanged.`}
          onRetry={() => refetch()}
        />
      )}
      <EditorContent key={name} initialConfig={scenario.config} scenarioName={scenario.name} />
    </>
  )
}
