import { useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import { encodeCsvRow } from '../lib/format'
import { configToYaml } from '../lib/yamlExport'

function triggerDownload(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}

export function useExport() {
  const navigate = useNavigate()

  const downloadJSON = useCallback((data: unknown, filename: string) => {
    const json = JSON.stringify(data, null, 2)
    triggerDownload(new Blob([json], { type: 'application/json' }), filename)
  }, [])

  const downloadCSV = useCallback((headers: string[], rows: unknown[][], filename: string) => {
    const lines = [
      headers.join(','),
      ...rows.map(encodeCsvRow),
    ]
    triggerDownload(new Blob([lines.join('\n')], { type: 'text/csv' }), filename)
  }, [])

  const downloadYAML = useCallback((config: Record<string, unknown>, filename: string) => {
    const text = configToYaml(config)
    triggerDownload(new Blob([text], { type: 'text/yaml' }), filename)
  }, [])

  const printReport = useCallback(
    (runId: string) => {
      navigate(`/runs/${runId}/print`)
    },
    [navigate],
  )

  return { downloadBlob: triggerDownload, downloadJSON, downloadCSV, downloadYAML, printReport }
}
