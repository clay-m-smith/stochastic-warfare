import { afterEach, beforeEach, vi } from 'vitest'

// Only for viewer suites running at the dedicated jsdom origin. The production
// session component still has to obtain and validate its own HTTP response.
export function installReplayLocksFixture() {
  beforeEach(() => {
    Object.defineProperty(navigator, 'locks', { configurable: true, value: {
      request: (_name: string, work: () => Promise<unknown>) => work(),
    } })
  })
  afterEach(() => { Reflect.deleteProperty(navigator, 'locks') })
}

export const operatorStatus = (tag = 'fixture-desk', ttl = 600_000) => Response.json({
  authenticated: true, session_tag: tag, expires_at: new Date(Date.now() + ttl).toISOString(), role: 'operator', sides: [],
})

export function existingOperator(method: string) {
  if (method !== 'GET') throw new Error(`Unexpected session method: ${method}`)
  return operatorStatus()
}

export function mockReplayFetch(
  session: (method: string) => Response | Promise<Response>,
  other: typeof fetch,
) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) =>
    String(input).split('?')[0] === '/api/replay-auth/session' ? session(init?.method ?? 'GET') : other(input, init))
}
