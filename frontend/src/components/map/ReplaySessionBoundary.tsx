import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { ApiError } from '../../api/client'
import {
  endReplaySession, notifyReplayChange, pairReplaySession, readReplaySession,
  replayChanged, replaySetupIssue, signOutUnconfirmed, UnconfirmedSignOut, type ReplaySession,
} from '../../api/replaySession'

type Screen =
  | { kind: 'checking' | 'pairing' | 'signing-out' | 'unavailable' | 'sign-out-failed' }
  | { kind: 'signed-out'; message?: string }
  | { kind: 'setup'; message: string }
  | { kind: 'active'; session: ReplaySession }

function ReplayCache({ children }: { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  }))
  useEffect(() => () => client.clear(), [client])
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

/** Place *every* archive reader below this boundary, including terrain and events. */
export function ReplaySessionBoundary({ children, runId }: {
  children: ReactNode | ((session: ReplaySession) => ReactNode); runId?: string
}) {
  const [screen, setScreen] = useState<Screen>({ kind: 'checking' })
  const current = useRef<AbortController | null>(null)
  // A focus/storage/timer check must not overtake the initiating form operation.
  const writeLocked = useRef(false)
  const pairingTag = useRef<string | null>(null)
  const inputId = useId()

  const begin = useCallback(() => {
    current.current?.abort()
    current.current = new AbortController()
    return current.current.signal
  }, [])

  const check = useCallback(async (quiet = false) => {
    if (writeLocked.current) return
    const signal = begin()
    const issue = replaySetupIssue()
    if (issue) { setScreen({ kind: 'setup', message: issue }); return }
    if (signOutUnconfirmed()) {
      setScreen({ kind: 'checking' })
    } else if (!quiet || document.hidden) {
      setScreen(old => old.kind === 'signed-out' ? old : { kind: 'checking' })
    }
    if (document.hidden) return
    // Do not leave already displayed positions visible behind a stalled grant check.
    const deadline = runId ? window.setTimeout(() => {
      if (!signal.aborted) {
        current.current?.abort()
        setScreen({ kind: 'unavailable' })
      }
    }, 4_000) : undefined
    try {
      const session = await readReplaySession(signal, runId)
      if (signal.aborted) return
      if (signOutUnconfirmed()) {
        setScreen({ kind: 'sign-out-failed' })
      } else if (pairingTag.current !== null && session?.tag !== pairingTag.current) {
        // A subsequent focus/visibility event must not silently accept that
        // other cookie either. A new pairing attempt can supply a new tag.
        setScreen({ kind: 'signed-out', message: 'Could not confirm this sign-in. Pair again.' })
      } else {
        pairingTag.current = null
        setScreen(session ? { kind: 'active', session } : { kind: 'signed-out' })
      }
    } catch (error) {
      if (!signal.aborted) setScreen({ kind: error instanceof UnconfirmedSignOut ? 'sign-out-failed' : 'unavailable' })
    } finally {
      window.clearTimeout(deadline)
    }
  }, [begin, runId])

  useEffect(() => {
    const recheck = () => { void check() }
    const onStorage = (event: StorageEvent) => {
      if (event.key === replayChanged && event.newValue === 'changed') recheck()
    }
    recheck()
    window.addEventListener(replayChanged, recheck)
    window.addEventListener('storage', onStorage)
    window.addEventListener('focus', recheck)
    window.addEventListener('pageshow', recheck)
    document.addEventListener('visibilitychange', recheck)
    return () => {
      current.current?.abort()
      window.removeEventListener(replayChanged, recheck)
      window.removeEventListener('storage', onStorage)
      window.removeEventListener('focus', recheck)
      window.removeEventListener('pageshow', recheck)
      document.removeEventListener('visibilitychange', recheck)
    }
  }, [check])

  const expiresAt = screen.kind === 'active' ? screen.session.expiresAt : null
  const player = screen.kind === 'active' && screen.session.role === 'player'
  useEffect(() => {
    if (expiresAt === null) return
    // Clamp to the browser timer range; a long-lived session is rechecked.
    const expiry = window.setTimeout(() => {
      if (writeLocked.current) return
      if (Date.now() < expiresAt) { void check(); return }
      current.current?.abort()
      setScreen({ kind: 'signed-out', message: 'Replay session expired.' })
    }, Math.min(2_147_483_647, Math.max(0, expiresAt - Date.now())))
    // Server-side revocation need not generate a browser event. Do not claim
    // instantaneous detection. A matching tag keeps the active map and client.
    const refresh = window.setInterval(() => { void check(true) }, player ? 5_000 : 60_000)
    return () => { window.clearTimeout(expiry); window.clearInterval(refresh) }
  }, [check, expiresAt, player])

  const unavailable = screen.kind === 'unavailable'
  useEffect(() => {
    if (!unavailable || !runId) return
    // Remain closed during an outage. A recovered server can restore the
    // viewer, but only from a fresh, bounded request for this replay.
    const retry = window.setInterval(() => { void check(true) }, 5_000)
    return () => window.clearInterval(retry)
  }, [check, runId, unavailable])

  async function signIn(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (writeLocked.current) return
    const form = event.currentTarget
    const code = new FormData(form).get('code')
    form.reset()
    if (typeof code !== 'string' || !code) return
    if (signOutUnconfirmed()) { void check(); return }
    writeLocked.current = true
    const signal = begin()
    setScreen({ kind: 'pairing' })
    try {
      const paired = await pairReplaySession(code, signal)
      if (signal.aborted) return
      notifyReplayChange()
      writeLocked.current = false
      if (!paired) { setScreen({ kind: 'signed-out', message: 'Pairing was not accepted.' }); return }
      // A successful POST is not proof that the browser retained the cookie.
      pairingTag.current = paired.tag
      await check()
    } catch (error) {
      if (signal.aborted) return
      writeLocked.current = false
      if (error instanceof UnconfirmedSignOut) setScreen({ kind: 'sign-out-failed' })
      else if (error instanceof ApiError && error.status === 401) {
        setScreen({ kind: 'signed-out', message: 'Pairing was not accepted. Request a new code and try again.' })
      } else setScreen({ kind: 'unavailable' })
    }
  }

  async function signOut() {
    writeLocked.current = true
    const signal = begin()
    setScreen({ kind: 'signing-out' })
    try {
      await endReplaySession()
      if (signal.aborted) return
      writeLocked.current = false
      if (signOutUnconfirmed()) { void check(); return }
      setScreen({ kind: 'signed-out' })
    } catch {
      if (!signal.aborted) {
        writeLocked.current = false
        setScreen({ kind: 'sign-out-failed' })
      }
    }
  }

  if (screen.kind === 'active') return (
    <>
      <div className="flex items-center justify-between gap-4 p-2">
        <span role="status">Replay {screen.session.role} signed in</span>
        <button type="button" className="underline" onClick={signOut}>Sign out of replay</button>
      </div>
      <ReplayCache key={JSON.stringify([screen.session.tag, screen.session.role, screen.session.sides])}>
        {typeof children === 'function' ? children(screen.session) : children}
      </ReplayCache>
    </>
  )
  if (screen.kind === 'setup') return <p className="p-4" role="alert">{screen.message}</p>
  if (screen.kind === 'signed-out') return (
    <form className="space-y-3 p-4" method="post" onSubmit={signIn} autoComplete="off">
      <h2 className="font-semibold">Replay sign-in</h2>
      <p>Use the same viewer address in every tab. Reserve sw-replay.localhost for replay on every port.
        Players: use the pairing code issued for your player account. Operators: on the API host, run <code>python -m api.replay_identity pair</code> in
        the installed environment. In a repository checkout, use <code>uv run --no-sync python -m api.replay_identity pair</code>.
        With the bundled Compose setup, use <code>docker compose exec app uv run --no-sync python -m api.replay_identity pair</code>.</p>
      {screen.message && <p role="alert">{screen.message}</p>}
      <label htmlFor={inputId}>Pairing code</label>{' '}
      <input id={inputId} type="password" name="code" required autoComplete="off" className="rounded border px-2 py-1 text-gray-900" />{' '}
      <button type="submit" className="underline">Sign in to replay</button>
    </form>
  )
  if (screen.kind === 'sign-out-failed') return (
    <div className="p-4">
      <p role="alert">Replay is hidden. The server did not confirm sign-out.</p>
      <button type="button" className="underline" onClick={signOut}>Retry sign-out</button>
    </div>
  )
  if (screen.kind === 'unavailable') return (
    <div className="p-4">
      <p role="alert">Cannot verify the replay session right now.</p>
      <button type="button" className="underline" onClick={() => { void check() }}>Retry session check</button>
    </div>
  )
  return <p className="p-4" role="status">{screen.kind === 'pairing' ? 'Signing in to replay…' :
    screen.kind === 'signing-out' ? 'Signing out of replay…' : 'Checking replay session…'}</p>
}
