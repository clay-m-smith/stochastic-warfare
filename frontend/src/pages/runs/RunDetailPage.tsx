import { useLayoutEffect, useRef, useState } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { fetchRunNarrative } from '../../api/runs'
import { Badge } from '../../components/Badge'
import { ErrorMessage } from '../../components/ErrorMessage'
import { ExportMenu } from '../../components/ExportMenu'
import { LoadingSpinner } from '../../components/LoadingSpinner'
import { ReplayMapAccess } from '../../components/map/ReplayFrameError'
import { PageHeader } from '../../components/PageHeader'
import { TabBar } from '../../components/TabBar'
import { useRun } from '../../hooks/useRuns'
import { useExport } from '../../hooks/useExport'
import { formatDate } from '../../lib/format'
import { readRetainedEventCsv } from '../../lib/retainedEventExport'
import type { RunResult, RunStatus } from '../../types/api'
import { RunDeleteButton } from './RunDeleteButton'
import { RunProgressPanel } from './RunProgressPanel'
import { ChartsTab } from './tabs/ChartsTab'
import { EventsTab } from './tabs/EventsTab'
import { MapTab } from './tabs/MapTab'
import { NarrativeTab } from './tabs/NarrativeTab'
import { ResultsTab } from './tabs/ResultsTab'

const STATUS_COLORS: Record<RunStatus, string> = {
  pending: 'bg-gray-200 dark:bg-gray-700 text-gray-700 dark:text-gray-300',
  running: 'bg-blue-100 text-blue-800',
  completed: 'bg-green-100 text-green-800',
  failed: 'bg-red-100 text-red-800',
  cancelled: 'bg-yellow-100 text-yellow-800',
}

const TABS = [
  { id: 'results', label: 'Results' },
  { id: 'charts', label: 'Charts' },
  { id: 'map', label: 'Map' },
  { id: 'narrative', label: 'Narrative' },
  { id: 'events', label: 'Events' },
]

type ExportFeedback = { role: 'status' | 'alert'; text: string }

function downloadNarrative(text: string, filename: string) {
  const anchor = document.createElement('a')
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }))
  try {
    anchor.href = url
    anchor.download = filename
    anchor.click()
  } finally {
    URL.revokeObjectURL(url)
  }
}

export function RunDetailPage() {
  const { runId } = useParams<{ runId: string }>()
  const [params] = useSearchParams()
  if (runId && params.get('tab') === 'map') {
    return <ReplayMapAccess runId={runId}><RunDetailContent /></ReplayMapAccess>
  }
  return <RunDetailContent />
}

function RunDetailContent() {
  const { runId } = useParams<{ runId: string }>()
  const [searchParams, setSearchParams] = useSearchParams()
  const activeTab = searchParams.get('tab') ?? 'results'
  const { data: run, isLoading, error, refetch } = useRun(runId ?? '')
  const { downloadJSON, downloadBlob, printReport } = useExport()
  const pendingCsv = useRef<AbortController | null>(null)
  const pendingNarrative = useRef<AbortController | null>(null)
  const [csvFeedback, setCsvFeedback] = useState<ExportFeedback | null>(null)
  const [narrativeFeedback, setNarrativeFeedback] = useState<ExportFeedback | null>(null)

  useLayoutEffect(() => {
    setCsvFeedback(null)
    setNarrativeFeedback(null)
    // Invalidate old requests at route commit, before they can trigger a download.
    return () => {
      pendingCsv.current?.abort()
      pendingCsv.current = null
      pendingNarrative.current?.abort()
      pendingNarrative.current = null
    }
  }, [runId])

  if (!runId) return <ErrorMessage message="No run ID specified" />
  if (isLoading) return <LoadingSpinner />
  if (error) return <ErrorMessage message={error.message} onRetry={() => refetch()} />
  if (!run) return <ErrorMessage message="Run not found" />

  const isActive = run.status === 'pending' || run.status === 'running'
  const isCompleted = run.status === 'completed'

  const exportItems = [
    {
      label: 'Export JSON',
      onClick: () => run.result && downloadJSON(run.result, `${run.scenario_name}_result.json`),
    },
    {
      label: 'Export Events CSV',
      onClick: async () => {
        if (pendingCsv.current) return
        const request = new AbortController()
        pendingCsv.current = request
        setCsvFeedback({ role: 'status', text: 'Preparing retained events CSV…' })
        try {
          const { blob, count, expectedCount } = await readRetainedEventCsv(runId, request.signal)
          if (pendingCsv.current !== request) return
          downloadBlob(blob, `${run.scenario_name}_events.csv`)
          setCsvFeedback({ role: 'status', text: `Exported ${count} of ${expectedCount} retained events` })
        } catch (cause) {
          if (pendingCsv.current !== request) return
          const detail = cause instanceof Error ? `: ${cause.message}` : ''
          setCsvFeedback({ role: 'alert', text: `Retained events CSV export failed${detail}` })
        } finally {
          if (pendingCsv.current === request) pendingCsv.current = null
        }
      },
    },
    {
      label: 'Download Narrative',
      onClick: async () => {
        if (pendingNarrative.current) return
        const request = new AbortController()
        pendingNarrative.current = request
        setNarrativeFeedback({ role: 'status', text: 'Preparing narrative download…' })
        try {
          const { narrative } = await fetchRunNarrative(runId, undefined, request.signal)
          if (pendingNarrative.current !== request) return
          if (typeof narrative !== 'string') throw new Error('Invalid narrative response')
          if (narrative === '') {
            setNarrativeFeedback({ role: 'status', text: 'No narrative available to download.' })
            return
          }
          downloadNarrative(narrative, `${run.scenario_name}_narrative.txt`)
          setNarrativeFeedback({ role: 'status', text: 'Narrative download started.' })
        } catch {
          if (pendingNarrative.current !== request) return
          setNarrativeFeedback({ role: 'alert', text: 'Unable to download the narrative.' })
        } finally {
          if (pendingNarrative.current === request) pendingNarrative.current = null
        }
      },
    },
    { label: 'Print Report', onClick: () => printReport(runId) },
  ]

  return (
    <div>
      <PageHeader title={run.scenario_name}>
        <Badge className={STATUS_COLORS[run.status]}>{run.status}</Badge>
        {isCompleted && <ExportMenu items={exportItems} />}
        <RunDeleteButton runId={runId} />
      </PageHeader>

      {isCompleted && (
        <div role={csvFeedback?.role ?? 'status'} className="mb-4 text-sm empty:mb-0">
          {csvFeedback?.text}
        </div>
      )}
      {isCompleted && (
        <div
          role={narrativeFeedback?.role}
          aria-live={narrativeFeedback ? undefined : 'polite'}
          className="mb-4 text-sm empty:mb-0"
        >
          {narrativeFeedback?.text}
        </div>
      )}

      <div className="mb-6 grid grid-cols-2 gap-4 text-sm text-gray-600 dark:text-gray-400 sm:grid-cols-4">
        <div>
          <span className="font-medium text-gray-500 dark:text-gray-400">Seed:</span> {run.seed}
        </div>
        <div>
          <span className="font-medium text-gray-500 dark:text-gray-400">Max Ticks:</span> {run.max_ticks}
        </div>
        <div>
          <span className="font-medium text-gray-500 dark:text-gray-400">Created:</span> {formatDate(run.created_at)}
        </div>
        <div>
          <span className="font-medium text-gray-500 dark:text-gray-400">Completed:</span>{' '}
          {formatDate(run.completed_at)}
        </div>
      </div>

      {isActive && <RunProgressPanel runId={runId} />}

      {run.status === 'failed' && run.error_message && (
        <div className="mb-6 rounded-md bg-red-50 dark:bg-red-900/30 p-4 text-sm text-red-700 dark:text-red-400">
          <pre className="whitespace-pre-wrap font-mono text-xs">{run.error_message}</pre>
        </div>
      )}

      {isCompleted && (
        <>
          <TabBar
            tabs={TABS}
            activeTab={activeTab}
            onTabChange={(id) => {
              if (id === activeTab) return
              setSearchParams((previous) => {
                const next = new URLSearchParams(previous)
                next.set('tab', id)
                return next
              })
            }}
          />
          <div className="mt-6">
            {activeTab === 'results' && (
              <ResultsTab run={run} result={run.result as unknown as RunResult | null} />
            )}
            {activeTab === 'charts' && <ChartsTab runId={runId} result={run.result as unknown as RunResult | null} />}
            {activeTab === 'map' && <MapTab runId={runId} result={run.result as unknown as RunResult | null} />}
            {activeTab === 'narrative' && <NarrativeTab runId={runId} />}
            {activeTab === 'events' && <EventsTab runId={runId} />}
          </div>
        </>
      )}
    </div>
  )
}
