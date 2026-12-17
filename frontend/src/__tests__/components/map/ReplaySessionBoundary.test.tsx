import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { act, fireEvent, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { StrictMode, useEffect } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ReplaySessionBoundary } from '../../../components/map/ReplaySessionBoundary'
import { useRunFrames, useRunTerrain } from '../../../hooks/useMap'
import { useRunEvents } from '../../../hooks/useRuns'
import { renderWithProviders } from '../../helpers'

const endpoint = '/api/replay-auth/session'
const inactive = () => Response.json({ authenticated: false })
const active = (tag = 'synthetic-a', ttl = 600_000) => Response.json({
  authenticated: true, session_tag: tag, expires_at: new Date(Date.now() + ttl).toISOString(), role: 'operator', sides: [],
})
const rejected = () => Response.json({ detail: 'fixture diagnostic' }, { status: 401 })
const fault = () => new Response(null, { status: 503 })
const signedOut = () => new Response(null, { status: 204 })
const entry = () => screen.findByLabelText('Pairing code')
function submit() {
  fireEvent.change(screen.getByLabelText('Pairing code'), { target: { value: 'synthetic-input' } })
  fireEvent.click(screen.getByRole('button', { name: 'Sign in to replay' }))
}
function mount(children = <span>Archive</span>) {
  return renderWithProviders(<ReplaySessionBoundary>{children}</ReplaySessionBoundary>)
}
function deferred<T>() {
  let resolve!: (v: T) => void
  const promise = new Promise<T>(r => { resolve = r })
  return { promise, resolve }
}
function otherTabChanged() {
  fireEvent(window, new StorageEvent('storage', { key: 'replay-session-changed', newValue: 'changed' }))
}
// jsdom has no origin-wide Web Locks. Independent document modules below
// share this FIFO lock and Storage, but not their module-local promise/state.
beforeEach(() => {
  vi.stubGlobal('location', new URL('http://sw-replay.localhost:5173'))
  let tail = Promise.resolve<unknown>(undefined)
  Object.defineProperty(navigator, 'locks', { configurable: true, value: {
    request: (_name: string, fn: () => Promise<unknown>) => {
      const next = tail.then(fn)
      tail = next.catch(() => {})
      return next
    },
  } })
})
afterEach(() => {
  Reflect.deleteProperty(navigator, 'locks')
  vi.useRealTimers(); vi.unstubAllGlobals()
})

describe('replay operator session', () => {
  it('accepts keyboard pairing and sign-out without navigating', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(inactive()).mockResolvedValueOnce(active())
      .mockResolvedValueOnce(active()).mockResolvedValueOnce(signedOut())
    const user = userEvent.setup()
    const before = location.href
    mount()
    const code = await entry()
    await user.tab()
    expect(code).toHaveFocus()
    await user.keyboard('synthetic-input{Enter}')
    expect(await screen.findByText('Archive')).toBeVisible()
    await user.tab()
    expect(screen.getByRole('button', { name: 'Sign out of replay' })).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(await entry()).toBeVisible()
    expect(location.href).toBe(before)
  })

  it('renders nothing private before verification; distinguishes rejection and a missing cookie', async () => {
    const initial = deferred<Response>()
    const fetch = vi.spyOn(globalThis, 'fetch')
      .mockReturnValueOnce(initial.promise)
      .mockResolvedValueOnce(rejected())
      .mockResolvedValueOnce(active())
      .mockResolvedValueOnce(inactive())
    mount()
    expect(screen.getByRole('status')).toHaveTextContent('Checking replay session')
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    await act(async () => initial.resolve(inactive()))
    expect(await entry()).toHaveAttribute('type', 'password')
    expect(screen.getByText('python -m api.replay_identity pair')).toBeVisible()
    submit()
    expect(await screen.findByRole('alert')).toHaveTextContent('Pairing was not accepted')
    expect(screen.queryByText('fixture diagnostic')).not.toBeInTheDocument()
    expect(await entry()).toHaveValue('')
    submit()
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not confirm this sign-in')
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    expect(fetch.mock.calls.map(([url, init]) => [url, init?.method ?? 'GET', init?.cache])).toEqual([
      [endpoint, 'GET', 'no-store'], [endpoint, 'POST', 'no-store'],
      [endpoint, 'POST', 'no-store'], [endpoint, 'GET', 'no-store'],
    ])
    expect(fetch.mock.calls[1]?.[1]?.body).toBe(JSON.stringify({ code: 'synthetic-input' }))
    expect(localStorage.length).toBe(0)
    expect(sessionStorage.length).toBe(0)
  })

  it.each(['http://example.invalid/', 'https://example.invalid/', 'http://localhost:8000/', 'http://127.0.0.1/'])(
    'does not solicit or transmit a code at %s', async url => {
    vi.stubGlobal('location', new URL(url))
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(inactive())
    mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('sw-replay.localhost')
    expect(screen.queryByLabelText('Pairing code')).not.toBeInTheDocument()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('does not unlock the viewer without cross-document session coordination', async () => {
    Reflect.deleteProperty(navigator, 'locks')
    const fetch = vi.spyOn(globalThis, 'fetch')
    mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('supports Web Locks')
    expect(screen.queryByLabelText('Pairing code')).not.toBeInTheDocument()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('keeps the viewer closed when the origin cannot record a pending sign-out', async () => {
    vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('storage disabled') })
    const fetch = vi.spyOn(globalThis, 'fetch')
    mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('Enable site storage')
    expect(fetch).not.toHaveBeenCalled()
  })

  it.each(['focus', 'hidden'])('retains the expected pairing tag across %s', async mode => {
    const post = deferred<Response>()
    const obsolete = deferred<Response>()
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(inactive())
      .mockReturnValueOnce(post.promise)
    if (mode === 'focus') fetch.mockReturnValueOnce(obsolete.promise)
    fetch.mockResolvedValueOnce(active('wrong-fixture-tag')).mockResolvedValueOnce(active('wrong-fixture-tag'))
    mount()
    await entry()
    submit()
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(mode === 'hidden')
    await act(async () => post.resolve(active('paired-fixture-tag')))
    if (mode === 'hidden') {
      hidden.mockReturnValue(false)
      fireEvent(document, new Event('visibilitychange'))
    } else {
      fireEvent.focus(window)
    }
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not confirm this sign-in')
    await act(async () => obsolete.resolve(active('paired-fixture-tag')))
    await act(async () => { otherTabChanged() })
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
  })

  it.each([204, 503])('reconciles an abandoned sign-out only on confirmed revocation: %i', async status => {
    localStorage.setItem('replay-sign-out-pending', 'pending')
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(null, { status }))
      .mockResolvedValueOnce(signedOut())
    mount()
    if (status !== 204) {
      expect(await screen.findByRole('alert')).toHaveTextContent('did not confirm sign-out')
      expect(screen.queryByText('Archive')).not.toBeInTheDocument()
      expect(localStorage.getItem('replay-sign-out-pending')).toBe('pending')
      fireEvent.click(screen.getByRole('button', { name: 'Retry sign-out' }))
    }
    expect(await entry()).toBeVisible()
    expect(fetch.mock.calls.map(([, init]) => init?.method)).toEqual(status === 204 ? ['DELETE'] : ['DELETE', 'DELETE'])
    expect(localStorage.getItem('replay-sign-out-pending')).toBeNull()
  })

  it('serializes two independent documents requesting logout without an overlapping DELETE', async () => {
    vi.resetModules()
    const peer = await import('../../../api/replaySession')
    const pending = deferred<Response>()
    const methods: string[] = []
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
      methods.push(init?.method ?? 'GET')
      return init?.method === 'DELETE' ? pending.promise : active()
    })
    mount()
    await screen.findByText('Archive')
    fireEvent.click(screen.getByRole('button', { name: 'Sign out of replay' }))
    const other = peer.endReplaySession()
    await act(async () => {})
    expect(methods).toEqual(['GET', 'DELETE'])
    expect(screen.queryByLabelText('Pairing code')).not.toBeInTheDocument()
    await act(async () => { pending.resolve(signedOut()); await other })
    expect(await entry()).toBeVisible()
    expect(methods).toEqual(['GET', 'DELETE'])
  })

  it.each([fault, () => Response.json({ authenticated: true }), () => Response.json({
    authenticated: true, session_tag: 'synthetic-a', expires_at: 'not a timestamp',
  })])('treats a failed or malformed status as unavailable, not a sign-in or sign-out', async response => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response()).mockResolvedValueOnce(inactive())
    mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('Cannot verify')
    expect(screen.queryByLabelText('Pairing code')).not.toBeInTheDocument()
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry session check' }))
    expect(await entry()).toBeVisible()
  })

  it('hides the archive before DELETE completes; a failed logout stays locked until retry', async () => {
    const pending = deferred<Response>()
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(active())
      .mockReturnValueOnce(pending.promise).mockResolvedValueOnce(signedOut())
    mount()
    expect(await screen.findByText('Archive')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Sign out of replay' }))
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    fireEvent.focus(window)
    await act(async () => pending.resolve(fault()))
    expect(await screen.findByRole('alert')).toHaveTextContent('did not confirm sign-out')
    await act(async () => { otherTabChanged() })
    expect(screen.queryByLabelText('Pairing code')).not.toBeInTheDocument()
    expect(fetch.mock.calls.map(([, init]) => init?.method ?? 'GET')).toEqual(['GET', 'DELETE'])
    const notify = vi.spyOn(localStorage, 'setItem')
    fireEvent.click(screen.getByRole('button', { name: 'Retry sign-out' }))
    expect(await entry()).toBeVisible()
    expect(notify).toHaveBeenCalledWith('replay-session-changed', 'changed')
    expect(fetch.mock.calls.at(-1)?.[1]).toMatchObject({ method: 'DELETE', cache: 'no-store' })
  })

  it('expires by its deadline even with an older successful status still in flight', async () => {
    vi.useFakeTimers()
    const pending = deferred<Response>()
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(active('synthetic-a', 61_000))
      .mockReturnValueOnce(pending.promise)
    await act(async () => { mount() })
    expect(screen.getByText('Archive')).toBeVisible()
    await act(async () => { await vi.advanceTimersByTimeAsync(61_000) })
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(screen.getByRole('alert')).toHaveTextContent('expired')
    await act(async () => pending.resolve(active()))
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
  })

  it('keeps a second viewer locked while sign-out outlives the initiating viewer', async () => {
    const pending = deferred<Response>()
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(active())
      .mockReturnValueOnce(pending.promise).mockResolvedValueOnce(inactive())
    const first = mount()
    expect(await screen.findByText('Archive')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Sign out of replay' }))
    first.unmount()
    mount()
    await act(async () => {})
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    // The previous session could still be active on the server. Do not even
    // attempt a fresh read until its revocation is confirmed.
    expect(fetch).toHaveBeenCalledTimes(2)
    await act(async () => pending.resolve(signedOut()))
    expect(await entry()).toBeVisible()
    expect(localStorage.length).toBe(0)
  })

  it('rechecks on visibility and cross-tab change; an older late GET cannot resurrect the archive', async () => {
    const pending = deferred<Response>()
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(active())
      .mockReturnValueOnce(pending.promise).mockResolvedValueOnce(inactive())
    mount()
    expect(await screen.findByText('Archive')).toBeVisible()
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    fireEvent(document, new Event('visibilitychange'))
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    expect(fetch).toHaveBeenCalledTimes(1)
    hidden.mockReturnValue(false)
    fireEvent(document, new Event('visibilitychange'))
    otherTabChanged()
    expect(await entry()).toBeVisible()
    await act(async () => pending.resolve(active()))
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
  })

  it('keeps a verified matching tag, but retires its cache when the server replaces or loses the session', async () => {
    vi.useFakeTimers()
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(active()).mockResolvedValueOnce(active())
      .mockResolvedValueOnce(active('synthetic-b')).mockResolvedValueOnce(inactive())
    const clients: QueryClient[] = []
    function ObserveClient() {
      const client = useQueryClient()
      useEffect(() => { clients.push(client) }, [client])
      return <p>Archive</p>
    }
    await act(async () => { mount(<ObserveClient />) })
    const first = clients[0]!
    first.setQueryData(['fixture-label'], 'old')
    const refresh = () => act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    await refresh()
    expect(clients).toHaveLength(1)
    expect(first.getQueryData(['fixture-label'])).toBe('old')
    await refresh()
    expect(clients).toHaveLength(2)
    expect(first.getQueryData(['fixture-label'])).toBeUndefined()
    expect(clients[1]!.getQueryData(['fixture-label'])).toBeUndefined()
    await refresh()
    expect(screen.queryByText('Archive')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Pairing code')).toBeVisible()
  })
})

// Actual production query keys, including the two ancillary readers. The old
// transports deliberately don't consume AbortSignal, just like the callers.
function FixtureArchive({ observe }: { observe: (client: QueryClient) => void }) {
  const client = useQueryClient()
  useEffect(() => { observe(client) }, [observe, client])
  const frames = useRunFrames('fixture', { scope: 'PRIVILEGED_ENGINE' })
  const terrain = useRunTerrain('fixture')
  const events = useRunEvents('fixture', { limit: 10000 })
  return <p>Archive: {frames.data?.total_frames}/{terrain.data?.width_cells}/{events.data?.total}</p>
}

it('pairs into a fresh cache after logout; late frames, terrain and events cannot reach the new viewer', async () => {
  const late = deferred<void>()
  let owner = 1
  let delaying = false
  let readsWhileRetiring = 0
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    if (url === endpoint) {
      if (init?.method === 'DELETE') { owner = 0; return signedOut() }
      if (init?.method === 'POST') owner = 2
      return owner ? active(`fixture-${owner}`) : inactive()
    }
    const value = owner
    if (delaying) { readsWhileRetiring++; await late.promise }
    switch (String(url).split('?')[0]) {
      case '/api/runs/fixture/frames':
        return Response.json({ scope: 'PRIVILEGED_ENGINE', viewer_side: null, frames: [], total_frames: value })
      case '/api/runs/fixture/terrain': return Response.json({ width_cells: value })
      case '/api/runs/fixture/events': return Response.json({ total: value })
      default: throw new Error('Unexpected fixture request')
    }
  })
  const clients = new Set<QueryClient>()
  const outer = renderWithProviders(
    <StrictMode><ReplaySessionBoundary><FixtureArchive observe={c => clients.add(c)} /></ReplaySessionBoundary></StrictMode>,
  )
  expect(await screen.findByText('Archive: 1/1/1')).toBeVisible()
  const [first] = clients
  delaying = true
  void first!.refetchQueries()
  expect(readsWhileRetiring).toBe(3)
  fireEvent.click(screen.getByRole('button', { name: 'Sign out of replay' }))
  expect(await entry()).toBeVisible()
  expect(first!.getQueryCache().getAll()).toHaveLength(0)
  delaying = false
  submit()
  expect(await screen.findByText('Archive: 2/2/2')).toBeVisible()
  expect(clients.size).toBe(2)
  await act(async () => { late.resolve(); await late.promise })
  expect(screen.getByText('Archive: 2/2/2')).toBeVisible()
  expect(first!.getQueryCache().getAll()).toHaveLength(0)
  expect(fetch.mock.calls.some(([url, init]) => url === endpoint && init?.method === 'POST')).toBe(true)
  outer.unmount()
  for (const c of clients) expect(c.getQueryCache().getAll()).toHaveLength(0)
})
