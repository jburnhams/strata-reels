import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Button, NativeSelect, useAsyncAction } from 'strata-react'
import { api, keys, type ProjectDetail } from '../api'

export const ASPECT_PRESETS = [
  { value: '', label: 'Match source' },
  { value: '16:9', label: '16:9 (Widescreen)' },
  { value: '9:16', label: '9:16 (Vertical)' },
  { value: '4:3', label: '4:3 (Classic TV)' },
  { value: '1:1', label: '1:1 (Square)' },
  { value: '4:5', label: '4:5 (Portrait)' },
  { value: '21:9', label: '21:9 (Cinema)' },
  { value: '3:2', label: '3:2 (Photo)' },
  { value: 'custom', label: 'Custom…' },
] as const

const PRESET_VALUES = new Set<string>(ASPECT_PRESETS.filter(p => p.value !== 'custom').map(p => p.value))

/** Parse `"W:H"` into numeric `W / H`, or `undefined` when unset/invalid. */
export function parseAspectRatio(value: string | null | undefined): number | undefined {
  if (!value) return undefined
  const parts = value.split(':')
  if (parts.length !== 2) return undefined
  const w = Number(parts[0])
  const h = Number(parts[1])
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return undefined
  return w / h
}

export function ProjectAspectSelect({ project }: { project: ProjectDetail }) {
  const queryClient = useQueryClient()
  const saved = project.aspect_ratio ?? ''
  const isSavedCustom = saved !== '' && !PRESET_VALUES.has(saved)
  const [editingCustom, setEditingCustom] = useState(isSavedCustom)
  const [customDraft, setCustomDraft] = useState(isSavedCustom ? saved : '5:4')

  const save = useAsyncAction(async (aspect_ratio: string | null) => {
    const next = await api.put('/api/projects/{project_id}/aspect', {
      path: { project_id: project.id },
      json: { aspect_ratio },
    })
    queryClient.setQueryData(keys.project(project.id), next)
    await queryClient.invalidateQueries({ queryKey: ['timeline-visionmixer', project.id] })
  })

  const selectValue = editingCustom || isSavedCustom ? 'custom' : saved

  return (
    <div className="flex flex-wrap items-center gap-2">
      <div className="flex items-center gap-2 text-sm">
        <span className="text-muted-foreground">Aspect</span>
        <NativeSelect
          aria-label="Project aspect ratio"
          value={selectValue}
          disabled={save.phase === 'pending'}
          onChange={e => {
            const val = e.target.value
            if (val === 'custom') {
              setEditingCustom(true)
              return
            }
            setEditingCustom(false)
            void save.run(val === '' ? null : val)
          }}
        >
          {ASPECT_PRESETS.map(p => (
            <option key={p.value} value={p.value}>
              {p.label}
            </option>
          ))}
        </NativeSelect>
      </div>
      {(editingCustom || isSavedCustom) && (
        <div className="flex items-center gap-1.5">
          <input
            type="text"
            aria-label="Custom aspect ratio"
            value={customDraft}
            onChange={e => setCustomDraft(e.target.value)}
            placeholder="W:H"
            className="h-8 w-20 rounded-control border border-border bg-background px-2 text-sm"
          />
          <Button
            size="sm"
            variant="outline"
            disabled={save.phase === 'pending' || customDraft.trim() === ''}
            onPress={() => void save.run(customDraft.trim())}
          >
            Apply
          </Button>
        </div>
      )}
      {save.error && <span className="text-xs text-destructive">{save.error}</span>}
    </div>
  )
}
