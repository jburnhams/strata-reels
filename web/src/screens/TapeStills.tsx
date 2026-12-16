// The Stills tab of a source video page (TapeScreen): displays sharp, pan-aware stills extracted
// automatically on ingest (src/app/still_extract.py), keyed by raw file hash so the same video in
// multiple projects or clipped sub-sources is extracted once and filtered to `[clip_start, clip_end]`.
import { Play } from 'lucide-react'
import { useMemo, useState } from 'react'
import {
  Button,
  DataView,
  EmptyState,
  format,
  type Job,
  Lightbox,
  type LightboxItem,
  PropertyList,
  Thumbnail,
  TileGrid,
  TileGridSkeleton,
  useLoad,
} from 'strata-react'
import { api, keys, type SourceStills, type StillItem, type WorkflowRun } from '../api'
import { ExportStillButton } from '../components/ExportStillButton'

const REASON_LABELS: Record<StillItem['reason'], string> = {
  pan: 'Pan',
  cut: 'Scene cut',
  action: 'Action',
  coverage: 'Coverage',
}

/** Human-readable summary for the Stills tab header. */
export function stillsSummary(data: SourceStills): string {
  const count = format.count(data.stills.length, 'still')
  const clipped = data.clip_start != null || data.clip_end != null
  if (clipped && data.total_in_file > data.stills.length) {
    return `${count} in this clip (${format.integer(data.total_in_file)} across the full file)`
  }
  return count
}

/** URL for the full-pipeline lossless PNG export of an exact raw-file `frame` of `source`. */
export function stillExportUrl(id: number, frame: number, projectId?: number): string {
  const params = new URLSearchParams({ frame: String(frame) })
  if (projectId != null) params.set('project_id', String(projectId))
  return `/api/sources/${id}/still?${params.toString()}`
}

export function TapeStills({
  id,
  sourceName,
  projectId,
  run,
  onSeek,
}: {
  id: number
  sourceName: string
  projectId?: number
  run: Job<WorkflowRun>
  onSeek: (t: number, play?: boolean) => void
}) {
  const stillsDone = run.status === 'ready' && run.data.stages.find(s => s.name === 'stills')?.state === 'done'
  const load = useLoad({
    queryKey: [...keys.stills(id), stillsDone] as const,
    queryFn: () => api.get('/api/sources/{source_id}/stills', { path: { source_id: id } }),
  })

  const [openIndex, setOpenIndex] = useState<number | null>(null)
  const readyData = load.status === 'ready' ? load.data : undefined
  const stills: readonly StillItem[] = readyData?.stills ?? []

  const lightboxItems = useMemo<LightboxItem[]>(
    () =>
      stills.map(s => ({
        id: String(s.frame),
        src: api.url(s.url),
        label: `Still at ${format.runningTime(s.time)} (${REASON_LABELS[s.reason]})`,
        position: format.runningTime(s.time),
      })),
    [stills],
  )

  const byFrame = useMemo(() => new Map(stills.map(s => [String(s.frame), s])), [stills])

  return (
    <DataView
      state={load}
      skeleton={<TileGridSkeleton count={8} aspect="landscape" tileSize="md" />}
      isEmpty={d => !d.ready || d.stills.length === 0}
      empty={
        readyData?.ready ? (
          <EmptyState title="No stills in this range">
            None of the stills extracted from this video fall inside this clip’s start and end bounds.
          </EmptyState>
        ) : (
          <EmptyState title="Stills are still being extracted">
            Sharp, pan-aware stills are extracted automatically during ingest and reused whenever this video appears in another project or
            clip.
          </EmptyState>
        )
      }
    >
      {data => {
        const clipped = data.clip_start != null || data.clip_end != null
        return (
          <div className="grid gap-4">
            <p className="type-body-sm text-muted-foreground tabular-nums">{stillsSummary(data)}</p>
            <TileGrid
              label="Extracted stills"
              items={data.stills}
              itemKey={s => String(s.frame)}
              itemLabel={s => `Still at ${format.runningTime(s.time)} (${REASON_LABELS[s.reason]})`}
              aspect="landscape"
              tileSize="md"
              renderImage={s => (
                <Thumbnail
                  src={api.url(s.url)}
                  alt={`Still at ${format.runningTime(s.time)}`}
                  missing="Still image unavailable"
                  aspect="16/9"
                />
              )}
              caption={s => <span className="tabular-nums">{format.runningTime(s.time)}</span>}
              detail={s => (s.faces > 0 ? `${REASON_LABELS[s.reason]} · ${format.count(s.faces, 'face')}` : REASON_LABELS[s.reason])}
              onAction={still => {
                const idx = data.stills.findIndex(item => item.frame === still.frame)
                setOpenIndex(Math.max(idx, 0))
              }}
            />
            <Lightbox
              title={`Stills of ${sourceName}`}
              items={lightboxItems}
              index={openIndex ?? 0}
              onIndexChange={setOpenIndex}
              open={openIndex !== null}
              onOpenChange={() => setOpenIndex(null)}
              missing="This still could not be loaded."
              aspect={16 / 9}
              strip={data.stills.length > 1}
              detailsLabel="Still details"
              details={item => {
                const st = byFrame.get(item.id) as StillItem
                const rows = [
                  { term: 'Time', value: <span className="tabular-nums">{format.runningTime(st.time)}</span> },
                  ...(clipped
                    ? [{ term: 'File time', value: <span className="tabular-nums">{format.runningTime(st.file_time)}</span> }]
                    : []),
                  { term: 'Selected for', value: REASON_LABELS[st.reason] },
                  ...(st.faces > 0 ? [{ term: 'Faces', value: format.count(st.faces, 'face') }] : []),
                  { term: 'Sharpness', value: <span className="tabular-nums">{format.decimal(st.sharpness)}</span> },
                  { term: 'Frame', value: <span className="tabular-nums">{format.integer(st.frame)}</span> },
                ]
                return <PropertyList items={rows} />
              }}
              actions={item => {
                const st = byFrame.get(item.id) as StillItem
                return (
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => {
                        onSeek(st.time, true)
                        setOpenIndex(null)
                      }}
                    >
                      <Play className="size-3.5" aria-hidden />
                      Jump to moment
                    </Button>
                    <ExportStillButton getUrl={() => stillExportUrl(id, st.frame, projectId)} fallbackName={`${sourceName}-still.png`} />
                  </div>
                )
              }}
            />
          </div>
        )
      }}
    </DataView>
  )
}
