// The Tracks tab's songs: "which songs play in this tape?" (src/app/songs.py). strata-models' `music-recognise` is asked
// about the music stem; each song comes back with the stretch of the tape it plays in, which seeks the tape's player.
// Asking is the person's: the clips go to an outside recognition service, so the button says so and nothing runs by
// itself. The poll follows the job like the stems' does.
import { useQueryClient } from '@tanstack/react-query'
import { AsyncButton, Button, DataView, format, Skeleton, TextLink, useAsyncAction, useLoad } from 'strata-react'
import { api, keys, type Songs } from '../api'

export function TapeSongs({ id, version, onSeek }: { id: number; version: string; onSeek: (t: number, play?: boolean) => void }) {
  const queryClient = useQueryClient()
  const load = useLoad({
    queryKey: keys.songs(id, version),
    queryFn: () => api.get('/api/sources/{source_id}/songs', { path: { source_id: id } }),
    refetchInterval: q => (q.state.data?.identifying ? 3000 : false),
  })
  const ask = useAsyncAction(async () => {
    queryClient.setQueryData(
      keys.songs(id, version),
      await api.post('/api/sources/{source_id}/songs/identify', { path: { source_id: id } }),
    )
  })
  return (
    <section aria-labelledby="songs-heading" className="grid gap-3 border-t border-border pt-6">
      <div className="grid gap-0.5">
        <h4 id="songs-heading" className="type-label">
          Songs in the music
        </h4>
        <p className="type-body-sm text-muted-foreground">
          Short clips of the music stem are sent to a song-recognition service, only when you ask.
        </p>
      </div>
      <DataView state={load} isEmpty={() => false} empty={null} skeleton={<Skeleton className="h-16 w-full" aria-hidden />}>
        {d => <SongList d={d} ask={ask} onSeek={onSeek} />}
      </DataView>
    </section>
  )
}

function SongList({ d, ask, onSeek }: { d: Songs; ask: ReturnType<typeof useAsyncAction>; onSeek: (t: number, play?: boolean) => void }) {
  const button = (label: string) => (
    <AsyncButton
      size="sm"
      variant="outline"
      // "Queued" is the answer to asking; once the songs are in, the button is ready to ask again
      phase={d.identifying ? 'pending' : d.ready && ask.phase === 'done' ? 'idle' : ask.phase}
      error={ask.error}
      labels={{ idle: label, pending: 'Listening for songs…', done: 'Queued' }}
      onClick={() => void ask.run()}
      className="justify-self-start"
    />
  )
  if (!d.ready) {
    return (
      <div className="grid gap-2 rounded-lg border border-border p-3">
        <p className="type-body-sm text-muted-foreground">Songs have not been looked for in this tape's music yet.</p>
        {button('Find songs')}
      </div>
    )
  }
  return (
    <div className="grid gap-3">
      {d.songs.length === 0 ? (
        <p className="type-body-sm text-muted-foreground">No songs were recognised in the music.</p>
      ) : (
        <ul className="grid gap-1.5">
          {d.songs.map(s => (
            <li
              key={`${s.start}-${s.title}`}
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border p-3"
            >
              <div className="grid gap-0.5">
                <span className="type-label">{s.title}</span>
                <span className="type-body-sm text-muted-foreground">
                  {s.artist} · {format.runningTime(s.start)} to {format.runningTime(s.end)}
                  {s.url && (
                    <>
                      {' · '}
                      <TextLink href={s.url}>Open</TextLink>
                    </>
                  )}
                </span>
              </div>
              <Button size="sm" variant="outline" onClick={() => onSeek(s.start, true)}>
                {`Play ${s.title} on the tape`}
              </Button>
            </li>
          ))}
        </ul>
      )}
      {button('Look again')}
    </div>
  )
}
