import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Button, NativeSelect, useAsyncAction } from 'strata-react'
import { api, keys, type ProjectDetail } from '../api'

export const RESOLUTION_PRESETS = [
  { value: '', label: 'Match source' },
  { value: '480', label: '480p' },
  { value: '576', label: '576p' },
  { value: '720', label: '720p (HD)' },
  { value: '1080', label: '1080p (Full HD)' },
  { value: '1440', label: '1440p (QHD)' },
  { value: '2160', label: '2160p (4K)' },
  { value: 'custom', label: 'Custom…' },
] as const

const PRESET_VALUES = new Set<string>(RESOLUTION_PRESETS.filter(p => p.value !== 'custom').map(p => p.value))

export function ProjectResolutionSelect({ project }: { project: ProjectDetail }) {
  const queryClient = useQueryClient()
  const saved = project.output_height != null ? String(project.output_height) : ''
  const isSavedCustom = saved !== '' && !PRESET_VALUES.has(saved)
  const [editingCustom, setEditingCustom] = useState(isSavedCustom)
  const [customDraft, setCustomDraft] = useState(isSavedCustom ? saved : '1080')

  const save = useAsyncAction(async (output_height: number | null) => {
    const next = await api.put('/api/projects/{project_id}/resolution', {
      path: { project_id: project.id },
      json: { output_height },
    })
    queryClient.setQueryData(keys.project(project.id), next)
    await queryClient.invalidateQueries({ queryKey: ['sources'] })
  })

  const selectValue = editingCustom || isSavedCustom ? 'custom' : saved

  return (
    <div className="flex flex-wrap items-center gap-2">
      <div className="flex items-center gap-2 text-sm">
        <span className="text-muted-foreground">Resolution</span>
        <NativeSelect
          aria-label="Project output resolution"
          value={selectValue}
          disabled={save.phase === 'pending'}
          onChange={e => {
            const val = e.target.value
            if (val === 'custom') {
              setEditingCustom(true)
              return
            }
            setEditingCustom(false)
            void save.run(val === '' ? null : Number(val))
          }}
        >
          {RESOLUTION_PRESETS.map(p => (
            <option key={p.value} value={p.value}>
              {p.label}
            </option>
          ))}
        </NativeSelect>
      </div>
      {(editingCustom || isSavedCustom) && (
        <div className="flex items-center gap-1.5">
          <input
            type="number"
            aria-label="Custom vertical lines"
            value={customDraft}
            min={144}
            max={4320}
            step={2}
            onChange={e => setCustomDraft(e.target.value)}
            placeholder="Lines"
            className="h-8 w-20 rounded-control border border-border bg-background px-2 text-sm tabular-nums"
          />
          <Button
            size="sm"
            variant="outline"
            disabled={save.phase === 'pending' || customDraft.trim() === ''}
            onPress={() => void save.run(Number(customDraft.trim()))}
          >
            Apply
          </Button>
        </div>
      )}
      {save.error && <span className="text-xs text-destructive">{save.error}</span>}
    </div>
  )
}
