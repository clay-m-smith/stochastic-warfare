import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { ReactNode } from 'react'
import { useExport } from '../../hooks/useExport'

function wrapper({ children }: { children: ReactNode }) {
  return <MemoryRouter>{children}</MemoryRouter>
}

beforeEach(() => {
  vi.restoreAllMocks()
  vi.stubGlobal('URL', {
    ...URL,
    createObjectURL: vi.fn().mockReturnValue('blob:test'),
    revokeObjectURL: vi.fn(),
  })
})

describe('useExport', () => {
  it('downloadJSON triggers download', () => {
    const { result } = renderHook(() => useExport(), { wrapper })
    act(() => result.current.downloadJSON({ key: 'value' }, 'test.json'))
    expect(URL.createObjectURL).toHaveBeenCalled()
    expect(URL.revokeObjectURL).toHaveBeenCalled()
  })

  it('downloads CSV with ordered rows and quoted delimiters and line breaks', async () => {
    const { result } = renderHook(() => useExport(), { wrapper })
    const read = new FileReader()
    const text = new Promise<string>((resolve, reject) => {
      read.onload = () => resolve(String(read.result))
      read.onerror = () => reject(read.error)
    })
    vi.mocked(URL.createObjectURL).mockImplementationOnce(blob => {
      read.readAsText(blob as Blob)
      return 'blob:test'
    })
    act(() => result.current.downloadCSV(['tick', 'source'], [
      [7, 'ordinary'], [7, 'a,"b"'], [7, 'c\rd'], [6, 'é\nf'],
    ], 'test.csv'))
    expect(URL.createObjectURL).toHaveBeenCalledTimes(1)
    await expect(text).resolves.toBe('tick,source\n7,ordinary\n7,"a,""b"""\n7,"c\rd"\n6,"é\nf"')
  })

  it('downloadYAML generates YAML content', () => {
    const { result } = renderHook(() => useExport(), { wrapper })
    act(() => result.current.downloadYAML({ name: 'test' }, 'test.yaml'))
    expect(URL.createObjectURL).toHaveBeenCalled()
  })

  it('printReport navigates to print page', () => {
    const { result } = renderHook(() => useExport(), { wrapper })
    act(() => result.current.printReport('run123'))
  })
})
