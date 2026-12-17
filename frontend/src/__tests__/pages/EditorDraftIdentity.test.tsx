import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { transferableAbortController } from 'node:util'
import { createMemoryRouter, Link, MemoryRouter, Route, RouterProvider, Routes, useParams } from 'react-router-dom'
import { describe, expect, it, onTestFinished, vi } from 'vitest'
import { createReplayLocationReader, ReplayLocationReader } from '../../hooks/useReplayCursor'
import { ScenarioEditorPage } from '../../pages/editor/ScenarioEditorPage'

const library = { name: 'Archive', date: '2020-02-01', era: 'library_volume' }
const census = { name: 'Archive', date: '2021-06-01' }
const valid = { valid: true, errors: [] }

// Each captured POST remains unresolved until that particular request is answered.
function mailbox() {
  const requests: { body: unknown; reply: (data: unknown, status?: number) => Promise<void> }[] = []
  const post = (init: RequestInit | undefined) => new Promise<Response>((resolve) => {
    if (init?.method !== 'POST') throw new Error('Expected a POST')
    requests.push({
      body: JSON.parse(String(init.body)),
      reply: (data, status = 200) => act(async () => { resolve(Response.json(data, { status })) }),
    })
  })
  return { requests, post }
}

function RunDestination() {
  return <h1>Received {useParams().id}</h1>
}

function prepare() {
  const checks = mailbox()
  const jobs = mailbox()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  // Display names are deliberately not source identifiers.
  const record = (config: typeof census) => ({ name: 'Shared title', config, force_summary: {} })
  client.setQueryData(['scenarios', 'library'], record(library))
  client.setQueryData(['scenarios', 'census'], record(census))
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    const url = String(path)
    if (url === '/api/scenarios/validate') return checks.post(init)
    if (url === '/api/runs/from-config') return jobs.post(init)
    if (url === '/api/meta/eras') return Response.json([])
    if (url === '/api/meta/schools') return Response.json([])
    if (url === '/api/meta/space-catalog') return Response.json({ constellations: [], asat_weapons: [] })
    if (url.startsWith('/api/meta/commanders')) return Response.json([])
    if (url === '/api/scenarios/library') return Response.json(record({ ...library, date: '2022-01-01' }))
    throw new Error(`Unexpected HTTP request: ${url}`)
  })
  return { checks: checks.requests, jobs: jobs.requests, client, fetch }
}

function mount() {
  const fixture = prepare()
  render(
    <QueryClientProvider client={fixture.client}>
      <MemoryRouter initialEntries={['/scenarios/library/edit']}>
        <Link to="/scenarios/census/edit">Open census</Link>
        <Routes>
          <Route path="/scenarios/:name/edit" element={<ScenarioEditorPage />} />
          <Route path="/runs/:id" element={<RunDestination />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return fixture
}

const sourcePath = '/scenarios/library/edit'

function mountDataRouter() {
  const fixture = prepare()
  // The router constructs Node's Request, which needs a signal from the same realm.
  vi.spyOn(globalThis, 'AbortController').mockImplementation(function () { return transferableAbortController() })
  let finishLoader!: (value: null) => void
  const loading = new Promise<null>(resolve => { finishLoader = resolve })
  const router = createMemoryRouter([
    { path: '/scenarios/:name/edit', element: <ScenarioEditorPage /> },
    { path: '/catalog', loader: () => loading, element: <h1>Catalog</h1> },
    { path: '/runs/:id', element: <RunDestination /> },
  ], { initialEntries: [sourcePath] })
  onTestFinished(() => router.dispose())
  render(
    <QueryClientProvider client={fixture.client}>
      <ReplayLocationReader.Provider value={createReplayLocationReader(router)}>
        <RouterProvider router={router} />
      </ReplayLocationReader.Provider>
    </QueryClientProvider>,
  )
  return { ...fixture, router, finishLoader }
}

const name = () => screen.getByRole('textbox', { name: 'Name' })
const rename = (value: string) => fireEvent.change(name(), { target: { value } })
const click = (label: string) => fireEvent.click(screen.getByRole('button', { name: label }))

describe('editor draft ownership', () => {
  it.each(['validation', 'submission'] as const)('ignores an outgoing %s reply while the next route loads', async step => {
    const { checks, jobs, router, finishLoader } = mountDataRouter()
    const outgoing = name()
    click('Run This Config')
    if (step === 'submission') await checks[0]!.reply(valid)

    let departure!: Promise<void>
    act(() => { departure = router.navigate('/catalog') })
    expect(router.state.navigation.location?.pathname).toBe('/catalog')
    expect(router.state.location.pathname).toBe(sourcePath)
    expect(name()).toBe(outgoing)

    if (step === 'validation') {
      await checks[0]!.reply(valid)
      expect(jobs).toHaveLength(0)
    } else {
      await jobs[0]!.reply({ run_id: 'old-receipt' }, 202)
      expect(router.state.location.pathname).toBe(sourcePath)
      expect(router.state.navigation.location?.pathname).toBe('/catalog')
    }
    await act(async () => { finishLoader(null); await departure })
    expect(screen.getByRole('heading', { name: 'Catalog' })).toBeInTheDocument()
  })

  it.each(['validation', 'submission'] as const)('ignores an outgoing %s reply after the router commits but before React renders', async step => {
    const { checks, jobs, router } = mountDataRouter()
    const outgoing = name()
    click('Run This Config')
    if (step === 'submission') await checks[0]!.reply(valid)
    await act(async () => {
      await router.navigate('/scenarios/census/edit')
      expect(router.state.navigation.state).toBe('idle')
      expect(router.state.location.pathname).toBe('/scenarios/census/edit')
      expect(name()).toBe(outgoing)
      if (step === 'validation') await checks[0]!.reply(valid)
      else await jobs[0]!.reply({ run_id: 'old-receipt' }, 202)
      // Drain response parsing and its continuation inside the outgoing React batch.
      await nextTurn()
      expect(name()).toBe(outgoing)
      expect(jobs).toHaveLength(step === 'submission' ? 1 : 0)
      expect(router.state.location.pathname).toBe('/scenarios/census/edit')
    })
    expect(router.state.location.pathname).toBe('/scenarios/census/edit')
    expect(screen.getByLabelText('Date')).toHaveValue(census.date)
  })

  it('does not revive a request after Back restores the original editor entry before React commits', async () => {
    const { checks, jobs, router } = mountDataRouter()
    const outgoing = name()
    const originalKey = router.state.location.key
    click('Run This Config')
    await act(async () => {
      await router.navigate('/scenarios/census/edit')
      expect(router.state.location.pathname).toBe('/scenarios/census/edit')
      expect(name()).toBe(outgoing)
      await router.navigate(-1)
    })
    expect(router.state.location.key).toBe(originalKey)
    expect(name()).toBe(outgoing)
    // The restored draft can retry even if the obsolete request never replies.
    click('Run This Config')
    expect(checks).toHaveLength(2)
    await checks[0]!.reply(valid)
    expect(jobs).toHaveLength(0)
    expect(screen.getByRole('button', { name: /validating before run/i })).toBeDisabled()
    await checks[1]!.reply(valid)
    expect(jobs).toHaveLength(1)
  })

  it('keeps the same draft and pending request on a query/hash-only update', async () => {
    const { checks, jobs, router } = mountDataRouter()
    const outgoing = name()
    rename('Edited archive')
    click('Run This Config')
    await act(() => router.navigate(`${sourcePath}?panel=general#title`))
    expect(name()).toBe(outgoing)
    expect(name()).toHaveValue('Edited archive')
    await checks[0]!.reply(valid)
    expect(jobs).toHaveLength(1)
    await jobs[0]!.reply({ run_id: 'current-receipt' }, 202)
    expect(screen.getByRole('heading', { name: 'Received current-receipt' })).toBeInTheDocument()
  })

  it('stays on the draft when a receipt does not identify a single run', async () => {
    const { checks, jobs, router } = mountDataRouter()
    click('Run This Config')
    await checks[0]!.reply(valid)
    await jobs[0]!.reply({ run_id: 'catalog/print' }, 202)
    expect(router.state.location.pathname).toBe(sourcePath)
    expect(screen.getByRole('alert')).toHaveTextContent(/did not identify a run/i)
    expect(screen.getByRole('button', { name: 'Run This Config' })).toBeEnabled()
  })

  it('discards a late verdict and clears the current verdict on the next edit', async () => {
    const { checks, jobs } = mount()
    click('Validate')
    rename('New edition')
    await checks[0]!.reply({ valid: false, errors: ['Old edition error'] })
    expect(screen.queryByText('Old edition error')).not.toBeInTheDocument()
    expect(checks).toHaveLength(1)

    click('Validate')
    expect(checks[1]!.body).toEqual({ config: { ...library, name: 'New edition' } })
    await checks[1]!.reply({ valid: false, errors: ['Current edition error'] })
    expect(screen.getByRole('alert')).toHaveTextContent('Current edition error')
    rename('Corrected edition')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()

    click('Validate')
    await checks[2]!.reply(valid)
    expect(screen.getByRole('status')).toHaveTextContent(/valid/i)
    rename('Another edition')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(checks).toHaveLength(3)
    expect(jobs).toHaveLength(0)
  })

  it('preserves a local edit on same-source refresh but starts a fresh draft on a cached route switch', async () => {
    const { checks, jobs, client, fetch } = mount()
    const originalInput = name()
    expect(screen.getByLabelText('Era')).toHaveValue(library.era)
    rename('Local edition')
    await act(() => client.refetchQueries({ queryKey: ['scenarios', 'library'] }))
    expect(name()).toBe(originalInput)
    expect(name()).toHaveValue('Local edition')
    fetch.mockResolvedValueOnce(Response.json({ detail: 'temporarily unavailable' }, { status: 503 }))
    await act(() => client.refetchQueries({ queryKey: ['scenarios', 'library'] }))
    expect(await screen.findByText(/source refresh failed/i)).toBeInTheDocument()
    expect(name()).toBe(originalInput)
    expect(name()).toHaveValue('Local edition')
    expect(screen.getByRole('button', { name: /Changes/ })).toHaveTextContent('Changes (1)')
    click('Run This Config')
    expect(checks[0]!.body).toEqual({ config: { ...library, name: 'Local edition' } })
    fireEvent.click(screen.getByRole('link', { name: 'Open census' }))
    expect(name()).toHaveValue(census.name)
    expect(screen.getByLabelText('Date')).toHaveValue(census.date)
    expect(screen.getByRole<HTMLOptionElement>('option', { name: /era omitted/i }).selected).toBe(true)
    expect(screen.getByText('No changes from original.')).toBeInTheDocument()
    await checks[0]!.reply(valid)
    expect(checks).toHaveLength(1)
    expect(jobs).toHaveLength(0)
    expect(name()).toHaveValue(census.name)
    expect(fetch).not.toHaveBeenCalledWith('/api/scenarios/census')
    click('Validate')
    expect(checks[1]!.body).toEqual({ config: census })
    await checks[1]!.reply(valid)
    expect(screen.getByRole('status')).toHaveTextContent(/schema, era and clock validation passed for this draft/i)
  })

  it('runs only the explicitly re-requested and still-current draft', async () => {
    const { checks, jobs } = mount()
    // Two clicks in one React batch, before disabled state can commit.
    const run = screen.getByRole('button', { name: 'Run This Config' })
    act(() => { run.click(); run.click() })
    expect(screen.getByRole('button', { name: /validating before run/i })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Validate' })).toBeDisabled()
    rename('Chosen edition')
    click('Run This Config')
    await checks[0]!.reply(valid)
    expect(jobs).toHaveLength(0)
    const body = { config: { ...library, name: 'Chosen edition' } }
    expect(checks.map(r => r.body)).toEqual([{ config: library }, body])
    await checks[1]!.reply(valid)
    await waitFor(() => expect(jobs).toHaveLength(1))
    expect(jobs[0]!.body).toEqual({ ...body, seed: 42, max_ticks: 10_000 })
    fireEvent.click(screen.getByRole('button', { name: /submitting/i }))
    await jobs[0]!.reply({ run_id: 'chosen-receipt' }, 202)
    expect(screen.getByRole('heading', { name: 'Received chosen-receipt' })).toBeInTheDocument()
    expect(checks).toHaveLength(2)
    expect(jobs).toHaveLength(1)
  })

  it.each([
    ['edit', 202], ['leave', 202], ['edit', 503],
  ] as const)('ignores the issued submit after %s (response %i)', async (action, status) => {
    const { checks, jobs } = mount()
    click('Run This Config')
    await checks[0]!.reply(valid)
    expect(jobs).toHaveLength(1)
    if (action === 'edit') rename('Unsubmitted edition')
    else fireEvent.click(screen.getByRole('link', { name: 'Open census' }))
    await jobs[0]!.reply(status === 202 ? { run_id: 'earlier-receipt' } : { detail: 'Earlier submission failed' }, status)
    expect(screen.queryByText('Received earlier-receipt')).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(name()).toHaveValue(action === 'edit' ? 'Unsubmitted edition' : census.name)
    expect(jobs).toHaveLength(1)
  })

  it.each([
    ['Validate', { valid: false, errors: [] }],
    ['Run This Config', { valid: 'true', errors: [] }],
    ['Run This Config', { valid: true, errors: ['Conflicting verdict'] }],
  ] as const)('%s does not treat %j as a positive verdict', async (action, result) => {
    const { checks, jobs } = mount()
    click(action)
    await checks[0]!.reply(result)
    expect(screen.getByRole('alert')).toHaveTextContent(/valid/i)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(jobs).toHaveLength(0)
  })
})
