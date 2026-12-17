import type { VictoryResult } from '../types/api'

function label(value: unknown) {
  return typeof value === 'string' ? value.trim().toLowerCase() : ''
}

export function terminalOutcome(victory?: VictoryResult) {
  // Stored summaries may have promoted the cutoff comparison to a final result.
  const status = label(victory?.status)
  if (
    label(victory?.condition_type) === 'max_ticks' ||
    status === 'max_ticks' || status === 'censored' ||
    victory?.right_censored === true || victory?.natural_terminal === false
  ) {
    const { leader_at_cutoff: raw = victory?.winning_side } = victory ?? {}
    const leader = typeof raw === 'string' ? raw.trim() : ''
    const resultLabel = /\b(draw|stalemate|victory|decisive|wins?|winner|won|unknown)\b/i
    return {
      status: 'censored',
      cutoffLabel: 'Tick cutoff (right-censored)',
      winner: null,
      leader: leader && !resultLabel.test(leader) ? leader : null,
      // Legacy free text can itself declare a draw or win.
      message: 'The tick limit was reached before a natural outcome was observed.',
    }
  }

  return {
    status: victory?.status,
    cutoffLabel: null,
    winner: victory?.winner,
    leader: null,
    message: victory?.message,
  }
}
