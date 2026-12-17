import { describe, expect, expectTypeOf, it, vi } from 'vitest'
import { fetchRunFrames } from '../../api/map'
import type { FramesData, RunFramesParams } from '../../types/map'

const desk = { scope: 'SIDE_FOW', side: 'Desk' } as const
const side = { scope: desk.scope, viewer_side: desk.side, frames: [], total_frames: 0 }
const privileged = { ...side, scope: 'PRIVILEGED_ENGINE', viewer_side: null }
const card = { id: 'index-card', side: 'Desk', x: 1, y: 2, heading: 0, domain: 0, status: 0, type: '' }

describe('frame response scope', () => {
  it('accepts a side projection for a range-only request', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(side)))
    const result = await fetchRunFrames('shelf', { start_tick: 0 })
    expectTypeOf(result).toEqualTypeOf<FramesData>()
    expect(result).toEqual(side)
    expect(fetch.mock.calls).toEqual([['/api/runs/shelf/frames?start_tick=0']])
  })

  const mismatches: [string, RunFramesParams, unknown][] = [
    ['broader scope', desk, privileged],
    ['different side', desk, { ...side, viewer_side: 'Library' }],
    ['narrower than explicit privilege', { scope: 'PRIVILEGED_ENGINE' }, side],
    ['unknown implicit result', {}, { ...side, scope: 'unknown' }],
    ['missing resolved side', {}, { ...side, viewer_side: null }],
    ['privileged result with side', {}, { ...privileged, viewer_side: 'Desk' }],
    ['inconsistent frame scope', desk, { ...side, frames: [{ scope: privileged.scope, viewer_side: null }] }],
    ['inconsistent frame side', desk, { ...side, frames: [{ scope: side.scope, viewer_side: 'Library' }] }],
  ]
  it.each(mismatches)('rejects %s', async (_label, params, body) => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(body)))
    await expect(fetchRunFrames('shelf', params)).rejects.toThrow(/scope or (viewer )?side/)
    expect(fetch).toHaveBeenCalledTimes(1)
  })

  it('accepts empty records and an ordinary card without optional display metadata', async () => {
    const labels = { scope: desk.scope, viewer_side: desk.side }
    const body = {
      ...labels, total_frames: 5,
      frames: [
        { ...labels, tick: 2, units: [] },
        { ...labels, tick: 3, units: [card], detected: { Desk: [card.id] } },
      ],
    }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json(body))
    await expect(fetchRunFrames('shelf', { ...desk, start_tick: 2 })).resolves.toEqual(body)
  })

  it.each([
    ['missing records', { units: undefined }],
    ['non-array records', { units: {} }],
    ['null record', { units: [null] }],
    ['non-numeric heading', { units: [{ ...card, heading: '0' }] }],
    ['string status', { units: [{ ...card, status: '2' }] }],
    ['non-text sidebar label', { units: [{ ...card, posture: {} }] }],
    ['record from another side', { units: [{ ...card, side: 'Library' }] }],
    ['fractional tick', { tick: 1.5 }],
    ['array of detection groups', { detected: [] }],
    ['text instead of an ID list', { detected: { Desk: 'index-card' } }],
    ['non-text detection ID', { detected: { Desk: [1] } }],
    ['detection list for another side', { detected: { Library: [] } }],
  ])('rejects a labeled response with %s without another request', async (_, invalid) => {
    const frame = { scope: desk.scope, viewer_side: desk.side, tick: 0, units: [card], ...invalid }
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      Response.json({ ...side, frames: [frame], total_frames: 1 }),
    )
    await expect(fetchRunFrames('shelf', desk)).rejects.toThrow()
    expect(fetch.mock.calls).toEqual([['/api/runs/shelf/frames?scope=SIDE_FOW&side=Desk']])
  })

  it('propagates a non-success response without requesting a different scope', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'No library access' }), { status: 403 }),
    )
    await expect(fetchRunFrames('shelf')).rejects.toMatchObject({ name: 'ApiError', status: 403 })
    expect(fetch.mock.calls).toEqual([['/api/runs/shelf/frames']])
  })

  const validTrack = {
    track_id: 'fow-track-0001',
    reporting_side: 'Desk',
    easting_m: 100,
    northing_m: 200,
    velocity_east_mps: 0,
    velocity_north_mps: 0,
    position_uncertainty_m: 25,
    status: 'CONFIRMED',
    identification_level: 'DETECTED',
    domain_estimate: 'GROUND',
    type_estimate: null,
    specific_estimate: null,
    confidence: 0.9,
    first_detected_time_s: 0,
    last_sensor_contact_time_s: 5,
  }

  const validDecision = {
    engine_tick: 1,
    logical_time_s: 5,
    battle_id: 'b1',
    ordinal: 0,
    shooter_id: 'index-card',
    viewer_side: 'Desk',
    target_track_id: 'fow-track-0001',
    disposition: 'VALID_STANDOFF_HOLD',
    contact_source: 'FOW_OBSERVER_WITNESS',
    contact_time_s: 5,
    authorized_standoff_m: 500,
    hold_authorized: true,
    engagement_solution_valid: true,
    sensing_aware_standoff_enabled: true,
    fog_of_war_enabled: true,
    consumable: true,
  }

  const validOutcome = {
    engine_tick: 1,
    logical_time_s: 5,
    battle_id: 'b1',
    shooter_id: 'index-card',
    viewer_side: 'Desk',
    target_track_id: 'fow-track-0001',
    disposition: 'VALID_ENGAGEMENT_SOLUTION',
    revalidation_passed: true,
    fog_of_war_enabled: true,
    consumable: true,
  }

  it('accepts a complete SIDE_FOW frame with tracks, side_targeting, and side_targeting_outcomes', async () => {
    const body = {
      ...side,
      total_frames: 1,
      frames: [{
        scope: desk.scope,
        viewer_side: desk.side,
        tick: 1,
        units: [card],
        detected: { Desk: ['fow-track-0001'] },
        targeting: [],
        targeting_outcomes: [],
        tracks: [validTrack],
        side_targeting: [validDecision],
        side_targeting_outcomes: [validOutcome],
      }],
    }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json(body))
    await expect(fetchRunFrames('shelf', desk)).resolves.toEqual(body)
  })

  it.each([
    ['privileged targeting inside SIDE_FOW', { targeting: [{ target_id: 'hidden-enemy' }] }],
    ['privileged outcomes inside SIDE_FOW', { targeting_outcomes: [{ target_id: 'hidden-enemy' }] }],
    ['cross-side track reporting_side', { tracks: [{ ...validTrack, reporting_side: 'Library' }] }],
    ['forbidden target_id key on track', { tracks: [{ ...validTrack, target_id: 'enemy-1' }] }],
    ['duplicate track_id in frame', { tracks: [validTrack, validTrack] }],
    ['cross-side side_targeting viewer_side', { tracks: [validTrack], side_targeting: [{ ...validDecision, viewer_side: 'Library' }] }],
    ['dangling target_track_id in side_targeting', { tracks: [], side_targeting: [validDecision] }],
    ['forbidden weapon_id key in side_targeting', { tracks: [validTrack], side_targeting: [{ ...validDecision, weapon_id: 'qf_6pdr' }] }],
    ['dangling target_track_id in side_targeting_outcomes', { tracks: [], side_targeting_outcomes: [validOutcome] }],
    ['forbidden target_id key in side_targeting_outcomes', { tracks: [validTrack], side_targeting_outcomes: [{ ...validOutcome, target_id: 'enemy-1' }] }],
  ])('rejects SIDE_FOW scope leak: %s', async (_label, leak) => {
    const frame = {
      scope: desk.scope,
      viewer_side: desk.side,
      tick: 1,
      units: [card],
      detected: { Desk: ['fow-track-0001'] },
      ...leak,
    }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      Response.json({ ...side, frames: [frame], total_frames: 1 }),
    )
    await expect(fetchRunFrames('shelf', desk)).rejects.toThrow()
  })

  it('rejects SIDE_FOW tracks inside a PRIVILEGED_ENGINE frame', async () => {
    const body = {
      ...privileged,
      total_frames: 1,
      frames: [{
        scope: 'PRIVILEGED_ENGINE',
        viewer_side: null,
        tick: 1,
        units: [card],
        tracks: [validTrack],
      }],
    }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json(body))
    await expect(fetchRunFrames('shelf', { scope: 'PRIVILEGED_ENGINE' })).rejects.toThrow(/SIDE_FOW fields/)
  })
})
