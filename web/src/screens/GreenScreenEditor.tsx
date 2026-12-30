// The one question: "Where is the green screen, and how cleanly is it masked?" Custom editor for the `greenscreen`
// timeline filter (`src/app/greenscreen.py`), registered through `filterEditors.ts`. Uses `RegionEditor` with free
// aspect ratio for the crop/garbage-matte box, calls `POST .../timeline/greenscreen/detect` to auto-detect cloth bounds
// and lighting stats across sampled frames, and renders a live keyed frame preview (`Composite` / `Alpha matte`) with
// a frame scrubber and a project background source picker. The generic `ParamForm` rendered below this editor holds the
// fine-tuning sliders (softness, core protect, choke, guided radius, despill, scale, offsets, backdrop).
import { useMemo, useState } from 'react'
import {
  Alert,
  AsyncButton,
  Button,
  ButtonLink,
  type EditableRegion,
  Field,
  NativeSelect,
  RegionEditor,
  Slider,
  ToggleGroup,
  useAsyncAction,
  useLoad,
} from 'strata-react'
import { api, type DetectScreen, keys } from '../api'
import { type FilterEditorProps, registerFilterEditor } from './filterEditors'
import { seconds } from './timelineDoc'

const FALLBACK: readonly [number, number] = [1920, 1080]

const num = (v: unknown, fallback: number): number => (typeof v === 'number' && Number.isFinite(v) ? v : fallback)
const round4 = (n: number): number => Math.round(n * 10000) / 10000

function clampCrop(region: EditableRegion, size: readonly [number, number]) {
  const cx = round4(Math.max(0, Math.min(0.95, region.x / size[0])))
  const cy = round4(Math.max(0, Math.min(0.95, region.y / size[1])))
  const cw = round4(Math.max(0.05, Math.min(1 - cx, region.w / size[0])))
  const ch = round4(Math.max(0.05, Math.min(1 - cy, region.h / size[1])))
  return { crop_x: cx, crop_y: cy, crop_w: cw, crop_h: ch }
}

function BackgroundSourcePicker({
  projectId,
  value,
  onChange,
  disabled,
}: {
  projectId: number
  value: number
  onChange: (id: number) => void
  disabled?: boolean
}) {
  const load = useLoad({
    queryKey: keys.project(projectId),
    queryFn: () => api.get('/api/projects/{project_id}', { path: { project_id: projectId } }),
  })
  const choices = load.status === 'ready' ? load.data.members.filter(m => m.kind !== 'audio') : []
  return (
    <Field label="Background source" hint="Overrides the backdrop choice with a still image or video from this project.">
      <NativeSelect value={String(value)} disabled={disabled} onChange={e => onChange(Number(e.target.value))}>
        <option value="0">None (use backdrop / lower lane)</option>
        {choices.map(m => (
          <option key={m.id} value={String(m.id)}>
            {m.name} ({m.kind})
          </option>
        ))}
      </NativeSelect>
    </Field>
  )
}

export function GreenScreenEditor({ filter, values, onChange, disabled, picture, projectId }: FilterEditorProps) {
  const size = picture ? ([picture.width, picture.height] as const) : FALLBACK
  const cx = num(values.crop_x, 0)
  const cy = num(values.crop_y, 0)
  const cw = num(values.crop_w, 1)
  const ch = num(values.crop_h, 1)
  const bgSourceId = Math.round(num(values.background_source_id, 0))
  const [detected, setDetected] = useState<DetectScreen | null>(null)
  const [view, setView] = useState<'composite' | 'alpha'>('composite')
  const [framePct, setFramePct] = useState(50)
  const [exportFmt, setExportFmt] = useState<'rgba_mov' | 'matte_mp4' | 'fg_mp4'>('rgba_mov')

  const detect = useAsyncAction(async (pid: number) => {
    const res = await api.post('/api/projects/{project_id}/timeline/greenscreen/detect', {
      path: { project_id: pid },
      json: { filter_id: filter.id },
    })
    setDetected(res)
    onChange({
      crop_x: res.outer_rect[0],
      crop_y: res.outer_rect[1],
      crop_w: res.outer_rect[2],
      crop_h: res.outer_rect[3],
      screen_hue: res.screen_hue,
      use_contour_matte: true,
    })
  })

  const region: EditableRegion = {
    id: 'crop',
    label: 'Green screen',
    tone: 'success',
    x: cx * size[0],
    y: cy * size[1],
    w: cw * size[0],
    h: ch * size[1],
  }

  const previewAt = seconds(filter.at) + seconds(filter.length) * (framePct / 100)
  const previewKey = useMemo(() => JSON.stringify(values), [values])
  const previewUrl =
    projectId !== undefined
      ? api.url(
          `/api/projects/${projectId}/timeline/greenscreen/preview?${new URLSearchParams({
            filter_id: filter.id,
            at: previewAt.toFixed(3),
            view,
            v: previewKey,
          }).toString()}`,
        )
      : null
  const exportUrl =
    projectId !== undefined
      ? api.url(
          `/api/projects/${projectId}/timeline/greenscreen/export?${new URLSearchParams({
            filter_id: filter.id,
            fmt: exportFmt,
          }).toString()}`,
        )
      : null

  return (
    <section aria-label="Green screen crop and preview" className="grid gap-3">
      <div className="flex flex-wrap items-center gap-2">
        {projectId !== undefined && (
          <AsyncButton
            variant="outline"
            phase={detect.phase}
            labels={{ idle: 'Detect green screen', pending: 'Detecting…', done: 'Detected' }}
            disabled={disabled}
            onPress={() => void detect.run(projectId)}
          />
        )}
        {detected && (
          <Button
            variant="outline"
            disabled={disabled}
            onPress={() =>
              onChange({
                crop_x: detected.inscribed_rect[0],
                crop_y: detected.inscribed_rect[1],
                crop_w: detected.inscribed_rect[2],
                crop_h: detected.inscribed_rect[3],
                crop_to_box: true,
              })
            }
          >
            Tight pure-green crop
          </Button>
        )}
        <Button
          variant="outline"
          disabled={disabled}
          onPress={() => onChange({ crop_x: 0, crop_y: 0, crop_w: 1, crop_h: 1, crop_to_box: false })}
        >
          Reset crop
        </Button>
      </div>
      {detect.error && (
        <Alert tone="warning" title="Could not detect green screen">
          {detect.error}
        </Alert>
      )}
      {detected && (
        <p className="type-body-sm text-muted-foreground tabular-nums">
          Screen {detected.screen_hex} · hue {detected.screen_hue} · {detected.luminance_stops} stops spread ·{' '}
          {Math.round(detected.green_median * 100)}% green
        </p>
      )}
      <RegionEditor
        label="Green screen crop"
        size={size}
        regions={[region]}
        fields={false}
        onChange={next => onChange(clampCrop(next[0] as EditableRegion, size))}
      >
        {picture ? (
          <img src={picture.src} alt="Source frame for green screen crop" className="size-full object-cover" />
        ) : (
          <div className="grid size-full place-items-center bg-muted type-body-sm text-muted-foreground">No picture of this shot yet</div>
        )}
      </RegionEditor>
      {projectId !== undefined && (
        <BackgroundSourcePicker
          projectId={projectId}
          value={bgSourceId}
          disabled={disabled}
          onChange={id => onChange({ background_source_id: id })}
        />
      )}
      {previewUrl && (
        <div className="grid gap-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="type-label">Keyed preview</span>
            <ToggleGroup
              label="Preview view"
              value={view}
              onChange={v => setView(v as 'composite' | 'alpha')}
              options={[
                { value: 'composite', label: 'Composite' },
                { value: 'alpha', label: 'Alpha matte' },
              ]}
            />
          </div>
          <figure className="overflow-hidden rounded-surface border bg-muted">
            <img src={previewUrl} alt="Keyed green screen preview" className="block w-full" />
          </figure>
          <Field label="Preview frame (% of filter)">
            <Slider value={framePct} onChange={setFramePct} min={0} max={100} step={5} unit="percent" aria-label="Preview frame" />
          </Field>
        </div>
      )}
      {exportUrl && (
        <div className="grid gap-2">
          <Field label="Masked clip export" hint="Downloads the keyed filter span at native source resolution.">
            <NativeSelect
              value={exportFmt}
              disabled={disabled}
              onChange={e => setExportFmt(e.target.value as 'rgba_mov' | 'matte_mp4' | 'fg_mp4')}
            >
              <option value="rgba_mov">ProRes 4444 RGBA (.mov)</option>
              <option value="matte_mp4">Alpha matte (.mp4)</option>
              <option value="fg_mp4">Foreground on grey (.mp4)</option>
            </NativeSelect>
          </Field>
          <div>
            <ButtonLink href={exportUrl} download variant="outline">
              Export masked clip
            </ButtonLink>
          </div>
        </div>
      )}
    </section>
  )
}

registerFilterEditor('greenscreen', { Editor: GreenScreenEditor, picture: true })
