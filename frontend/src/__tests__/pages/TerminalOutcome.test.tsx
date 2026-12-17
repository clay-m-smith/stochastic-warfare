import { screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { PrintReportPage } from '../../pages/runs/PrintReportPage'
import { RunSummaryCard } from '../../pages/runs/RunSummaryCard'
import type { RunResult, VictoryResult } from '../../types/api'
import { renderWithProviders } from '../helpers'

const { useRun } = vi.hoisted(() => ({ useRun: vi.fn() }))
vi.mock('../../hooks/useRuns', () => ({ useRun, useRunNarrative: () => ({}) }))

function renderSummaries(victory: VictoryResult) {
  const result: RunResult = {
    scenario: 'Archive', seed: 1, ticks_executed: 12, duration_s: 12, sides: {}, victory,
  }
  useRun.mockReturnValue({ data: {
    run_id: 'archive', scenario_name: result.scenario, seed: 1, status: 'completed', result,
  } })
  renderWithProviders(<>
    <RunSummaryCard result={result} />
    <Routes>
      <Route path="/runs/:runId/print" element={<PrintReportPage />} />
    </Routes>
  </>, { route: '/runs/archive/print' })
}

it.each([
  {
    name: 'legacy win', leader: 'blue',
    victory: { status: 'decisive', winner: 'blue', winning_side: 'blue', condition_type: 'max_ticks', message: 'Blue wins' },
  },
  {
    name: 'legacy draw', leader: null,
    victory: { status: 'draw', winning_side: 'draw', condition_type: 'max_ticks', message: 'Max ticks reached — Draw' },
  },
  {
    name: 'status only', leader: null,
    victory: { status: 'max_ticks', winner: 'blue' },
  },
  {
    name: 'explicit cutoff', leader: 'blue',
    victory: { status: 'censored', right_censored: true, natural_terminal: false, winner: null, leader_at_cutoff: 'blue' },
  },
  {
    name: 'malformed labels', leader: null,
    victory: { status: 'decisive', winner: 'blue', condition_type: ' MAX_TICKS ', winning_side: ' DRAW ' },
  },
  {
    name: 'explicitly absent leader', leader: null,
    victory: { status: 'decisive', right_censored: true, winning_side: 'blue', leader_at_cutoff: null },
  },
])('shows a cutoff in both summaries for $name', ({ victory, leader }) => {
  renderSummaries(victory)
  expect(screen.getAllByText('Tick cutoff (right-censored)')).toHaveLength(2)
  expect(screen.getAllByText(/tick limit was reached/)).toHaveLength(2)
  expect(screen.queryByText(/victory|decisive|draw|wins|\(blue\)/i)).not.toBeInTheDocument()
  if (leader) expect(screen.getAllByText(`Leader at cutoff: ${leader}`)).toHaveLength(2)
  else expect(screen.queryByText(/Leader at cutoff:/)).not.toBeInTheDocument()
})

it('retains a natural win in both summaries', () => {
  renderSummaries({ status: 'decisive', winner: 'blue', natural_terminal: true, message: 'Complete' })
  expect(screen.getByText('BLUE — Decisive Victory')).toBeVisible()
  expect(screen.getByText('Complete')).toBeVisible()
  expect(screen.getByText('decisive')).toBeVisible()
  expect(screen.getByText('(blue)')).toBeVisible()
  expect(screen.queryByText(/cutoff/i)).not.toBeInTheDocument()
})

it('retains a genuine draw in both summaries', () => {
  renderSummaries({ status: 'draw', winning_side: 'draw', winner: null, right_censored: false })
  expect(screen.getAllByText(/^draw$/i)).toHaveLength(2)
  expect(screen.queryByText(/cutoff/i)).not.toBeInTheDocument()
})
