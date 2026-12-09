// The one question: "Where does the camera go?" The camera filter's own editor (`filterEditors.ts`): the picture under it with one
// window per waypoint, each a rectangle of the output's shape you drag and resize (strata-react's `RegionEditor`, which holds the
// shape through pointer, keys and numbers), and under it each waypoint's time and ease. The window's centre and size are the waypoint's
// `cx`, `cy` and `zoom` (`cameraPath.ts` does the sums the server does, so the window drawn is the window rendered). A drag on the
// empty picture adds a waypoint; Start, middle and end are told apart by their names and tones, not by colour alone.
//
// Why `RegionEditor` and not a new part: it already draws and moves named windows with a locked shape and a from/to preview (issue
// #190 of strata-react); a camera path is the same windows with a time on each. Its `mode="move"` is for two windows, so a path of
// any length uses `single` with the windows named by order, and the preview is left out.
//
// Everything else the filter has (the way it moves between points, handheld) is the generic form's, drawn below this editor.
// With no picture to show (the tape has no keyframes yet) the windows are drawn on a plain 16:9 frame (the render's shape; the tape's own size is only known with a keyframe), so the path can
// still be set; the picture is only what makes it easy to place.
import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import {
  AsyncButton,
  Button,
  DataView,
  type EditableRegion,
  EmptyState,
  Field,
  format,
  NativeSelect,
  NumberField,
  RegionEditor,
  Skeleton,
  useAsyncAction,
  useLoad,
} from 'strata-react'
import { api, keys } from '../api'
import { boxOf, EASES, newTime, OUTPUT_ASPECT, readWaypoints, retime, sampleBox, slowPush, type Waypoint, waypointOf } from './cameraPath'
import { type FilterEditorProps, registerFilterEditor } from './filterEditors'

const FALLBACK = [1920, 1080] as const
const WATCH_MS = 3000

const toneOf = (i: number, n: number): EditableRegion['tone'] => (i === 0 ? 'success' : i === n - 1 ? 'danger' : 'info')
const nameOf = (i: number, n: number): string => (i === 0 ? 'Start' : i === n - 1 ? 'End' : `Point ${String(i + 1)}`)

type MotionTrack = { rate: number; dx: number[]; dy: number[]; zoom: number[]; roll: number[] }

const nums = (v: unknown): number[] => (Array.isArray(v) ? (v as number[]) : [])

function readMotion(v: unknown): MotionTrack | null {
  const o = v as Partial<MotionTrack> | null | undefined
  if (!o || typeof o.rate !== 'number' || !Array.isArray(o.dx)) return null
  return { rate: o.rate, dx: o.dx, dy: nums(o.dy), zoom: nums(o.zoom), roll: nums(o.roll) }
}

function WatchPreview({
  path,
  size,
  aspect,
  interpolation,
  picture,
  t,
}: {
  path: readonly Waypoint[]
  size: readonly [number, number]
  aspect: number
  interpolation: string
  picture?: { src: string; width: number; height: number } | null
  t: number
}) {
  const box = sampleBox(path, t, size, aspect, interpolation)
  const scaleX = size[0] / Math.max(box.w, 1e-6)
  const scaleY = size[1] / Math.max(box.h, 1e-6)
  const tx = -(box.x / size[0]) * 100
  const ty = -(box.y / size[1]) * 100
  return (
    <figure
      aria-label="Camera path preview"
      className="relative w-full max-w-md overflow-hidden rounded-surface border bg-muted"
      style={{ aspectRatio: String(aspect) }}
    >
      {picture ? (
        <img
          src={picture.src}
          alt="Camera move preview"
          className="block size-full origin-top-left object-fill"
          style={{ transform: `scale(${String(scaleX)}, ${String(scaleY)}) translate(${String(tx)}%, ${String(ty)}%)` }}
        />
      ) : (
        <div className="grid size-full place-items-center type-body-sm text-muted-foreground">{Math.round(t * 100)}%</div>
      )}
    </figure>
  )
}

const sameNums = (a: readonly number[], b: readonly number[]): boolean => a.length === b.length && a.every((v, i) => v === b[i])

function sameTrack(a: MotionTrack, b: Record<string, unknown>): boolean {
  const parsed = readMotion(b)
  return (
    parsed !== null &&
    parsed.rate === a.rate &&
    sameNums(parsed.dx, a.dx) &&
    sameNums(parsed.dy, a.dy) &&
    sameNums(parsed.zoom, a.zoom) &&
    sameNums(parsed.roll, a.roll)
  )
}

function MotionPicker({
  projectId,
  motion,
  onChange,
  disabled,
}: {
  projectId: number
  motion: MotionTrack | null
  onChange: (patch: Record<string, unknown>) => void
  disabled?: boolean
}) {
  const queryClient = useQueryClient()
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange
  const load = useLoad({
    queryKey: keys.projectMotion(projectId),
    queryFn: () => api.get('/api/projects/{project_id}/motion', { path: { project_id: projectId } }),
  })
  const [pendingSourceId, setPendingSourceId] = useState<string | null>(null)
  useEffect(() => {
    if (motion) setPendingSourceId(null)
  }, [motion])
  const measure = useAsyncAction(async (sourceId: number) => {
    const res = await api.post('/api/sources/{source_id}/motion', {
      path: { source_id: sourceId },
      json: { start: 0, seconds: 30, highpass: 1 },
    })
    await queryClient.invalidateQueries({ queryKey: keys.projectMotion(projectId) })
    setPendingSourceId(null)
    onChangeRef.current({ motion: res.track })
  })

  return (
    <DataView
      state={load}
      isEmpty={list => list.length === 0}
      skeleton={<Skeleton className="h-10 w-full" />}
      empty={<EmptyState title="No video sources">Add a video tape to measure its camera motion.</EmptyState>}
    >
      {items => {
        const inferred = motion ? (items.find(x => x.motion && sameTrack(motion, x.motion.track))?.source_id ?? null) : null
        const value = pendingSourceId ?? (inferred !== null ? String(inferred) : motion ? '__custom__' : '')
        const selected = items.find(x => String(x.source_id) === value) ?? null
        return (
          <div className="grid gap-2">
            <Field label="Motion of a clip">
              <NativeSelect
                value={value}
                disabled={disabled}
                onChange={e => {
                  const val = e.target.value
                  if (!val) {
                    setPendingSourceId(null)
                    onChangeRef.current({ motion: null })
                    return
                  }
                  const found = items.find(x => String(x.source_id) === val)
                  if (found?.motion) {
                    setPendingSourceId(null)
                    onChangeRef.current({ motion: found.motion.track })
                  } else {
                    setPendingSourceId(val)
                    onChangeRef.current({ motion: null })
                  }
                }}
              >
                <option value="">None</option>
                {value === '__custom__' && (
                  <option value="__custom__" disabled>
                    Current clip motion
                  </option>
                )}
                {items.map(s => (
                  <option key={s.source_id} value={String(s.source_id)}>
                    {s.name} ({s.motion ? `${format.decimal(s.motion.seconds)} s` : 'not measured'})
                  </option>
                ))}
              </NativeSelect>
            </Field>
            {selected && !selected.measured && (
              <div>
                <AsyncButton
                  variant="outline"
                  disabled={disabled}
                  phase={measure.phase}
                  error={measure.error}
                  labels={{ idle: 'Measure motion', pending: 'Measuring…', done: 'Measured' }}
                  onPress={() => void measure.run(selected.source_id)}
                />
              </div>
            )}
            {motion && (
              <p className="type-caption text-muted-foreground">
                Clip motion active: {format.count(motion.dx.length, 'frame')} at {format.decimal(motion.rate)} fps.
              </p>
            )}
          </div>
        )
      }}
    </DataView>
  )
}

export function CameraEditor({ values, onChange, picture, disabled, projectId, outputAspect }: FilterEditorProps) {
  const path = useMemo(() => readWaypoints(values.waypoints), [values.waypoints])
  const motion = useMemo(() => readMotion(values.motion), [values.motion])
  const aspect = outputAspect ?? OUTPUT_ASPECT
  const size = picture ? ([picture.width, picture.height] as const) : FALLBACK
  const set = (next: readonly Waypoint[]) => onChange({ waypoints: next })
  const [watching, setWatching] = useState(false)
  const [playT, setPlayT] = useState(0)

  useEffect(() => {
    if (!watching || path.length < 2) return
    let raf = 0
    const start = performance.now()
    const tick = (now: number) => {
      setPlayT(((now - start) % WATCH_MS) / WATCH_MS)
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [watching, path.length])

  const regions: EditableRegion[] = path.map((w, i) => ({
    id: String(i),
    label: nameOf(i, path.length),
    tone: toneOf(i, path.length),
    ...boxOf(w, size, aspect),
  }))

  return (
    <section aria-label="Camera path" className="grid gap-3">
      {path.length === 0 ? (
        <EmptyState title="The camera is holding still">
          <p>Start with a slow push in, then move the windows on the picture to say where it goes.</p>
          <Button variant="outline" onPress={() => set(slowPush())} disabled={disabled}>
            Start a slow push in
          </Button>
        </EmptyState>
      ) : (
        <>
          <RegionEditor
            label="Camera path"
            size={size}
            regions={regions}
            aspect={aspect}
            fields={false}
            onChange={next =>
              set(
                next.map(r => waypointOf(r, path[Number(r.id)] as Waypoint, size, aspect)), // the windows are the path's, by position
              )
            }
            onDraw={rect => set([...path, waypointOf(rect, { t: newTime(path), ease: 'inout' }, size, aspect)].sort((a, b) => a.t - b.t))}
          >
            {picture ? (
              <img src={picture.src} alt="What the camera moves over" className="size-full object-cover" />
            ) : (
              <div className="grid size-full place-items-center bg-muted type-body-sm text-muted-foreground">
                No picture of this shot yet
              </div>
            )}
          </RegionEditor>
          {path.length >= 2 && (
            <div className="grid gap-2">
              <div>
                <Button variant="outline" onPress={() => setWatching(w => !w)} disabled={disabled}>
                  {watching ? 'Stop' : 'Watch'}
                </Button>
              </div>
              {watching && (
                <WatchPreview
                  path={path}
                  size={size}
                  aspect={aspect}
                  interpolation={typeof values.interpolation === 'string' ? values.interpolation : 'eased'}
                  picture={picture}
                  t={playT}
                />
              )}
            </div>
          )}
          <ul className="grid gap-2" aria-label="Waypoints">
            {path.map((w, i) => (
              <li key={`${String(i)}`} className="flex flex-wrap items-end gap-3">
                <span className="type-label w-16">{nameOf(i, path.length)}</span>
                <Field label={`Time of ${nameOf(i, path.length)} (% of the item)`}>
                  <NumberField
                    value={Math.round(w.t * 1000) / 10}
                    min={0}
                    max={100}
                    step={1}
                    disabled={disabled}
                    aria-label={`Time of ${nameOf(i, path.length)} (% of the item)`}
                    onChange={v => {
                      if (v !== null) set(retime(path, i, v / 100))
                    }}
                  />
                </Field>
                <Field label={`Ease into ${nameOf(i, path.length)}`}>
                  <NativeSelect
                    value={w.ease}
                    disabled={disabled || i === 0}
                    onChange={e => set(path.map((x, k) => (k === i ? { ...x, ease: e.target.value } : x)))}
                  >
                    {EASES.map(e => (
                      <option key={e} value={e}>
                        {e}
                      </option>
                    ))}
                  </NativeSelect>
                </Field>
                <Button
                  variant="outline"
                  disabled={disabled || path.length < 2}
                  onPress={() => set(path.filter((_, k) => k !== i))}
                  aria-label={`Remove ${nameOf(i, path.length)}`}
                >
                  Remove
                </Button>
              </li>
            ))}
          </ul>
        </>
      )}
      {projectId !== undefined && <MotionPicker projectId={projectId} motion={motion} onChange={onChange} disabled={disabled} />}
    </section>
  )
}

// A screen that owns an editor registers it where it is imported (filterEditors.ts); the picture is what it asks the panel for.
registerFilterEditor('camera', { Editor: CameraEditor, picture: true })
