import type { createBrowserRouter, Location } from 'react-router-dom'

type Router = Pick<ReturnType<typeof createBrowserRouter>, 'state' | 'subscribe'>

interface ReplayHistory {
  owns(owner: object, key: string): boolean
  issue(owner: object, from: Location, search: string, write: () => void): boolean
}

interface PathObserver {
  isCurrent(pathname: string): boolean
  onDeparture(pathname: string, notify: () => void): () => void
}

export type ReplayReader = (() => Location | null) & { history?: ReplayHistory; paths?: PathObserver }

/** Construct once per router, before RouterProvider or any other subscribers. */
export function createReplayLocationReader(router: Router): ReplayReader {
  const read = () => router.state.navigation.state === 'idle' ? router.state.location : null
  let previous = router.state.location
  let previousAction = router.state.historyAction
  let receipt: { owner: object; entry: Location } | null = null
  let issuing: { owner: object; from: Location; search: string; committed: boolean } | null = null

  router.subscribe(({ location, navigation, historyAction }) => {
    const from = previous
    const unchanged = location === from && historyAction === previousAction
    previous = location
    previousAction = historyAction
    // Consume at the first notification, before downstream subscribers can
    // navigate again. Never let a blocked/unissued write claim their entry.
    const issued = issuing
    issuing = null
    if (navigation.state !== 'idle') {
      receipt = null
      return
    }
    if (unchanged && !issued) return
    receipt = null
    if (issued && location !== from && historyAction === 'REPLACE' && from === issued.from
      && location.pathname === from.pathname && location.hash === from.hash && location.search === issued.search) {
      issued.committed = true
      receipt = { owner: issued.owner, entry: location }
    }
  })

  const history: ReplayHistory = {
    owns: (owner, key) => receipt?.owner === owner && receipt.entry.key === key && read() === receipt.entry,
    issue(owner, from, search, write) {
      if (issuing || read() !== from) return false
      const issued = { owner, from, search, committed: false }
      issuing = issued
      try {
        write()
        return issued.committed
      } finally {
        // Never attribute a later notification to a write that didn't settle here.
        if (issuing === issued) issuing = null
      }
    },
  }
  // A pending navigation can already be leaving the source, even though the
  // old path is still committed. Query/hash-only updates keep that source.
  const isCurrent = (pathname: string, { location, navigation } = router.state) =>
    location.pathname === pathname && (!navigation.location || navigation.location.pathname === pathname)
  const paths: PathObserver = {
    isCurrent,
    onDeparture: (pathname, notify) => router.subscribe(state => {
      if (!isCurrent(pathname, state)) notify()
    }),
  }
  return Object.assign(read, { history, paths })
}
