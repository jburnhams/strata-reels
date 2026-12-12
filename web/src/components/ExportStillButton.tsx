import { AsyncButton, useAsyncAction } from 'strata-react'
import { api } from '../api'

/** Parse the `filename="..."` parameter from a Content-Disposition header, if present. */
export function filenameFromDisposition(header: string | null, fallback: string): string {
  const match = header?.match(/filename="([^"]+)"/)
  return match?.[1] || fallback
}

/** Read the live playback time from a player ref, falling back to `fallback` when unmounted. */
export function currentTimeOf(ref?: { current: { time: number } | null }, fallback = 0): number {
  return ref?.current?.time ?? fallback
}

/** Button that requests a full-resolution, full-pipeline PNG still at the preview's current timestamp and downloads it. */
export function ExportStillButton({
  getUrl,
  fallbackName = 'still.png',
  disabled = false,
}: {
  getUrl: () => string
  fallbackName?: string
  disabled?: boolean
}) {
  const exportStill = useAsyncAction(async () => {
    const res = await fetch(api.url(getUrl()))
    if (!res.ok) {
      let detail = `Still export failed (${res.status})`
      try {
        const body = (await res.json()) as { detail?: string }
        if (body.detail) detail = body.detail
      } catch {
        // Non-JSON error body
      }
      throw new Error(detail)
    }
    const blob = await res.blob()
    const name = filenameFromDisposition(res.headers.get('content-disposition'), fallbackName)
    const objUrl = URL.createObjectURL(blob)
    try {
      const a = document.createElement('a')
      a.href = objUrl
      a.download = name
      document.body.appendChild(a)
      a.click()
      a.remove()
    } finally {
      URL.revokeObjectURL(objUrl)
    }
  })

  return (
    <AsyncButton
      size="sm"
      variant="outline"
      disabled={disabled}
      phase={exportStill.phase}
      error={exportStill.error}
      labels={{ idle: 'Export still', pending: 'Exporting…', done: 'Exported' }}
      onPress={() => void exportStill.run()}
    />
  )
}
