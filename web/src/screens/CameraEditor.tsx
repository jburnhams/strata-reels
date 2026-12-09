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
import { useMemo } from 'react'
import { Button, type EditableRegion, EmptyState, Field, NativeSelect, NumberField, RegionEditor } from 'strata-react'
import { boxOf, EASES, newTime, readWaypoints, retime, slowPush, type Waypoint, waypointOf } from './cameraPath'
import { type FilterEditorProps, registerFilterEditor } from './filterEditors'

const FALLBACK = [1920, 1080] as const

const toneOf = (i: number, n: number): EditableRegion['tone'] => (i === 0 ? 'success' : i === n - 1 ? 'danger' : 'info')
const nameOf = (i: number, n: number): string => (i === 0 ? 'Start' : i === n - 1 ? 'End' : `Point ${String(i + 1)}`)

export function CameraEditor({ values, onChange, picture, disabled }: FilterEditorProps) {
  const path = useMemo(() => readWaypoints(values.waypoints), [values.waypoints])
  const size = picture ? ([picture.width, picture.height] as const) : FALLBACK
  const set = (next: readonly Waypoint[]) => onChange({ waypoints: next })
  const regions: EditableRegion[] = path.map((w, i) => ({
    id: String(i),
    label: nameOf(i, path.length),
    tone: toneOf(i, path.length),
    ...boxOf(w, size),
  }))

  if (path.length === 0)
    return (
      <EmptyState title="The camera is holding still">
        <p>Start with a slow push in, then move the windows on the picture to say where it goes.</p>
        <Button variant="outline" onPress={() => set(slowPush())} disabled={disabled}>
          Start a slow push in
        </Button>
      </EmptyState>
    )

  return (
    <section aria-label="Camera path" className="grid gap-3">
      <RegionEditor
        label="Camera path"
        size={size}
        regions={regions}
        aspect={16 / 9}
        fields={false}
        onChange={next =>
          set(
            next.map(r => waypointOf(r, path[Number(r.id)] as Waypoint, size)), // the windows are the path's, by position
          )
        }
        onDraw={rect => set([...path, waypointOf(rect, { t: newTime(path), ease: 'inout' }, size)].sort((a, b) => a.t - b.t))}
      >
        {picture ? (
          <img src={picture.src} alt="What the camera moves over" className="size-full object-cover" />
        ) : (
          <div className="grid size-full place-items-center bg-muted type-body-sm text-muted-foreground">No picture of this shot yet</div>
        )}
      </RegionEditor>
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
    </section>
  )
}

// A screen that owns an editor registers it where it is imported (filterEditors.ts); the picture is what it asks the panel for.
registerFilterEditor('camera', { Editor: CameraEditor, picture: true })
