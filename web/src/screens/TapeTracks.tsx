// The tape page's Tracks tab. The one question: "What audio did the separation find in this part of the tape, and
// whose voice is each speaker track?" (src/app/stems.py). The soundtrack is split once for the whole tape into lossless
// stems; the Tracks tab picks a level of the hierarchy (the whole video, a chapter, a scene or a cut) and plays every
// stem through that stretch. Speaker stems are the anonymous voices the diarization found (S1, S2, ...); a voice is
// the same voice across the whole tape, so assigning it to a person here assigns it everywhere.
// - The player reads the whole stem file with strata-react's `window`, so no audio is cut or copied per level: the
//   same file plays `[start, end]`, and the seek bar shows only that stretch.
// - Only the voices with a turn inside the chosen stretch are listed, with the seconds they speak there. A chapter of
//   one scene does not offer the voices of another room.
// - A voice has its own player and its own waveform. A click on its waveform, or on one of its "Speaks at" turns, moves
//   that voice's player, never the tape's player above; the turns are a scrollable list beneath the waveform.
// - A person is picked from the people the face store knows (`GET /api/people`) and confirmed through
//   `POST /api/sources/{id}/stems/confirm`; the server records it as a tape override and enrolls the stem in the shared
//   voice store. Other models' suggestions and the person's speaker marks stay on the Speakers tab.
import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import {
  AsyncButton,
  Button,
  DataView,
  EmptyState,
  format,
  type MediaElementState,
  MediaPlayer,
  NativeSelect,
  Skeleton,
  Status,
  useAsyncAction,
  useLoad,
  Waveform,
  type WaveformSpan,
} from 'strata-react'
import { api, type Chapter, type Known, keys, type Scene, type Stems } from '../api'
import { followWhileStemsRunning } from './TapeSpeakers'

type Level = { key: string; group: string; label: string; start: number; end: number }

const chapterTitle = (c: Pick<Chapter, 'name' | 'title'>) => c.title ?? c.name?.title ?? null
const chapterLabel = (c: Pick<Chapter, 'index' | 'name' | 'title'>) =>
  `Chapter ${c.index + 1}${chapterTitle(c) ? `: ${chapterTitle(c)}` : ''}`
const sceneLabel = (s: Pick<Scene, 'index'>) => `Scene ${s.index + 1}`

/** Every level the tracks can be read at: the whole video, each chapter, each scene and each cut (shot). */
export function trackLevels(scenes: Scene[], chapters: Chapter[] | null, duration: number): Level[] {
  const levels: Level[] = [{ key: 'video', group: 'Video', label: 'Whole video', start: 0, end: duration }]
  for (const c of chapters ?? []) {
    levels.push({ key: `chapter:${c.index}`, group: 'Chapters', label: chapterLabel(c), start: c.start, end: c.end })
  }
  for (const s of scenes) {
    levels.push({ key: `scene:${s.index}`, group: 'Scenes', label: sceneLabel(s), start: s.start, end: s.end })
    for (const c of s.cuts) {
      levels.push({
        key: `cut:${c.shot}`,
        group: 'Cuts',
        label: `Cut ${c.shot + 1} (${sceneLabel(s).toLowerCase()})`,
        start: c.start,
        end: c.end,
      })
    }
  }
  return levels
}

/** A turn quieter than this share of its voice's loudest moment is breath or room noise, not speech to jump to. */
export const MIN_TURN_LEVEL = 0.2

/** The turns loud enough to show. A turn with no level (its voice could not be measured) is kept. */
export function loudTurns<T extends { level: number | null }>(turns: readonly T[]): T[] {
  return turns.filter(t => t.level === null || t.level >= MIN_TURN_LEVEL)
}

/** The seconds of `speaker`'s turns inside `[start, end]`. */
export function turnSeconds(
  turns: readonly { start: number; end: number; speaker: string }[],
  speaker: string,
  start: number,
  end: number,
): number {
  return turns.reduce((sum, t) => (t.speaker === speaker ? sum + Math.max(0, Math.min(end, t.end) - Math.max(start, t.start)) : sum), 0)
}

/** A voice the Tracks tab can show: its stem file, how long it speaks in the chosen level, and the person, if any. */
type VoiceTrack = { speaker: string; label: string; url: string; seconds: number; person: Stems['identities'][number] | null }

export function tracksInSpan(d: Stems, start: number, end: number): { stems: Stems['stems']; voices: VoiceTrack[]; whole: boolean } {
  const whole = start <= 0 && end >= (d.duration ?? Number.POSITIVE_INFINITY)
  const people = new Map(d.identities.map(i => [i.speaker, i]))
  const known = new Set(d.speaker_tracks.map(t => t.name.replace(/^speaker:/, '')))
  const voices = d.speaker_tracks
    .map(t => {
      const speaker = t.name.replace(/^speaker:/, '')
      const person = people.get(speaker) ?? null
      const seconds = d.turns.length ? turnSeconds(d.turns, speaker, start, end) : whole ? (d.duration ?? 0) : 0
      return { speaker, label: t.label, url: t.url, seconds, person }
    })
    .filter(v => known.has(v.speaker) && v.seconds > 0.05)
    .sort((a, b) => b.seconds - a.seconds)
  return { stems: d.stems, voices, whole }
}

export function TapeTracks({
  id,
  scenes,
  chapters,
  onSeek,
}: {
  id: number
  scenes: Scene[]
  chapters: Chapter[] | null
  /** The tape's own player: "Play this part on the tape" seeks it. The voices have their own players. */
  onSeek: (t: number, play?: boolean) => void
}) {
  const queryClient = useQueryClient()
  const update = (fresh: Stems) => queryClient.setQueryData(keys.stems(id), fresh)
  const load = useLoad({
    queryKey: keys.stems(id),
    queryFn: () => api.get('/api/sources/{source_id}/stems', { path: { source_id: id } }),
    refetchInterval: q => followWhileStemsRunning(q.state.data),
  })
  return (
    <DataView
      state={load}
      isEmpty={d => !d.has_audio}
      empty={<EmptyState title="This tape has no sound">There is nothing to separate into tracks.</EmptyState>}
      skeleton={
        <div className="grid gap-3" aria-hidden>
          <Skeleton className="h-9 w-1/2" />
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      }
    >
      {d => <TracksBody id={id} data={d} scenes={scenes} chapters={chapters} onFresh={update} onSeek={onSeek} />}
    </DataView>
  )
}

function TracksBody({
  id,
  data: d,
  scenes,
  chapters,
  onFresh,
  onSeek,
}: {
  id: number
  data: Stems
  scenes: Scene[]
  chapters: Chapter[] | null
  onFresh: (fresh: Stems) => void
  onSeek: (t: number, play?: boolean) => void
}) {
  const [params, setParams] = useSearchParams()
  const duration = d.duration ?? Math.max(0, ...scenes.map(s => s.end), ...(chapters ?? []).map(c => c.end))
  const levels = useMemo(() => trackLevels(scenes, chapters, duration), [scenes, chapters, duration])
  const chosen = levels.find(l => l.key === params.get('track')) ?? levels[0]
  const groups = [...new Set(levels.map(l => l.group))]
  // Quiet turns are left out everywhere: the voices' seconds, their waveform spans and the "Speaks at" list.
  const turns = useMemo(() => loudTurns(d.turns), [d.turns])
  const { stems, voices } = tracksInSpan({ ...d, turns }, chosen.start, chosen.end)
  const separate = useAsyncAction(async () => {
    onFresh(await api.post('/api/sources/{source_id}/stems/separate', { path: { source_id: id } }))
  })
  const extract = useAsyncAction(async () => {
    onFresh(
      await api.post('/api/sources/{source_id}/stems/speakers', {
        path: { source_id: id },
        json: { separate_overlaps: true },
      }),
    )
  })
  const playWindow = chosen.key === 'video' ? undefined : { start: chosen.start, end: chosen.end }
  const span = `${format.runningTime(chosen.start)} to ${format.runningTime(chosen.end)}`

  return (
    <div className="grid gap-6">
      <section aria-labelledby="tracks-heading" className="grid gap-3">
        <div className="grid gap-0.5">
          <h3 id="tracks-heading" className="type-heading">
            Audio tracks
          </h3>
          <p className="type-body-sm text-muted-foreground">
            {d.ready
              ? `Separated with ${d.model}; every track plays only the chosen part (${span}).`
              : 'Split the soundtrack once, then choose a chapter, scene or cut to hear its tracks.'}
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <div className="grid gap-1">
            <span className="type-label">Part of the tape</span>
            <NativeSelect
              aria-label="Part of the tape"
              value={chosen.key}
              onChange={e => {
                const next = new URLSearchParams(params)
                next.set('track', e.target.value)
                setParams(next, { replace: true })
              }}
              className="min-w-64"
            >
              {groups.map(group => (
                <optgroup key={group} label={group}>
                  {levels
                    .filter(l => l.group === group)
                    .map(l => (
                      <option key={l.key} value={l.key}>
                        {l.label}
                      </option>
                    ))}
                </optgroup>
              ))}
            </NativeSelect>
          </div>
          <Button size="sm" variant="outline" onClick={() => onSeek(chosen.start, true)}>
            Play this part on the tape
          </Button>
        </div>
        {!d.ready && (
          <div className="grid gap-2 rounded-lg border border-border p-3">
            <p className="type-body-sm text-muted-foreground">
              The soundtrack has not been split into speech, music and sound effects yet.
            </p>
            <AsyncButton
              size="sm"
              phase={d.separating ? 'pending' : separate.phase}
              error={separate.error}
              labels={{ idle: 'Split audio into stems', pending: 'Splitting stems…', done: 'Queued' }}
              onClick={() => void separate.run()}
              className="justify-self-start"
            />
          </div>
        )}
      </section>

      {d.ready && (
        <>
          <section aria-labelledby="stems-heading" className="grid gap-3">
            <h4 id="stems-heading" className="type-label">
              Separated stems
            </h4>
            <div className="grid gap-3 sm:grid-cols-2">
              {stems.map(stem => (
                <div key={stem.name} className="grid gap-1.5 rounded-lg border border-border p-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="type-label">{stem.label}</span>
                    {stem.level_db !== null && (
                      <span className="type-body-sm tabular-nums text-muted-foreground">{stem.level_db.toFixed(1)} dB</span>
                    )}
                  </div>
                  <StemTrack
                    key={`${stem.url}-${chosen.key}`}
                    id={id}
                    stem={stem}
                    playLabel={`Play ${stem.label} in ${chosen.label.toLowerCase()}`}
                    playWindow={playWindow}
                  />
                </div>
              ))}
            </div>
          </section>

          <section aria-labelledby="voices-heading" className="grid gap-3 border-t border-border pt-6">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="grid gap-0.5">
                <h4 id="voices-heading" className="type-label">
                  Voices in {chosen.label.toLowerCase()}
                </h4>
                <p className="type-body-sm text-muted-foreground">
                  {d.speakers_ready
                    ? 'A voice is the same voice across the tape: assigning it here assigns it everywhere.'
                    : 'Extract the speaker stems to hear each voice alone and assign it to a person.'}
                </p>
              </div>
              {!d.speakers_ready && d.has_turns && (
                <AsyncButton
                  size="sm"
                  variant="outline"
                  phase={d.extracting_speakers ? 'pending' : extract.phase}
                  error={extract.error}
                  labels={{ idle: 'Extract speaker stems', pending: 'Extracting speakers…', done: 'Queued' }}
                  onClick={() => void extract.run()}
                />
              )}
            </div>
            {!d.speakers_ready && !d.has_turns && (
              <p className="type-body-sm text-muted-foreground">
                There are no speaker turns yet. Diarize the tape, or mark who speaks when, on the Speakers tab first.
              </p>
            )}
            {d.speakers_ready && d.turns_stale && (
              <Status tone="warning">
                The speaker marks changed after these stems were built. Rebuild them on the Speakers tab to assign the new voices here.
              </Status>
            )}
            {d.speakers_ready && voices.length === 0 && (
              <p className="type-body-sm text-muted-foreground">No speaker tracks in this part of the tape.</p>
            )}
            <div className="grid gap-3 sm:grid-cols-2">
              {voices.map(voice => (
                <Voice
                  // Keyed by the part too: a voice's own player and its jump out of the part start afresh at each part.
                  key={`${voice.speaker}:${chosen.key}`}
                  id={id}
                  voice={voice}
                  chosen={chosen}
                  speakerStemsKey={d.speaker_stems_key}
                  playWindow={playWindow}
                  turns={turns}
                  onFresh={onFresh}
                />
              ))}
            </div>
          </section>
        </>
      )}
    </div>
  )
}

function Voice({
  id,
  voice,
  chosen,
  speakerStemsKey,
  playWindow,
  turns,
  onFresh,
}: {
  id: number
  voice: VoiceTrack
  chosen: Level
  speakerStemsKey: string | null
  playWindow: { start: number; end: number } | undefined
  turns: Stems['turns']
  onFresh: (fresh: Stems) => void
}) {
  const people = useLoad({ queryKey: keys.known, queryFn: () => api.get('/api/people') })
  // Where this voice speaks across the whole tape: the spans of its waveform, and the list of its turns beneath.
  const own = useMemo(() => turns.filter(t => t.speaker === voice.speaker), [turns, voice.speaker])
  const spans = useMemo<WaveformSpan[]>(
    () => own.map(t => ({ from: t.start, to: t.end, label: `Speaks at ${format.runningTime(t.start)}`, tone: 'info' })),
    [own],
  )
  // This voice's own player: its playhead, and the seek a click or a turn makes. It is not the tape's player.
  const audio = useRef<MediaElementState | null>(null)
  const [at, setAt] = useState(0)
  // The window is the chosen part, and a window sends playback back to its start when it is played from outside it. A
  // jump out of the part therefore lifts the window for this voice (`roam`) and seeks once that has rendered.
  const [roam, setRoam] = useState(false)
  const pending = useRef<{ t: number; play: boolean } | null>(null)
  const seekAudio = (t: number, play: boolean) => {
    setAt(t)
    audio.current?.seek(t)
    if (play) void audio.current?.play()
  }
  const jump = (t: number, play: boolean) => {
    // Once the window is lifted for this voice (`roam`), every jump is a plain seek.
    if (roam || !playWindow || (t >= playWindow.start && t <= playWindow.end)) return seekAudio(t, play)
    pending.current = { t, play }
    setAt(t)
    setRoam(true)
  }
  useEffect(() => {
    const p = pending.current
    if (!roam || !p) return
    pending.current = null
    seekAudio(p.t, p.play)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [roam])
  const assign = useAsyncAction(async (person: Known) => {
    onFresh(
      await api.post('/api/sources/{source_id}/stems/confirm', {
        path: { source_id: id },
        json: {
          speaker_label: voice.speaker,
          identity_id: person.id,
          name: person.name,
          speaker_stems_key: speakerStemsKey,
        },
      }),
    )
  })
  const name = voice.person?.name ?? null
  const label = name ? `${name} (${voice.speaker})` : voice.speaker
  return (
    <div className="grid gap-2 rounded-lg border border-border p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="type-label">{label}</span>
        <span className="type-body-sm tabular-nums text-muted-foreground">
          {format.runningTime(voice.seconds)} in {chosen.label.toLowerCase()}
        </span>
      </div>
      <VoiceWaveform
        id={id}
        speaker={voice.speaker}
        version={speakerStemsKey}
        label={label}
        spans={spans}
        time={at}
        onSeek={t => jump(t, false)}
      />
      {own.length > 0 && (
        <ul aria-label={`Where ${voice.speaker} speaks`} className="grid max-h-40 gap-1 overflow-y-auto overscroll-contain pr-1">
          {own.map(t => (
            <li key={`${t.start}-${t.end}`}>
              <Button size="sm" variant="ghost" className="w-full justify-start tabular-nums" onClick={() => jump(t.start, true)}>
                {`Speaks at ${format.runningTime(t.start)} to ${format.runningTime(t.end)}`}
              </Button>
            </li>
          ))}
        </ul>
      )}
      <MediaPlayer
        key={`${voice.url}-${chosen.key}`}
        label={`Play ${label} in ${chosen.label.toLowerCase()}`}
        kind="audio"
        src={api.url(voice.url)}
        window={roam ? undefined : playWindow}
        mediaRef={audio}
        // While a part window applies, the player reports time from the part's start; the playhead is whole-tape time.
        onTimeChange={t => setAt(Math.floor(((roam || !playWindow ? 0 : playWindow.start) + t) * 4) / 4)}
      />
      {voice.person && <Status tone="info">{`Assigned to ${name ?? `person #${voice.person.identity_id}`}`}</Status>}
      {people.status === 'ready' ? (
        <NativeSelect
          aria-label={`Person for ${voice.speaker}`}
          value={voice.person?.identity_id ?? ''}
          disabled={assign.phase === 'pending'}
          onChange={e => {
            const person = people.data.find(p => String(p.id) === e.target.value)
            if (person) void assign.run(person)
          }}
        >
          <option value="">Assign {voice.speaker} to a person…</option>
          {people.data.map(p => (
            <option key={p.id} value={p.id}>
              {p.name ?? `Person #${p.id}`}
            </option>
          ))}
        </NativeSelect>
      ) : people.status === 'error' ? (
        <p role="alert" className="type-body-sm text-destructive">
          {people.message}
        </p>
      ) : (
        <Skeleton className="h-9 w-full" />
      )}
      {assign.error && (
        <p role="alert" className="type-body-sm text-destructive">
          {assign.error}
        </p>
      )}
    </div>
  )
}

/** One separated stem's player, with its sound over the whole tape beneath it: the waveform's playhead is this player's
 *  time, and a click on the waveform seeks this player only. */
function StemTrack({
  id,
  stem,
  playLabel,
  playWindow,
}: {
  id: number
  stem: Stems['stems'][number]
  playLabel: string
  playWindow: { start: number; end: number } | undefined
}) {
  const player = useRef<MediaElementState | null>(null)
  const [at, setAt] = useState(0)
  // A window sends playback back to its start when it is played from outside it, so a waveform jump out of the part
  // lifts the window first and seeks once that has rendered (the same rule as a voice's player).
  const [roam, setRoam] = useState(false)
  const pending = useRef<number | null>(null)
  const windowStart = roam || !playWindow ? 0 : playWindow.start
  const seekStem = (t: number) => {
    if (!roam && playWindow && (t < playWindow.start || t > playWindow.end)) {
      pending.current = t
      setAt(t)
      setRoam(true)
      return
    }
    player.current?.seek(t)
  }
  useEffect(() => {
    if (!roam || pending.current === null) return
    player.current?.seek(pending.current)
    pending.current = null
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [roam])
  return (
    <div className="grid gap-2">
      <MediaPlayer
        label={playLabel}
        kind="audio"
        src={api.url(stem.url)}
        window={roam ? undefined : playWindow}
        mediaRef={player}
        onTimeChange={t => setAt(Math.floor((windowStart + t) * 4) / 4)}
      />
      <SoundWaveform id={id} stem={stem.name} version={stem.url} label={stem.label} spans={[]} time={at} onSeek={seekStem} />
    </div>
  )
}

/** One voice's sound over the whole tape, drawn from the server's peaks of its stem, with its speaking as spans and the
 *  voice's playhead; a click seeks the voice's player. */
function VoiceWaveform({
  id,
  speaker,
  version,
  label,
  spans,
  time,
  onSeek,
}: {
  id: number
  speaker: string
  version: string | null
  label: string
  spans: WaveformSpan[]
  time: number
  onSeek: (t: number, play?: boolean) => void
}) {
  return <SoundWaveform id={id} stem={`speaker:${speaker}`} version={version} label={label} spans={spans} time={time} onSeek={onSeek} />
}

/** A stem's sound over the whole tape, drawn from the server's peaks of that stem (`stem` is its key: `speech`,
 *  `speaker:S1`, ...). Peaks are read once per stem (the server caches the decode). */
function SoundWaveform({
  id,
  stem,
  version,
  label,
  spans,
  time,
  onSeek,
}: {
  id: number
  stem: string
  version: string | null
  label: string
  spans: WaveformSpan[]
  time: number
  onSeek: (t: number, play?: boolean) => void
}) {
  const load = useLoad({
    queryKey: keys.stemPeaks(id, stem, version),
    queryFn: () => api.get('/api/sources/{source_id}/stems/peaks/{stem_key}', { path: { source_id: id, stem_key: stem } }),
  })
  return (
    <DataView
      state={load}
      isEmpty={p => p.max.length === 0}
      skeleton={<Skeleton className="h-(--control-h) w-full" />}
      empty={<p className="type-body-sm text-muted-foreground">This voice has no sound to draw.</p>}
    >
      {p => (
        <Waveform
          label={`Sound of ${label} over the tape`}
          peaks={{ min: p.min, max: p.max }}
          duration={p.seconds}
          time={time}
          onSeek={onSeek}
          spans={spans}
          normalise
          // The spans' own legend is a list of every turn, not scrollable; the turns are listed beneath the waveform instead.
          className="[&>ul]:hidden"
        />
      )}
    </DataView>
  )
}
