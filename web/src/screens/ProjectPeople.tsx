// The one question: "Who is in this project, and on which tapes?" Read from each tape's own answers when the tab opens
// (src/app/people.py `project_people`): a name is the face store's one identity wherever it was given, so the same person
// on three tapes is one row with three tapes under it. Naming and splitting stay on each tape's People tab, which is where
// the faces are shown at their size; this tab only adds up, and says which tapes it could not count yet.
import { DataView, EmptyState, format, Skeleton, TextLink, Thumbnail, useLoad } from 'strata-react'
import { api, type ProjectPeople as Found, keys, type ProjectDetail } from '../api'
import { personName } from './TapePeople'

/** "3 people named across 2 tapes; 1 tape is not ready: bare.mkv." */
export function describeProjectPeople(found: Found): string {
  const named = found.people.length ? `${format.count(found.people.length, 'person', 'people')} named` : 'Nobody is named yet'
  const waiting = found.waiting.length
    ? `; ${format.count(found.waiting.length, 'tape')} not counted yet (${found.waiting.join(', ')})`
    : ''
  return `${named}${waiting}.`
}

/** "once", or "4 times": how often someone is seen on a tape or in all of them. */
export const seen = (tracks: number) => (tracks === 1 ? 'once' : `${tracks} times`)

export function ProjectPeople({ project }: { project: ProjectDetail }) {
  const load = useLoad({
    queryKey: keys.projectPeople(project.id),
    queryFn: () => api.get('/api/projects/{project_id}/people', { path: { project_id: project.id } }),
  })
  return (
    <div className="grid gap-4">
      {load.status === 'ready' && <p className="type-body">{describeProjectPeople(load.data)}</p>}
      <DataView
        state={load}
        isEmpty={found => found.people.length === 0}
        skeleton={<Skeleton className="h-24 w-full" />}
        empty={
          <EmptyState title="Nobody is named yet">
            Name the faces on a tape's People tab; each person then shows here with every tape they are on.
          </EmptyState>
        }
      >
        {found => (
          <ul aria-label="People in this project" className="grid gap-4">
            {found.people.map(p => (
              <li key={p.id} className="flex items-start gap-3">
                <Thumbnail src={p.crop === null ? null : api.url(p.crop)} alt="" className="w-12 rounded-pill" missing="No picture" />
                <div className="min-w-0">
                  <p className="type-body">{personName(p)}</p>
                  <p className="type-body-sm tabular-nums text-muted-foreground">
                    {format.runningTime(p.seconds)} on screen, seen {seen(p.tracks)}
                  </p>
                  <ul aria-label={`Tapes with ${personName(p)}`} className="mt-1 grid gap-0.5">
                    {p.tapes.map(t => (
                      <li key={t.source_id} className="type-body-sm">
                        <TextLink to={`/projects/${project.id}/sources/${t.source_id}?view=people`}>{t.source_name}</TextLink>{' '}
                        <span className="tabular-nums text-muted-foreground">
                          {format.runningTime(t.seconds)}, {seen(t.tracks)}
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              </li>
            ))}
          </ul>
        )}
      </DataView>
    </div>
  )
}
