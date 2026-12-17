import { apiGet } from './client'
import type { CommanderInfo, EraInfo, HealthResponse, SchoolInfo, WeaponDetail, WeaponSummary } from '../types/api'
import type {
  EraCommanderChoice,
  SpaceAsatWeaponChoice,
  SpaceCatalogResponse,
  SpaceConstellationChoice,
} from '../types/openapi.generated'

export type { SpaceAsatWeaponChoice, SpaceCatalogResponse, SpaceConstellationChoice }

export function fetchHealth(): Promise<HealthResponse> {
  return apiGet<HealthResponse>('/api/health')
}

export function fetchEras(): Promise<EraInfo[]> {
  return apiGet<EraInfo[]>('/api/meta/eras')
}

export function fetchDoctrines(): Promise<{ name: string; category: string; display_name?: string }[]> {
  return apiGet('/api/meta/doctrines')
}

export function fetchTerrainTypes(): Promise<string[]> {
  return apiGet<string[]>('/api/meta/terrain-types')
}

export function fetchSchools(): Promise<SchoolInfo[]> {
  return apiGet<SchoolInfo[]>('/api/meta/schools')
}

export function fetchCommanders(): Promise<CommanderInfo[]> {
  return apiGet<CommanderInfo[]>('/api/meta/commanders')
}

export function fetchCommanderChoices(era: string): Promise<EraCommanderChoice[]> {
  return apiGet<EraCommanderChoice[]>(`/api/meta/commanders?era=${encodeURIComponent(era)}`)
}

export function fetchWeapons(): Promise<WeaponSummary[]> {
  return apiGet<WeaponSummary[]>('/api/meta/weapons')
}

export function fetchWeaponDetail(weaponId: string): Promise<WeaponDetail> {
  return apiGet<WeaponDetail>(`/api/meta/weapons/${encodeURIComponent(weaponId)}`)
}

export function fetchSpaceCatalog(): Promise<SpaceCatalogResponse> {
  return apiGet<SpaceCatalogResponse>('/api/meta/space-catalog')
}
