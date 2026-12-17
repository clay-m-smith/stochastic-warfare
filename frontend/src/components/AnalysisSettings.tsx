import type { ReactNode } from 'react'

interface AnalysisSettingsProps {
  source: 'form' | 'result'
  baseSeed: number
  seedPolicy: 'fixed' | 'editable'
  iterations: number
  maxTicks: number
  metrics: readonly string[]
  alpha?: number
  children?: ReactNode
}

/** Display supplied metadata only. The calling panel owns request/response validation. */
export function AnalysisSettings({
  source, baseSeed, seedPolicy, iterations, maxTicks, metrics, alpha, children,
}: AnalysisSettingsProps) {
  const title = source === 'form' ? 'Settings this panel will submit' : 'Settings for this result'
  return (
    <section aria-label={title} className="my-3 space-y-1 text-sm">
      <h3 className="font-semibold">{title}</h3>
      <p>Base seed ({seedPolicy}): {baseSeed}. Iterations: {iterations}. Max ticks: {maxTicks}.</p>
      <p>Metrics in request order: {metrics.join(', ') || 'None selected'}.</p>
      {alpha !== undefined && <p>Family alpha (fixed): {alpha}.</p>}
      {children}
    </section>
  )
}
