import { useState } from 'react'
import { AnalysisSettings } from '../../components/AnalysisSettings'
import { ProgressBar } from '../../components/ProgressBar'
import { useScenario, useScenarios } from '../../hooks/useScenarios'
import { useBatch } from '../../hooks/useBatch'
import { useSubmitBatch } from '../../hooks/useBatch'
import { useBatchProgress } from '../../hooks/useWebSocket'
import { Select } from '../../components/Select'
import { BatchResultsView } from './BatchResultsView'
import { validateBatchDetail } from '../../utils/analysisEvidence'
import type { BatchExpectation } from '../../utils/analysisEvidence'
import { checkStoredSchools, readExactSchools } from '../../utils/batchPolicy'

type BatchSubmission = Required<BatchExpectation> & { exactSchools: ReadonlyMap<string, string> }

export function BatchPanel() {
  const { data: scenarios } = useScenarios()
  const [scenario, setScenario] = useState('')
  const [numIterations, setNumIterations] = useState(10)
  const [baseSeed, setBaseSeed] = useState(42)
  const [maxTicks, setMaxTicks] = useState(10000)
  const [submittedBatch, setSubmittedBatch] = useState<BatchSubmission | null>(null)
  const source = useScenario(scenario)
  const exactSchools = source.data?.name === scenario && !source.isError
    ? readExactSchools(source.data.config) : null

  const submit = useSubmitBatch()
  // Suspend the read during a POST without discarding the last acknowledged submission.
  const batchId = submit.isPending ? null : submittedBatch?.batchId ?? null
  const { data: cachedDetail } = useBatch(batchId)
  const batchDetail = submit.isPending ? undefined : cachedDetail
  const { latestMessage } = useBatchProgress(
    batchId && batchDetail?.status !== 'completed' && batchDetail?.status !== 'failed'
      ? batchId
      : null,
  )

  const scenarioOptions = (scenarios ?? []).map((s) => ({ value: s.name, label: s.display_name }))
  const selectedScenario = scenarios?.find((candidate) => candidate.name === scenario)
  const orderedMetrics = selectedScenario?.sides.flatMap((side) => [
    `${side}_active`,
    `${side}_destroyed`,
  ]) ?? []

  const handleSubmit = () => {
    if (!scenario || orderedMetrics.length === 0 || !exactSchools) return
    submit.mutate(
      {
        scenario,
        num_iterations: numIterations,
        base_seed: baseSeed,
        max_ticks: maxTicks,
        metrics: orderedMetrics,
      },
      {
        onSuccess: (resp) => {
          setSubmittedBatch({
            batchId: resp.batch_id, scenario, orderedMetrics, numIterations, baseSeed, maxTicks, exactSchools,
          })
        },
      },
    )
  }

  const isRunning = (batchDetail?.status === 'pending' || batchDetail?.status === 'running')
    && batchDetail.batch_id === batchId
  const isCompleted = batchDetail?.status === 'completed'
  let evidenceError: string | null = null
  if (isCompleted) {
    evidenceError = submittedBatch?.batchId
      ? validateBatchDetail(batchDetail, submittedBatch)
      : 'no matching submission for this batch'
  }
  const storedSchools = isCompleted && !evidenceError && submittedBatch && batchDetail.provenance
    ? checkStoredSchools(submittedBatch.exactSchools, batchDetail.provenance) : []

  return (
    <div className="space-y-6">
      <div className="rounded-lg bg-white dark:bg-gray-800 p-6 shadow">
        <h2 className="mb-4 text-lg font-semibold text-gray-900 dark:text-gray-100">Monte Carlo Batch</h2>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">Scenario</label>
            <Select
              value={scenario}
              onChange={setScenario}
              options={[{ value: '', label: 'Select scenario...' }, ...scenarioOptions]}
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">Iterations</label>
            <input
              type="number"
              value={numIterations}
              onChange={(e) => setNumIterations(Number(e.target.value))}
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm dark:bg-gray-800 dark:border-gray-600 dark:text-gray-200"
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">Base Seed</label>
            <input
              type="number"
              value={baseSeed}
              onChange={(e) => setBaseSeed(Number(e.target.value))}
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm dark:bg-gray-800 dark:border-gray-600 dark:text-gray-200"
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">Max Ticks</label>
            <input
              type="number"
              value={maxTicks}
              onChange={(e) => setMaxTicks(Number(e.target.value))}
              className="w-full rounded-md border border-gray-300 px-3 py-2 text-sm dark:bg-gray-800 dark:border-gray-600 dark:text-gray-200"
            />
          </div>
        </div>
        <AnalysisSettings
          source="form"
          baseSeed={baseSeed}
          seedPolicy="editable"
          iterations={numIterations}
          maxTicks={maxTicks}
          metrics={orderedMetrics}
        >
          <p>Metrics are selected automatically: active, then destroyed, for each scenario side.</p>
          <p>Policy: Batch submits the scenario name without policy overrides. The source can change before submission; profiles may also supply schools.</p>
          {scenario && (exactSchools ? (
            <div>Exact-unit schools in the selected source: {exactSchools.size === 0 ? 'none specified.' : (
              <ul>{Array.from(exactSchools, ([id, school]) => <li key={id}>{id}: {school}</li>)}</ul>
            )}</div>
          ) : <p>{source.isPending ? 'Loading scenario policy…' : 'Scenario policy unavailable. Batch cannot be submitted.'}</p>)}
        </AnalysisSettings>
        <button
          onClick={handleSubmit}
          disabled={!exactSchools || orderedMetrics.length === 0 || submit.isPending || isRunning}
          className="mt-4 rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
        >
          {submit.isPending ? 'Submitting...' : isRunning ? 'Running...' : 'Run Batch'}
        </button>
        {submit.error && (
          <p className="mt-2 text-sm text-red-600">{submit.error.message}</p>
        )}
      </div>

      {isRunning && (
        <div className="rounded-lg bg-white dark:bg-gray-800 p-6 shadow">
          <ProgressBar
            value={latestMessage?.iteration ?? batchDetail?.completed_iterations ?? 0}
            max={latestMessage?.total ?? batchDetail?.num_iterations ?? 0}
            label="Batch Progress"
          />
        </div>
      )}

      {isCompleted && evidenceError && (
        <div
          className="rounded-md bg-red-50 p-4 text-sm text-red-700 dark:bg-red-900/30 dark:text-red-300"
          role="alert"
        >
          Completed batch rejected: {evidenceError}
        </div>
      )}

      {isCompleted
        && evidenceError === null
        && batchDetail.metrics
        && batchDetail.raw_metrics
        && batchDetail.provenance
        && (
          <>
            <AnalysisSettings
              source="result"
              baseSeed={batchDetail.base_seed}
              seedPolicy="editable"
              iterations={batchDetail.num_iterations}
              maxTicks={batchDetail.max_ticks}
              metrics={batchDetail.ordered_metrics}
            >
              <p>Batch ID: {batchDetail.batch_id}. Scenario: {batchDetail.scenario_name}.</p>
              <p>Policy: inherited from the submitted scenario. Recorded schools:</p>
              {storedSchools.length > 0 ? (
                <ul>{storedSchools.map(({ id, preview, values }) => (
                  <li key={id}>{id}: {values
                    ? Array.from(values, ([school, n]) => `${school ?? 'unassigned'} (${n}/${batchDetail.num_iterations} iterations)`).join('; ')
                    : 'not observed in these iterations'}
                    {preview === undefined
                      ? ' — no exact-unit entry in the preview (profile default or changed source).'
                      : (!values || values.size !== 1 || !values.has(preview)) && ` — preview specified ${preview}.`}
                  </li>
                ))}</ul>
              ) : <p>No schools were recorded for initial or arriving units.</p>}
            </AnalysisSettings>
            <BatchResultsView
              metrics={batchDetail.metrics}
              orderedMetrics={batchDetail.ordered_metrics}
              rawMetrics={batchDetail.raw_metrics}
              provenance={batchDetail.provenance}
            />
          </>
        )}
    </div>
  )
}
