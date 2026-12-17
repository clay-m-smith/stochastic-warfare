import { fetchRunEvents } from '../api/runs'
import { encodeCsvRow } from './format'

const PAGE_SIZE = 10_000

/** Encode each validated page in stored order; only expose the finished CSV. */
export async function readRetainedEventCsv(
  runId: string,
  signal?: AbortSignal,
): Promise<{ blob: Blob; count: number; expectedCount: number }> {
  const parts: BlobPart[] = ['tick,event_type,source,data']
  let offset = 0
  let expectedCount: number | undefined
  do {
    signal?.throwIfAborted()
    const page = await fetchRunEvents(runId, { offset, limit: PAGE_SIZE }, signal)
    signal?.throwIfAborted()
    if (!page || !Number.isSafeInteger(page.total) || page.total < 0) {
      throw new Error(`Invalid retained event total at offset ${offset}`)
    }
    expectedCount ??= page.total
    if (page.total !== expectedCount || page.offset !== offset || page.limit !== PAGE_SIZE) {
      throw new Error(`Inconsistent retained event pagination at offset ${offset}`)
    }
    const count = Math.min(PAGE_SIZE, expectedCount - offset)
    if (!Array.isArray(page.events) || page.events.length !== count) {
      throw new Error(`Expected ${count} retained events at offset ${offset}`)
    }
    if (count > 0) {
      const lines = page.events.map((e, rowIndex) => {
        if (
          !e
          || typeof e !== 'object'
          || !Number.isSafeInteger(e.tick)
          || typeof e.event_type !== 'string'
          || typeof e.source !== 'string'
        ) {
          throw new Error(`Malformed retained event row at index ${offset + rowIndex}`)
        }
        return encodeCsvRow([e.tick, e.event_type, e.source, JSON.stringify(e.data ?? {})])
      })
      parts.push('\n', new Blob([lines.join('\n')]))
    }
    offset += count
  } while (offset < expectedCount)

  return { blob: new Blob(parts, { type: 'text/csv' }), count: offset, expectedCount }
}
