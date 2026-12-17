import { describe, expect, it } from 'vitest'
import { derivePlannedUnits } from '../../lib/plannedUnitIds'

describe('derivePlannedUnits', () => {
  it('derives exact initial and reinforcement unit IDs matching production loader topology', () => {
    const topology = derivePlannedUnits({
      sides: [
        {
          side: 'blue',
          units: [
            { unit_type: 'm1a2', count: 2 },
            { unit_type: 'm2a3_bradley', count: 1 },
          ],
        },
        {
          side: 'red',
          units: [{ unit_type: 't72m', count: 2 }],
        },
      ],
      reinforcements: [
        {
          side: 'blue',
          arrival_time_s: 300,
          units: [
            { unit_type: 'm1a2', count: 1 },
            { unit_type: 'm2a3_bradley', count: 1 },
          ],
        },
      ],
    })

    expect(topology.error).toBeNull()
    expect(topology.sides).toEqual(['blue', 'red'])
    expect(topology.units.map((u) => [u.unitId, u.side, u.phase])).toEqual([
      ['blue_m1a2_0000', 'blue', 'initial'],
      ['blue_m1a2_0001', 'blue', 'initial'],
      ['blue_m2a3_bradley_0002', 'blue', 'initial'],
      ['red_t72m_0000', 'red', 'initial'],
      ['red_t72m_0001', 'red', 'initial'],
      ['reinforce_blue_0000_m1a2_0000', 'blue', 'reinforcement'],
      ['reinforce_blue_0000_m2a3_bradley_0001', 'blue', 'reinforcement'],
    ])
  })

  it('reports an error for duplicate sides or invalid unit counts instead of guessing', () => {
    expect(
      derivePlannedUnits({
        sides: [
          { side: 'blue', units: [{ unit_type: 'm1a2', count: 1 }] },
          { side: 'blue', units: [{ unit_type: 'm1a2', count: 1 }] },
        ],
      }).error,
    ).toMatch(/Duplicate scenario side/i)

    expect(
      derivePlannedUnits({
        sides: [{ side: 'blue', units: [{ unit_type: 'm1a2', count: 0 }] }],
      }).error,
    ).toMatch(/positive integer/i)
  })
})
