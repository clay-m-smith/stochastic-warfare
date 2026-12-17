import { useState, type Dispatch } from 'react'
import { useEras, useSpaceCatalog } from '../../hooks/useMeta'
import type { SpaceAsatWeaponChoice, SpaceConstellationChoice } from '../../api/meta'
import type { EditorAction } from '../../types/editor'

interface SpaceConfigEditorProps {
  config: Record<string, unknown>
  dispatch: Dispatch<EditorAction>
}

interface ParsedSpaceConfig {
  present: boolean
  raw: Record<string, unknown>
  enableSpace: boolean
  constellationIds: string[]
  imintFusionIds: string[]
  enableAsat: boolean
  asatAssets: Array<{ asset_id: string; weapon_id: string; side: string; rounds_available: number }>
  asatOrders: Array<{ order_id: string; asset_id: string; target_satellite_id: string; execute_at_s: number }>
}

function parseSpaceConfig(raw: unknown): ParsedSpaceConfig {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return {
      present: false,
      raw: {},
      enableSpace: false,
      constellationIds: [],
      imintFusionIds: [],
      enableAsat: false,
      asatAssets: [],
      asatOrders: [],
    }
  }
  const obj = raw as Record<string, unknown>
  const constellationIds = Array.isArray(obj.constellation_ids)
    ? obj.constellation_ids.filter((id): id is string => typeof id === 'string')
    : []
  const imintFusionIds = Array.isArray(obj.imint_fusion_constellation_ids)
    ? obj.imint_fusion_constellation_ids.filter((id): id is string => typeof id === 'string')
    : []
  const asatAssets = Array.isArray(obj.asat_assets)
    ? (obj.asat_assets as ParsedSpaceConfig['asatAssets'])
    : []
  const asatOrders = Array.isArray(obj.asat_orders)
    ? (obj.asat_orders as ParsedSpaceConfig['asatOrders'])
    : []
  return {
    present: true,
    raw: obj,
    enableSpace: obj.enable_space === true,
    constellationIds,
    imintFusionIds,
    enableAsat: obj.enable_asat === true,
    asatAssets,
    asatOrders,
  }
}

function readScenarioSides(config: Record<string, unknown>): string[] {
  if (!Array.isArray(config.sides)) return []
  return (config.sides as Record<string, unknown>[])
    .map((s) => (typeof s?.side === 'string' ? s.side : ''))
    .filter((s) => s.length > 0)
}

function altitudeOverlaps(
  constellation: SpaceConstellationChoice,
  weapon: SpaceAsatWeaponChoice,
): boolean {
  return (
    constellation.max_altitude_km >= weapon.min_altitude_km
    && constellation.min_altitude_km <= weapon.max_altitude_km
  )
}

export function SpaceConfigEditor({ config, dispatch }: SpaceConfigEditorProps) {
  const { data: catalogData, isPending: catalogPending, isError: catalogError } = useSpaceCatalog()
  const { data: erasData, isError: erasError } = useEras()
  const catalog =
    !catalogError
    && catalogData
    && Array.isArray(catalogData.constellations)
    && Array.isArray(catalogData.asat_weapons)
      ? catalogData
      : undefined
  const eras = !erasError && Array.isArray(erasData) ? erasData : undefined

  const [asatSide, setAsatSide] = useState('')
  const [asatWeaponId, setAsatWeaponId] = useState('')
  const [asatTargetSat, setAsatTargetSat] = useState('')
  const [asatExecuteS, setAsatExecuteS] = useState(600)

  const sourceEra = config.era
  const effectiveEra =
    sourceEra === undefined ? 'modern' : typeof sourceEra === 'string' ? sourceEra.toLowerCase() : ''
  const eraInfo = eras?.find((e) => e.value === effectiveEra)
  const spaceDisabledByEra =
    Array.isArray(eraInfo?.disabled_modules) && eraInfo.disabled_modules.includes('space')

  const scenarioSides = readScenarioSides(config)
  const scenarioSideSet = new Set(scenarioSides)
  const parsed = parseSpaceConfig(config.space_config)
  const selectedSet = new Set(parsed.constellationIds)
  const imintSet = new Set(parsed.imintFusionIds)
  const durationS =
    typeof config.duration_hours === 'number' && Number.isFinite(config.duration_hours) && config.duration_hours > 0
      ? config.duration_hours * 3600
      : 3600

  const constellations = catalog?.constellations ?? []
  const constellationById = new Map(constellations.map((c) => [c.constellation_id, c]))
  const compatibleConstellations = constellations.filter((c) => scenarioSideSet.has(c.side))
  const incompatibleConstellations = constellations.filter((c) => !scenarioSideSet.has(c.side))

  const selectedIncompatible = catalog
    ? parsed.constellationIds.filter((id) => {
        const entry = constellationById.get(id)
        return !entry || !scenarioSideSet.has(entry.side)
      })
    : []

  const supportedAsatWeapons = (catalog?.asat_weapons ?? []).filter((w) => w.production_supported)
  const unsupportedAsatWeapons = (catalog?.asat_weapons ?? []).filter((w) => !w.production_supported)

  const updateSpaceConfig = (
    nextFields: Partial<Record<string, unknown>>,
    enableSpaceEffects?: boolean,
  ) => {
    const merged: Record<string, unknown> = { ...parsed.raw, ...nextFields }
    const nextIds = Array.isArray(merged.constellation_ids)
      ? (merged.constellation_ids as string[])
      : []
    if (nextIds.length === 0) {
      dispatch({ type: 'SET_SPACE_CONFIG', spaceConfig: null })
      return
    }
    merged.enable_space = true
    const nextIdSet = new Set(nextIds)
    if (Array.isArray(merged.imint_fusion_constellation_ids)) {
      const prunedImint = (merged.imint_fusion_constellation_ids as string[]).filter((id) =>
        nextIdSet.has(id),
      )
      if (prunedImint.length > 0) {
        merged.imint_fusion_constellation_ids = prunedImint
      } else {
        delete merged.imint_fusion_constellation_ids
      }
    }
    dispatch({
      type: 'SET_SPACE_CONFIG',
      spaceConfig: merged,
      enableSpaceEffects,
    })
  }

  const toggleConstellation = (cid: string, checked: boolean) => {
    const nextIds = checked
      ? [...parsed.constellationIds.filter((id) => id !== cid), cid]
      : parsed.constellationIds.filter((id) => id !== cid)
    // Prune any ASAT orders targeting satellites from removed constellations.
    const validSatellites = new Set(
      nextIds.flatMap((id) => constellationById.get(id)?.satellite_ids ?? []),
    )
    const prunedOrders = parsed.asatOrders.filter((o) => validSatellites.has(o.target_satellite_id))
    const patch: Record<string, unknown> = { constellation_ids: nextIds }
    if (parsed.asatOrders.length > 0) {
      if (prunedOrders.length > 0) {
        const referencedAssets = new Set(prunedOrders.map((o) => o.asset_id))
        patch.asat_assets = parsed.asatAssets.filter((a) => referencedAssets.has(a.asset_id))
        patch.asat_orders = prunedOrders
      } else {
        patch.enable_asat = false
        patch.asat_assets = []
        patch.asat_orders = []
      }
    }
    updateSpaceConfig(patch)
  }

  const toggleImintFusion = (cid: string, checked: boolean) => {
    const nextFusion = checked
      ? [...parsed.imintFusionIds.filter((id) => id !== cid), cid]
      : parsed.imintFusionIds.filter((id) => id !== cid)
    updateSpaceConfig(
      {
        constellation_ids: parsed.constellationIds,
        imint_fusion_constellation_ids: nextFusion,
      },
      checked ? true : undefined,
    )
  }

  // Compute valid opposing satellite targets for optional ASAT scheduling
  // (only from selected constellations owned by declared scenario sides).
  const selectedConstellations = parsed.constellationIds
    .map((id) => constellationById.get(id))
    .filter((c): c is SpaceConstellationChoice => c != null && scenarioSideSet.has(c.side))
  const eligibleAsatSides = scenarioSides.filter((side) =>
    supportedAsatWeapons.some((weapon) =>
      selectedConstellations.some((c) => c.side !== side && altitudeOverlaps(c, weapon)),
    ),
  )
  const activeAsatSide = eligibleAsatSides.includes(asatSide)
    ? asatSide
    : eligibleAsatSides[0] ?? ''
  const eligibleWeaponsForSide = activeAsatSide
    ? supportedAsatWeapons.filter((weapon) =>
        selectedConstellations.some((c) => c.side !== activeAsatSide && altitudeOverlaps(c, weapon)),
      )
    : []
  const activeAsatWeapon =
    eligibleWeaponsForSide.find((w) => w.weapon_id === asatWeaponId) ?? eligibleWeaponsForSide[0]
  const reachableOpposingSatellites =
    activeAsatSide && activeAsatWeapon
      ? selectedConstellations
          .filter((c) => c.side !== activeAsatSide && altitudeOverlaps(c, activeAsatWeapon))
          .flatMap((c) =>
            c.satellite_ids.map((satId) => ({
              satId,
              constellationId: c.constellation_id,
              side: c.side,
            })),
          )
      : []

  const selectedTargetSat = reachableOpposingSatellites.some((s) => s.satId === asatTargetSat)
    ? asatTargetSat
    : reachableOpposingSatellites[0]?.satId ?? ''

  const handleAddAsatSchedule = () => {
    if (!activeAsatSide || !activeAsatWeapon || !selectedTargetSat) return
    const clampedTime = Math.max(0, Math.min(durationS, Number.isFinite(asatExecuteS) ? asatExecuteS : 0))
    const usedAssetIds = new Set(parsed.asatAssets.map((a) => a.asset_id))
    const usedOrderIds = new Set(parsed.asatOrders.map((o) => o.order_id))
    let ordinal = parsed.asatOrders.length + 1
    while (
      usedOrderIds.has(`asat_order_${ordinal}`)
      || usedAssetIds.has(`${activeAsatSide}_${activeAsatWeapon.weapon_id}_${ordinal}`)
    ) {
      ordinal += 1
    }
    const assetId = `${activeAsatSide}_${activeAsatWeapon.weapon_id}_${ordinal}`
    const orderId = `asat_order_${ordinal}`
    const nextAssets = [
      ...parsed.asatAssets,
      {
        asset_id: assetId,
        weapon_id: activeAsatWeapon.weapon_id,
        side: activeAsatSide,
        rounds_available: 1,
      },
    ]
    const nextOrders = [
      ...parsed.asatOrders,
      {
        order_id: orderId,
        asset_id: assetId,
        target_satellite_id: selectedTargetSat,
        execute_at_s: clampedTime,
      },
    ]
    updateSpaceConfig({
      constellation_ids: parsed.constellationIds,
      enable_asat: true,
      asat_assets: nextAssets,
      asat_orders: nextOrders,
    })
  }

  const handleClearAsat = () => {
    const next = { ...parsed.raw }
    delete next.enable_asat
    delete next.asat_assets
    delete next.asat_orders
    dispatch({ type: 'SET_SPACE_CONFIG', spaceConfig: next })
  }

  const cal = (config.calibration_overrides as Record<string, unknown> | undefined) ?? {}
  const missingSpaceEffectsFlag =
    parsed.imintFusionIds.length > 0 && cal.enable_space_effects !== true

  return (
    <div className="mt-4 rounded-lg border border-indigo-200 bg-indigo-50/40 p-3 dark:border-indigo-800 dark:bg-indigo-950/20">
      <div className="mb-2 flex items-center justify-between gap-2">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-indigo-800 dark:text-indigo-300">
          Space Catalog Configuration
        </h4>
        {parsed.present && (
          <button
            type="button"
            onClick={() => dispatch({ type: 'SET_SPACE_CONFIG', spaceConfig: null })}
            className="rounded border border-indigo-300 px-2 py-0.5 text-xs text-indigo-800 hover:bg-indigo-100 dark:border-indigo-700 dark:text-indigo-200 dark:hover:bg-indigo-900/40"
          >
            Remove Space config
          </button>
        )}
      </div>

      {spaceDisabledByEra && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Space is disabled in era {JSON.stringify(effectiveEra)}.
          {parsed.enableSpace && ' Remove space_config or switch to an era that supports space.'}
        </p>
      )}

      {catalogError && (
        <p role="alert" className="mb-2 text-xs text-amber-700 dark:text-amber-400">
          Space catalog unavailable. Cannot enable new Space constellations without verified catalog IDs.
        </p>
      )}

      {catalogPending && !catalogError && (
        <p className="text-xs text-gray-500 dark:text-gray-400">Loading space catalog...</p>
      )}

      {selectedIncompatible.length > 0 && (
        <p role="alert" className="mb-2 text-xs text-red-600 dark:text-red-400">
          Selected constellation(s) incompatible with scenario sides ({scenarioSides.join(', ') || 'none'}):{' '}
          {selectedIncompatible.join(', ')}.
        </p>
      )}

      {missingSpaceEffectsFlag && (
        <div role="alert" className="mb-2 flex flex-wrap items-center gap-2 text-xs text-amber-800 dark:text-amber-300">
          <span>
            IMINT fusion requires <code>calibration_overrides.enable_space_effects=true</code>.
          </span>
          <button
            type="button"
            onClick={() =>
              dispatch({ type: 'SET_CALIBRATION', key: 'enable_space_effects', value: true })
            }
            className="rounded border border-amber-500 px-2 py-0.5 text-xs font-medium hover:bg-amber-100 dark:hover:bg-amber-900/40"
          >
            Enable Space Effects
          </button>
        </div>
      )}

      {catalog && !spaceDisabledByEra && (
        <>
          {compatibleConstellations.length === 0 ? (
            <p className="text-xs text-gray-600 dark:text-gray-400">
              No catalog constellations match scenario sides ({scenarioSides.join(', ') || 'none'}). Space creation requires constellations owned by a declared scenario side.
            </p>
          ) : (
            <div className="space-y-2">
              <p className="text-xs text-gray-600 dark:text-gray-400">
                Select one or more catalog constellations owned by declared scenario sides to enable <code>space_config</code>:
              </p>
              <div className="grid gap-1.5 sm:grid-cols-2">
                {compatibleConstellations.map((c) => {
                  const checked = selectedSet.has(c.constellation_id)
                  const fusionChecked = imintSet.has(c.constellation_id)
                  return (
                    <div
                      key={c.constellation_id}
                      className="rounded border border-gray-200 bg-white p-2 text-xs dark:border-gray-700 dark:bg-gray-800"
                    >
                      <label className="flex cursor-pointer items-start gap-2">
                        <input
                          type="checkbox"
                          aria-label={`${c.display_name} (${c.constellation_id})`}
                          checked={checked}
                          onChange={(e) => toggleConstellation(c.constellation_id, e.target.checked)}
                          className="mt-0.5 rounded border-gray-300 dark:border-gray-600"
                        />
                        <span className="min-w-0 flex-1">
                          <span className="block font-medium text-gray-900 dark:text-gray-100">
                            {c.display_name}
                          </span>
                          <span className="block font-mono text-[11px] text-gray-500 dark:text-gray-400">
                            {c.constellation_id} · side: {c.side} · {c.constellation_type} · {c.num_satellites} sat
                            {c.num_satellites === 1 ? '' : 's'} · {Math.round(c.min_altitude_km)}–{Math.round(c.max_altitude_km)} km
                          </span>
                        </span>
                      </label>
                      {checked && c.supports_imint_fusion && (
                        <label className="mt-1.5 ml-5 flex cursor-pointer items-center gap-1.5 text-[11px] text-indigo-700 dark:text-indigo-300">
                          <input
                            type="checkbox"
                            aria-label={`IMINT fusion for ${c.constellation_id}`}
                            checked={fusionChecked}
                            onChange={(e) => toggleImintFusion(c.constellation_id, e.target.checked)}
                            className="rounded border-gray-300 dark:border-gray-600"
                          />
                          <span>Enable IMINT fusion (sets enable_space_effects=true)</span>
                        </label>
                      )}
                    </div>
                  )
                })}
              </div>
            </div>
          )}

          {incompatibleConstellations.length > 0 && (
            <details className="mt-2 text-xs text-gray-500 dark:text-gray-400">
              <summary className="cursor-pointer">
                Incompatible catalog constellations ({incompatibleConstellations.length} — side not in scenario)
              </summary>
              <ul className="mt-1 space-y-1 pl-3">
                {incompatibleConstellations.map((c) => {
                  const checked = selectedSet.has(c.constellation_id)
                  return (
                    <li key={c.constellation_id} className="flex items-center gap-2 opacity-70">
                      <input
                        type="checkbox"
                        aria-label={`${c.display_name} (${c.constellation_id})`}
                        checked={checked}
                        disabled={!checked}
                        onChange={(e) => {
                          if (!e.target.checked) toggleConstellation(c.constellation_id, false)
                        }}
                      />
                      <span className="font-mono">
                        {c.constellation_id} — requires side {JSON.stringify(c.side)}
                      </span>
                    </li>
                  )
                })}
              </ul>
            </details>
          )}

          {parsed.enableSpace && parsed.constellationIds.length > 0 && (
            <div className="mt-3 border-t border-indigo-200 pt-2 dark:border-indigo-800">
              <div className="mb-1 flex items-center justify-between">
                <span className="text-xs font-medium text-gray-800 dark:text-gray-200">
                  ASAT Weapons &amp; Scheduled Orders
                </span>
                {parsed.asatOrders.length > 0 && (
                  <button
                    type="button"
                    onClick={handleClearAsat}
                    className="text-xs text-red-600 hover:underline dark:text-red-400"
                  >
                    Clear ASAT orders
                  </button>
                )}
              </div>
              {eligibleAsatSides.length > 0 && reachableOpposingSatellites.length > 0 ? (
                <div className="flex flex-wrap items-end gap-2 text-xs">
                  <label className="block">
                    <span className="block text-[11px] text-gray-500">ASAT Side</span>
                    <select
                      aria-label="ASAT asset side"
                      value={activeAsatSide}
                      onChange={(e) => setAsatSide(e.target.value)}
                      className="rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                    >
                      {eligibleAsatSides.map((s) => (
                        <option key={s} value={s}>{s}</option>
                      ))}
                    </select>
                  </label>
                  <label className="block">
                    <span className="block text-[11px] text-gray-500">KKV Weapon</span>
                    <select
                      aria-label="ASAT weapon"
                      value={activeAsatWeapon?.weapon_id ?? ''}
                      onChange={(e) => setAsatWeaponId(e.target.value)}
                      className="rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                    >
                      {eligibleWeaponsForSide.map((w) => (
                        <option key={w.weapon_id} value={w.weapon_id}>
                          {w.display_name} ({w.min_altitude_km}–{w.max_altitude_km} km)
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block">
                    <span className="block text-[11px] text-gray-500">Opposing Target Satellite</span>
                    <select
                      aria-label="ASAT target satellite"
                      value={selectedTargetSat}
                      onChange={(e) => setAsatTargetSat(e.target.value)}
                      className="rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                    >
                      {reachableOpposingSatellites.map((t) => (
                        <option key={t.satId} value={t.satId}>
                          {t.satId} ({t.side})
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block">
                    <span className="block text-[11px] text-gray-500">Execute at (s)</span>
                    <input
                      type="number"
                      aria-label="ASAT execute time"
                      min={0}
                      max={durationS}
                      value={asatExecuteS}
                      onChange={(e) => setAsatExecuteS(Number(e.target.value))}
                      className="w-20 rounded border-gray-300 text-xs dark:border-gray-600 dark:bg-gray-800 dark:text-gray-200"
                    />
                  </label>
                  <button
                    type="button"
                    onClick={handleAddAsatSchedule}
                    className="rounded bg-indigo-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-indigo-700"
                  >
                    Add ASAT Order
                  </button>
                </div>
              ) : (
                <p className="text-[11px] text-gray-500 dark:text-gray-400">
                  No opposing selected satellites intersect a production-supported KKV ASAT altitude envelope.
                </p>
              )}
              {parsed.asatOrders.length > 0 && (
                <ul className="mt-1.5 space-y-0.5 font-mono text-[11px] text-gray-700 dark:text-gray-300">
                  {parsed.asatOrders.map((o) => (
                    <li key={o.order_id}>
                      {o.order_id}: {o.asset_id} &rarr; {o.target_satellite_id} @ {o.execute_at_s}s
                    </li>
                  ))}
                </ul>
              )}
              {unsupportedAsatWeapons.length > 0 && (
                <p className="mt-1 text-[11px] text-gray-500 dark:text-gray-400">
                  Unsupported in production runtime (non-KKV):{' '}
                  {unsupportedAsatWeapons.map((w) => `${w.weapon_id} (${w.asat_type})`).join(', ')}.
                </p>
              )}
            </div>
          )}
        </>
      )}
    </div>
  )
}
