import type { EventCountBin } from '../../lib/eventProcessing'
import { ESTIMATED_TIME_AXIS } from '../../lib/runTimeDisplay'
import { PlotlyChart } from './PlotlyChart'

interface EventActivityChartProps {
  data: EventCountBin[]
  className?: string
  layoutOverrides?: Partial<Plotly.Layout>
  onClick?: (event: Plotly.PlotMouseEvent) => void
}

export function EventActivityChart({ data, className, layoutOverrides, onClick }: EventActivityChartProps) {
  if (data.length === 0) {
    return <div className="py-8 text-center text-sm text-gray-400">No event data available</div>
  }

  const tickOnly = data[0]!.time_s === null
  return (
    <PlotlyChart
      data={[
        {
          x: data.map((b) => b.time_s ?? b.tick),
          y: data.map((b) => b.count),
          type: 'bar' as const,
          marker: { color: '#6366f1' },
          name: 'Events',
        },
      ]}
      layout={{
        title: { text: 'Battle Tempo' },
        xaxis: { title: { text: tickOnly ? 'Tick' : ESTIMATED_TIME_AXIS } },
        yaxis: { title: { text: 'Event Count' }, rangemode: 'tozero' },
        height: 300,
        ...layoutOverrides,
      }}
      className={className}
      onClick={onClick}
      dataSummary={tickOnly && (
        <table className="min-w-full text-xs">
          <caption>Loaded event counts by tick bin (empty bins omitted)</caption>
          <thead><tr>
            <th scope="col" className="px-2 py-1 text-left">Starting tick</th>
            <th scope="col" className="px-2 py-1 text-right">Event count</th>
          </tr></thead>
          <tbody>
            {data.filter(bin => bin.count > 0).map(bin => (
              <tr key={bin.tick}>
                <td className="px-2 py-1">{bin.tick}</td>
                <td className="px-2 py-1 text-right">{bin.count}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    />
  )
}
