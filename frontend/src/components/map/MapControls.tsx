interface MapControlsProps {
  showLabels: boolean
  onToggleLabels: () => void
  showDestroyed: boolean
  onToggleDestroyed: () => void
  showEngagements: boolean
  onToggleEngagements: () => void
  showTrails: boolean
  onToggleTrails: () => void
  showSensors: boolean
  onToggleSensors: () => void
  showFow: boolean
  onToggleFow: () => void
  fowSide: string
  onChangeFowSide: (side: string) => void
  availableSides: string[]
  fowAvailable: boolean
  authorizedSide?: string
  onZoomToFit: () => void
  onShowShortcuts?: () => void
  mouseWorldX: number | null
  mouseWorldY: number | null
  showMorale: boolean
  onToggleMorale: () => void
  showHealth: boolean
  onToggleHealth: () => void
  showPosture: boolean
  onTogglePosture: () => void
  showSuppression: boolean
  onToggleSuppression: () => void
  showLogistics: boolean
  onToggleLogistics: () => void
}

export function MapControls({
  showLabels,
  onToggleLabels,
  showDestroyed,
  onToggleDestroyed,
  showEngagements,
  onToggleEngagements,
  showTrails,
  onToggleTrails,
  showSensors,
  onToggleSensors,
  showFow,
  onToggleFow,
  fowSide,
  onChangeFowSide,
  availableSides,
  fowAvailable,
  authorizedSide,
  onZoomToFit,
  onShowShortcuts,
  mouseWorldX,
  mouseWorldY,
  showMorale,
  onToggleMorale,
  showHealth,
  onToggleHealth,
  showPosture,
  onTogglePosture,
  showSuppression,
  onToggleSuppression,
  showLogistics,
  onToggleLogistics,
}: MapControlsProps) {
  const localFowWithholdsUnscoped = showFow && !authorizedSide
  return (
    <div className="flex flex-wrap items-center gap-3 rounded bg-white/90 px-3 py-2 text-xs shadow dark:bg-gray-800/90 dark:text-gray-200">
      <Toggle label="Labels" checked={showLabels} onChange={onToggleLabels} />
      <Toggle label="Destroyed" checked={showDestroyed} onChange={onToggleDestroyed} />
      <Toggle
        label="Engagements"
        checked={showEngagements && !localFowWithholdsUnscoped}
        onChange={onToggleEngagements}
        disabled={localFowWithholdsUnscoped}
        title={localFowWithholdsUnscoped ? 'This layer has no side-specific data' : undefined}
      />
      <Toggle
        label="Trails"
        checked={showTrails && !localFowWithholdsUnscoped}
        onChange={onToggleTrails}
        disabled={localFowWithholdsUnscoped}
        title={localFowWithholdsUnscoped ? 'This layer has no side-specific data' : undefined}
      />
      <Toggle label="Sensors" checked={showSensors} onChange={onToggleSensors} />
      {authorizedSide ? (
        <span
          className="rounded bg-amber-100 px-2 py-0.5 font-mono text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200"
          data-testid="authorized-side-badge"
        >
          SIDE_FOW: {authorizedSide}
        </span>
      ) : (
        <>
          <Toggle
            label="FOW"
            checked={showFow}
            onChange={onToggleFow}
            disabled={!fowAvailable}
            title={fowAvailable ? 'Fog of War filter' : 'No detection data available'}
          />
          {showFow && fowAvailable && availableSides.length > 0 && (
            <select
              value={fowSide}
              onChange={(e) => onChangeFowSide(e.target.value)}
              className="rounded border border-gray-300 px-1 py-0.5 text-xs dark:border-gray-600 dark:bg-gray-700 dark:text-gray-200"
              aria-label="FOW side"
            >
              {availableSides.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          )}
        </>
      )}
      <span className="text-gray-300 dark:text-gray-600">|</span>
      <Toggle label="Morale" checked={showMorale} onChange={onToggleMorale} />
      <Toggle label="Health" checked={showHealth} onChange={onToggleHealth} />
      <Toggle label="Posture" checked={showPosture} onChange={onTogglePosture} />
      <Toggle label="Suppression" checked={showSuppression} onChange={onToggleSuppression} />
      <Toggle label="Logistics" checked={showLogistics} onChange={onToggleLogistics} />
      <button
        type="button"
        onClick={onZoomToFit}
        className="rounded bg-gray-200 px-2 py-1 hover:bg-gray-300 dark:bg-gray-700 dark:hover:bg-gray-600"
      >
        Fit
      </button>
      {onShowShortcuts && (
        <button
          type="button"
          onClick={onShowShortcuts}
          className="rounded bg-gray-200 px-2 py-1 hover:bg-gray-300 dark:bg-gray-700 dark:hover:bg-gray-600"
          aria-label="Keyboard shortcuts"
          title="Show keyboard shortcuts (?)"
        >
          Shortcuts (?)
        </button>
      )}
      {mouseWorldX != null && mouseWorldY != null && (
        <span className="ml-auto font-mono text-gray-500 dark:text-gray-400">
          E {mouseWorldX.toFixed(0)} N {mouseWorldY.toFixed(0)}
        </span>
      )}
    </div>
  )
}

function Toggle({
  label,
  checked,
  onChange,
  disabled,
  title,
}: {
  label: string
  checked: boolean
  onChange: () => void
  disabled?: boolean
  title?: string
}) {
  return (
    <label
      className={`flex cursor-pointer items-center gap-1 ${disabled ? 'opacity-50' : ''}`}
      title={title}
    >
      <input
        type="checkbox"
        checked={checked}
        onChange={onChange}
        disabled={disabled}
        className="h-3 w-3"
      />
      <span>{label}</span>
    </label>
  )
}
