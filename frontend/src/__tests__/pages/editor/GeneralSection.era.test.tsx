import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { GeneralSection } from '../../../pages/editor/GeneralSection'

const catalog = [
  { name: 'Modern', value: 'modern', disabled_modules: [] },
  { name: 'WW1', value: 'ww1', disabled_modules: [] },
  { name: 'WW1', value: 'archive_copy', disabled_modules: [] },
]

function mount(source: Record<string, unknown>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const config = Object.freeze({ name: 'Archive entry', duration_hours: 1, ...source })
  const dispatch = vi.fn()
  render(
    <QueryClientProvider client={client}>
      <GeneralSection config={config} dispatch={dispatch} />
    </QueryClientProvider>,
  )
  const select = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Era' })
  return { client, dispatch, select }
}

describe('GeneralSection era source', () => {
  it('keeps the authored ID selected as a delayed catalog arrives and then stops listing it', async () => {
    let finish!: (response: Response) => void
    const fetch = vi.spyOn(globalThis, 'fetch')
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve }))
      .mockResolvedValue(Response.json(catalog.slice(0, 2)))
    const { client, dispatch, select } = mount({ era: 'Archive_Copy' })

    expect(select).toHaveValue('archive_copy')
    expect(select.selectedOptions[0]).toHaveTextContent(/archive_copy.*loading/i)
    expect(select.selectedOptions[0]).toBeDisabled()

    finish(Response.json(catalog))
    await waitFor(() => expect(select.selectedOptions[0]).toBeEnabled())
    expect(select).toHaveValue('archive_copy')
    expect(select.selectedOptions[0]).toHaveTextContent('archive_copy')
    expect(Array.from(select.options).map(o => o.value)).toEqual(catalog.map(e => e.value))

    await act(() => client.invalidateQueries({ queryKey: ['eras'] }))
    await waitFor(() => expect(select.selectedOptions[0]).toHaveTextContent(/archive_copy.*not listed/i))
    expect(select).toHaveValue('archive_copy')
    expect(select.selectedOptions[0]).toBeDisabled()
    expect(fetch.mock.calls).toEqual([['/api/meta/eras'], ['/api/meta/eras']])
    expect(dispatch).not.toHaveBeenCalled()
  })

  it('does not treat a cached alias as verified when refreshing the catalog fails', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json(catalog))
      .mockResolvedValue(Response.json({}, { status: 503 }))
    const { client, dispatch, select } = mount({ era: 'archive_copy' })
    await screen.findByRole('option', { name: 'Modern' })
    await act(() => client.invalidateQueries({ queryKey: ['eras'] }))
    await waitFor(() => expect(select.selectedOptions[0]).toHaveTextContent(/archive_copy.*unavailable/i))
    expect(select).toHaveValue('archive_copy')
    expect(select.selectedOptions[0]).toBeDisabled()
    expect(dispatch).not.toHaveBeenCalled()
  })

  it('matches a listed canonical ID without imposing browser whitespace rules on the source', async () => {
    // Python's registry accepts U+FEFF as part of an identifier, unlike JS trim().
    const alias = { name: 'archive label', value: '\uFEFFarchive', disabled_modules: [] }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json([...catalog, alias]))
    const { select, dispatch } = mount({ era: '\uFEFFArchive' })
    await screen.findByRole('option', { name: 'Modern' })
    expect(select).toHaveValue(alias.value)
    expect(select.selectedOptions[0]).toBeEnabled()
    expect(dispatch).not.toHaveBeenCalled()
  })

  it('distinguishes the omitted default and dispatches only a chosen registry ID', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json(catalog))
    const { select, dispatch } = mount({})
    await screen.findByRole('option', { name: 'Modern' })
    expect(select.selectedOptions[0]).toHaveTextContent(/modern.*default/i)
    expect(select.selectedOptions[0]).toBeDisabled()
    expect(dispatch).not.toHaveBeenCalled()
    await userEvent.selectOptions(select, 'archive_copy')
    expect(dispatch.mock.calls).toEqual([[{ type: 'SET_FIELD', path: ['era'], value: 'archive_copy' }]])
  })

  it.each([
    ['modern', 'modern', /^Modern$/],
    ['Ww1', 'ww1', /^WW1$/],
    [' WW1 ', ' WW1 ', /" WW1 ".*not listed/],
  ])('displays %j without rewriting it', async (era, value, label) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json(catalog))
    const { select, dispatch } = mount({ era })
    await screen.findByRole('option', { name: 'Modern' })
    expect(select).toHaveValue(value)
    expect(select.selectedOptions[0]).toHaveTextContent(label)
    expect(dispatch).not.toHaveBeenCalled()
  })
})
