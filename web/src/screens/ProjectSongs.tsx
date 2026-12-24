// The one question: "Which songs play in this project, and where?" Read from each tape's own recognised songs when the tab
// opens (src/app/songs.py `project_songs`): one song is one row however many tapes it plays on, with each stretch linked
// to the tape's Tracks tab to hear it. This tab never asks the recognition service: that sends clips of a tape's sound
// out of the machine and AudD bills each query, so it stays a request on each tape; tapes not asked yet are named here.
import { DataView, EmptyState, format, Skeleton, TextLink, useLoad } from 'strata-react'
import { api, type ProjectSongs as Found, keys, type ProjectDetail } from '../api'

/** "3 songs; 2 tapes not asked yet (a.mkv, b.mkv), 1 with no music split out (c.mkv)." */
export function describeProjectSongs(found: Found): string {
  const songs = found.songs.length ? format.count(found.songs.length, 'song') : 'No songs found'
  const asked = found.not_asked.length
    ? `${format.count(found.not_asked.length, 'tape')} not asked yet (${found.not_asked.join(', ')})`
    : ''
  const split = found.no_music.length
    ? `${format.count(found.no_music.length, 'tape')} with no music split out (${found.no_music.join(', ')})`
    : ''
  const rest = [asked, split].filter(Boolean).join(', ')
  return `${songs}${rest ? `; ${rest}` : ''}.`
}

export function ProjectSongs({ project }: { project: ProjectDetail }) {
  const load = useLoad({
    queryKey: keys.projectSongs(project.id),
    queryFn: () => api.get('/api/projects/{project_id}/songs', { path: { project_id: project.id } }),
  })
  return (
    <div className="grid gap-4">
      {load.status === 'ready' && <p className="type-body">{describeProjectSongs(load.data)}</p>}
      <DataView
        state={load}
        isEmpty={found => found.songs.length === 0}
        skeleton={<Skeleton className="h-24 w-full" />}
        empty={
          <EmptyState title="No songs found yet">
            Split a tape's soundtrack, then ask for its songs on that tape's Tracks tab; each song then shows here with every tape it plays
            on.
          </EmptyState>
        }
      >
        {found => (
          <ul aria-label="Songs in this project" className="grid gap-4">
            {found.songs.map(s => (
              <li key={JSON.stringify([s.title, s.artist])} className="min-w-0">
                <p className="type-body">
                  {s.url ? <TextLink href={s.url}>{s.title}</TextLink> : s.title} <span className="text-muted-foreground">{s.artist}</span>
                </p>
                <p className="type-body-sm tabular-nums text-muted-foreground">{format.runningTime(s.seconds)} in all</p>
                <ul aria-label={`Where ${s.title} plays`} className="mt-1 grid gap-0.5">
                  {s.plays.map(p => (
                    <li key={`${p.source_id}|${p.start}`} className="type-body-sm">
                      <TextLink to={`/projects/${project.id}/sources/${p.source_id}?view=tracks`}>{p.source_name}</TextLink>{' '}
                      <span className="tabular-nums text-muted-foreground">
                        {format.runningTime(p.start)} to {format.runningTime(p.end)}
                      </span>
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ul>
        )}
      </DataView>
    </div>
  )
}
