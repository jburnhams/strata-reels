// The Look tab's question: "How should this project's footage look when it is rendered?" The look is the project's
// (src/app/looks.py): one colour treatment laid over every reel it renders, never over what the analyses read, so
// changing it never re-runs a tape. The page shows the project's own footage as it is and as it would look, so the
// choice is made on the faces and rooms it will be used on rather than on a swatch.
//
// - the fix (src/app/colour.py: levels, white balance and saturation for each shot, from strata-models) is on by default and
//   comes before the look, as in the render; the switch shows it on the pictures before it is kept;
// - the pictures, the strength and the switch are a draft: they ask the server for a preview with `?look=&strength=`, and nothing
//   is kept until "Apply look" (useAsyncAction -> AsyncButton), so a person can try every look without changing a render;
// - the looks are a ChoiceGroup (one answer, each with its sentence), "No look" first; a look's licence is said where
//   it needs saying (built-in looks are made by the app and say nothing);
// - a render is made with the look it was queued with (its key includes it), so applying a look does not touch a
//   render in progress: the next render uses it.
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { AsyncButton, ChoiceGroup, DataView, EmptyState, Field, Slider, Switch, useAsyncAction, useLoad } from 'strata-react'
import { api, keys, type ProjectDetail } from '../api'

const NONE = ''

export function LookPanel({ project }: { project: ProjectDetail }) {
  const queryClient = useQueryClient()
  const looks = useLoad({ queryKey: keys.looks, queryFn: () => api.get('/api/looks') })
  const samples = useLoad({
    queryKey: keys.lookSamples(project.id),
    queryFn: () => api.get('/api/projects/{project_id}/look/samples', { path: { project_id: project.id } }),
  })
  const [chosen, setChosen] = useState<string>(project.look ?? NONE)
  const [strength, setStrength] = useState(project.look_strength)
  const [fix, setFix] = useState(project.neutralise)
  const changed = chosen !== (project.look ?? NONE) || (chosen !== NONE && strength !== project.look_strength) || fix !== project.neutralise

  const apply = useAsyncAction(async () => {
    await api.put('/api/projects/{project_id}/look', {
      path: { project_id: project.id },
      json: { look: chosen === NONE ? null : chosen, strength, neutralise: fix },
    })
    await queryClient.invalidateQueries({ queryKey: keys.project(project.id) })
    await queryClient.invalidateQueries({ queryKey: keys.projects })
  })

  return (
    <div className="grid gap-6 md:grid-cols-[minmax(0,18rem)_minmax(0,1fr)]">
      <div className="grid content-start gap-4">
        <DataView
          state={looks}
          isEmpty={() => false}
          skeleton={<div aria-busy="true" className="h-64" />}
          empty={<EmptyState title="No looks">The server offers no looks.</EmptyState>}
        >
          {list => (
            <ChoiceGroup
              legend="Look"
              name="look"
              value={chosen}
              onChange={setChosen}
              choices={[
                { value: NONE, label: 'No look', detail: 'The footage as it was shot, with only its colour made right.' },
                ...list.map(l => ({ value: l.id, label: l.name, detail: l.licence ? `${l.about} ${l.licence}.` : l.about })),
              ]}
            />
          )}
        </DataView>
        <Switch
          label="Fix each shot's colour first"
          detail="Brings back faded blacks and whites, a colour cast and lost colour, a little for each shot. Turn it off to see the footage as shot."
          on={fix}
          onChange={setFix}
        />
        <Field label="Strength">
          <Slider value={strength} onChange={setStrength} min={0} max={1} step={0.05} places={2} disabled={chosen === NONE} />
        </Field>
        <div>
          <AsyncButton
            variant="default"
            phase={apply.phase}
            error={apply.error}
            disabled={!changed}
            labels={{ idle: 'Apply look', pending: 'Applying…', done: 'Applied' }}
            onPress={() => void apply.run()}
          />
        </div>
      </div>
      <DataView
        state={samples}
        isEmpty={s => s.length === 0}
        skeleton={<div aria-busy="true" className="h-64" />}
        empty={<EmptyState title="Nothing to show it on">Add a tape on the Sources tab and its pictures will show here.</EmptyState>}
      >
        {list => (
          <ul className="grid gap-4 sm:grid-cols-2" aria-label="Sample pictures">
            {list.map(s => (
              <li key={s.n} className="grid gap-2">
                <img
                  src={api.url(
                    `/api/projects/${project.id}/look/samples/${s.n}?${new URLSearchParams({ ...(chosen === NONE ? {} : { look: chosen }), strength: String(strength), fix: String(fix) })}`,
                  )}
                  alt={`${s.source_name}, ${fix ? 'colour fixed' : 'as shot'}${chosen === NONE ? '' : ', with the look'}`}
                  className="w-full rounded-surface bg-muted"
                />
                <span className="type-caption text-muted-foreground">{s.source_name}</span>
              </li>
            ))}
          </ul>
        )}
      </DataView>
    </div>
  )
}
