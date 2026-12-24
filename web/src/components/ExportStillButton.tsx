import { DownloadActionButton } from 'strata-react'
import { api } from '../api'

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
  return (
    <DownloadActionButton
      getUrl={() => api.url(getUrl())}
      fallbackName={fallbackName}
      disabled={disabled}
      labels={{ idle: 'Export still', pending: 'Exporting…', done: 'Exported' }}
    />
  )
}
