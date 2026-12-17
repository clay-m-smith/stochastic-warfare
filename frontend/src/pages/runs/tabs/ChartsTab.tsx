import { useCallback } from 'react'
import { CasualtyBreakdownChart } from '../../../components/charts/CasualtyBreakdownChart'
import { EngagementSummaryChart } from '../../../components/charts/EngagementSummaryChart'
import { EventActivityChart } from '../../../components/charts/EventActivityChart'
import { EngagementTimeline } from '../../../components/charts/EngagementTimeline'
import { ForceStrengthChart } from '../../../components/charts/ForceStrengthChart'
import { MoraleChart } from '../../../components/charts/MoraleChart'
import { MoraleDistributionChart } from '../../../components/charts/MoraleDistributionChart'
import { SuppressionChart } from '../../../components/charts/SuppressionChart'
import { EmptyState } from '../../../components/EmptyState'
import { ErrorMessage } from '../../../components/ErrorMessage'
import { LoadingSpinner } from '../../../components/LoadingSpinner'
import { useAnalyticsSummary } from '../../../hooks/useAnalytics'
import { useRunEvents } from '../../../hooks/useRuns'
import { useReplayCursor } from '../../../hooks/useReplayCursor'
import {
  buildEngagementData,
  buildEventCounts,
  buildForceTimeSeries,
  buildMoraleTimeSeries,
  tickToSeconds,
} from '../../../lib/eventProcessing'
import { ESTIMATED_TIME_AXIS, isRecordedDuration } from '../../../lib/runTimeDisplay'
import type { RunResult } from '../../../types/api'

interface ChartsTabProps {
  runId: string
  result: RunResult | null
}

export function ChartsTab({ runId, result }: ChartsTabProps) {
  const { requestedTick, commitTick } = useReplayCursor(runId)
  const { data: eventsData, isLoading, isError } = useRunEvents(runId, { limit: 10000 })
  const { data: analytics } = useAnalyticsSummary(runId)
  const duration = result?.duration_s
  const dt = tickToSeconds(result)

  const handleChartClick = useCallback(
    (event: Plotly.PlotMouseEvent) => {
      const x = event.points?.[0]?.x
      if (typeof x !== 'number' || !Number.isFinite(x) || x < 0) return
      // The tick axis already supplies the tick. Don't round an invalid fractional tick.
      const tick = dt === null ? x : Math.round(x / dt)
      if (Number.isSafeInteger(tick)) commitTick(tick)
    },
    [commitTick, dt],
  )

  if (isLoading) return <LoadingSpinner />

  if (!Array.isArray(eventsData?.events)) {
    return <ErrorMessage message="Unable to load the event page for these charts." />
  }

  const { events, total } = eventsData
  const knownTotal = Number.isSafeInteger(total) && total >= events.length
  const pageNotice = (
    <>
      {isError && (
        <ErrorMessage variant="warning" message="Could not refresh event rows. Showing the last successful event page." />
      )}
      {(!knownTotal || events.length < total) && (
        <p role="status" className="text-sm text-gray-600 dark:text-gray-300">
          {knownTotal
            ? `Loaded ${events.length.toLocaleString()} of ${total.toLocaleString()} retained event rows.`
            : `Loaded ${events.length.toLocaleString()} event rows. The retained event total is unavailable.`}
          {' '}Event-derived charts use this page. Server summaries are fetched separately.
        </p>
      )}
    </>
  )
  if (events.length === 0) {
    return (
      <>
        {pageNotice}
        {total === 0 && (
          <EmptyState message={isError ? 'No retained events as of the last successful read.' : 'No retained events for this run.'} />
        )}
      </>
    )
  }

  const activityData = buildEventCounts(events, result)
  const recordedDuration = isRecordedDuration(duration) ? `Recorded run duration: ${duration} s.` : ''
  const cursorX = dt !== null && requestedTick !== null ? requestedTick * dt : requestedTick
  const tickMarkerShapes = cursorX !== null && Number.isFinite(cursorX)
    ? [
        {
          type: 'line' as const,
          x0: cursorX,
          x1: cursorX,
          y0: 0,
          y1: 1,
          yref: 'paper' as const,
          line: { color: '#FF6600', width: 1, dash: 'dot' as const },
        },
      ]
    : []

  const tickOverrides = {
    shapes: tickMarkerShapes,
    xaxis: dt === null
      ? { title: { text: 'Tick' } }
      : { range: [0, duration], title: { text: ESTIMATED_TIME_AXIS } },
  }

  return (
    <div className="space-y-6">
      {pageNotice}
      <p className="text-sm">
        {recordedDuration}{' '}{dt === null
          ? 'Elapsed time estimates are unavailable. Event counts are shown by tick.'
          : 'Chart times are estimates based on the average duration per tick, not recorded tick times.'}
      </p>
      {dt !== null && <>
        <ForceStrengthChart data={buildForceTimeSeries(events, result)} layoutOverrides={tickOverrides} onClick={handleChartClick} />
        <EngagementTimeline data={buildEngagementData(events, result)} layoutOverrides={tickOverrides} onClick={handleChartClick} />
      </>}
      <EventActivityChart data={activityData} layoutOverrides={tickOverrides} onClick={handleChartClick} />
      {dt !== null && <MoraleChart data={buildMoraleTimeSeries(events, result)} layoutOverrides={tickOverrides} onClick={handleChartClick} />}

      {/* Phase 93: Server-side analytics charts */}
      {analytics && (
        <>
          <CasualtyBreakdownChart data={analytics.casualties} />
          <EngagementSummaryChart data={analytics.engagements} />
          <SuppressionChart data={analytics.suppression} dt={dt} layoutOverrides={tickOverrides} onClick={handleChartClick} />
          {dt !== null && (
            <MoraleDistributionChart data={analytics.morale} dt={dt} layoutOverrides={tickOverrides} onClick={handleChartClick} />
          )}
        </>
      )}
    </div>
  )
}
