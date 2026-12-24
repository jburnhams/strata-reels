// The hook for a filter kind that has settings no generic form can draw (the camera's waypoints, a region on the picture): a screen
// registers an editor for the kind, and the filter panel draws it in place of, or beside, the generic form. An editor is handed the
// filter, the kind's settings and the values now in force, and reports a change as `onChange(patch)`: the keys of `params` it
// sets, which the panel merges and saves as one `filter_set`. `replaces: true` hides the generic form (the editor draws every
// setting itself, so none is repeated); by default the form is drawn too, for the settings an editor does not cover.
import type { ComponentType } from 'react'
import type { DocFilter, Setting } from './filterDoc'

export type FilterEditorProps = {
  filter: DocFilter
  settings: readonly Setting[]
  /** The settings now in force: what the filter has set, over the kind's defaults. */
  values: Record<string, unknown>
  /** Set some of the filter's params; the rest stay as they are. */
  onChange: (patch: Record<string, unknown>) => void
  disabled?: boolean
  /** A picture of the shot under the filter (a keyframe and the tape's size), for an editor registered with `picture: true`; null while there is none. */
  picture?: { src: string; width: number; height: number } | null
  /** The project id, for editors that read project-level resources (e.g. measured motion tracks). */
  projectId?: number
  /** The timeline's output aspect ratio (width / height), e.g. 4/3 for SD tape or 16/9 for HD. */
  outputAspect?: number
}

export type FilterEditor = { Editor: ComponentType<FilterEditorProps>; replaces?: boolean; picture?: boolean }

const editors = new Map<string, FilterEditor>()

/** Register the editor for a filter kind (call it at module load, from the screen that owns the editor). */
export function registerFilterEditor(kind: string, editor: FilterEditor): void {
  editors.set(kind, editor)
}

export const filterEditorFor = (kind: string): FilterEditor | undefined => editors.get(kind)

/** For tests: take an editor away again. */
export function unregisterFilterEditor(kind: string): void {
  editors.delete(kind)
}
