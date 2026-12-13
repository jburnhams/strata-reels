import { Check, Download, Sparkles } from 'lucide-react'
import { Button, ButtonLink, format, Status, useAsyncAction } from 'strata-react'
import { api, type ExportItem, type ExportKind } from '../api'

export interface ExportButtonProps {
  sourceId: number
  projectId?: number
  kind: ExportKind
  itemIndex?: number
  label: string
  status?: ExportItem
  statusError?: string
  onStarted: (item: ExportItem) => void | Promise<void>
}

function progressLabel(item: ExportItem): string {
  if (item.state === 'queued') return 'Export queued…'
  const pct = item.progress != null ? ` (${format.share(item.progress)})` : ''
  return `${item.progress_text ?? 'Exporting'}${pct}`
}

export function ExportButton({ sourceId, projectId, kind, itemIndex, label, status, statusError, onStarted }: ExportButtonProps) {
  const start = useAsyncAction(async () => {
    const res = await api.post('/api/sources/{source_id}/exports', {
      path: { source_id: sourceId },
      json: {
        kind,
        item_index: itemIndex ?? null,
        project_id: projectId ?? null,
      },
    })
    await onStarted(res)
  })

  if (status && (status.state === 'queued' || status.state === 'running')) {
    return <Status tone="info">{progressLabel(status)}</Status>
  }

  if (status && status.state === 'done' && status.url) {
    return (
      <ButtonLink size="sm" variant="outline" icon={Download} href={api.url(status.url)} download>
        <Check aria-hidden className="size-3.5 text-success" />
        {`Exported ${label}`}
      </ButtonLink>
    )
  }

  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <Button size="sm" variant="outline" disabled={start.phase === 'pending'} onClick={() => void start.run()}>
        <Sparkles aria-hidden />
        {start.phase === 'pending' ? `Starting export…` : status?.state === 'failed' ? `Retry export ${label}` : `Export ${label}`}
      </Button>
      {(start.error || status?.error || statusError) && (
        <Status tone="warning">{start.error ?? status?.error ?? statusError ?? 'Export failed'}</Status>
      )}
    </span>
  )
}
