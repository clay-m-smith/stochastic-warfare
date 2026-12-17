import type { SideFowPublicTrack, SideFowTargetingDecision } from '../../types/map'

interface TrackDetailSidebarProps {
  track: SideFowPublicTrack
  sideTargeting?: SideFowTargetingDecision[]
  onClose: () => void
}

/**
 * Displays strictly public SIDE_FOW track fields (never enemy unit IDs,
 * enemy attachments, covariance, or sensor ranges).
 */
export function TrackDetailSidebar({
  track,
  sideTargeting = [],
  onClose,
}: TrackDetailSidebarProps) {
  const title = track.specific_estimate
    ?? track.type_estimate
    ?? track.domain_estimate
    ?? track.track_id

  return (
    <div
      className="w-60 rounded bg-white p-3 text-sm shadow-lg dark:bg-gray-800 dark:text-gray-200"
      data-testid="track-sidebar"
    >
      <div className="mb-2 flex items-center justify-between">
        <span className="font-semibold">{title}</span>
        <button
          type="button"
          onClick={onClose}
          className="text-gray-400 hover:text-gray-600 dark:text-gray-500 dark:hover:text-gray-300"
          aria-label="Close track detail"
        >
          x
        </button>
      </div>
      <dl className="space-y-1 text-xs">
        <Row label="Track ID" value={track.track_id} />
        <Row label="Reporting Side" value={track.reporting_side} />
        <Row label="Status" value={track.status} />
        <Row label="Identification" value={track.identification_level} />
        <Row label="Domain Est." value={track.domain_estimate ?? 'Unknown'} />
        <Row label="Type Est." value={track.type_estimate ?? 'Unknown'} />
        {track.specific_estimate && (
          <Row label="Specific Est." value={track.specific_estimate} />
        )}
        <Row label="Confidence" value={`${Math.round(track.confidence * 100)}%`} />
        <Row
          label="Est. Position"
          value={`E ${track.easting_m.toFixed(0)}, N ${track.northing_m.toFixed(0)}`}
        />
        <Row label="Uncertainty" value={`${Math.round(track.position_uncertainty_m)} m`} />
        <Row label="First Detected" value={`${track.first_detected_time_s.toFixed(1)} s`} />
        <Row label="Last Contact" value={`${track.last_sensor_contact_time_s.toFixed(1)} s`} />
      </dl>
      {sideTargeting.length > 0 && (
        <div className="mt-2 border-t border-gray-200 pt-2 text-xs dark:border-gray-700">
          <div className="mb-1 font-semibold text-gray-700 dark:text-gray-300">
            Authorized Targeting
          </div>
          <ul className="space-y-1">
            {sideTargeting.map((d) => (
              <li
                key={`${d.engine_tick}:${d.battle_id}:${d.ordinal}:${d.shooter_id}`}
                className="font-mono text-[11px]"
              >
                {d.shooter_id}: {d.disposition} ({Math.round(d.authorized_standoff_m)} m)
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex justify-between gap-2">
      <dt className="text-gray-500 dark:text-gray-400">{label}</dt>
      <dd className="text-right font-mono">{value}</dd>
    </div>
  )
}
