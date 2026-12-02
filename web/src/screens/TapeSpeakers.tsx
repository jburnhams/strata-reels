// The tape page's Speakers tab. The one question: "Who speaks when on this tape, and which model hears it best?"
// (src/app/speakers.py). strata-models' diarization models answer who speaks when; on a VHS tape (hiss, a room, children
// talking over each other) they disagree, and only a person listening with the picture in front of them can say which is
// right. What the person marks is the answer the models are scored against, and what strata-models' eval is built from.
// - The person's marks are strata-react's `SpeakerTimeline` under the page's player: a lane per voice, the models'
//   answers read-only beneath, named blind (A, B, C) so the person does not lean towards a model they expect to win.
//   Before anything is saved the marks are a draft from the pipeline's own answer; "Start from B" swaps the draft.
// - Every edit is a named step in `useHistory` (Undo says "Undo split Mum at 0:12") and saved by `useAutoSave` as the
//   tape's speaker marks (an override, superseding the last), so nothing runs again: the scores are worked out on read.
// - The checked stretch is the part the person has been through: only it is scored, and only it goes into the label
//   track. It is set from the playhead ("Checked from here", "Checked to here"), as the person works along the tape.
// - The scores are the diarization error rate and its three parts per answer, against the marks over the checked
//   stretch; "Show the models" reveals which answer is which once the person has judged. Each answer's voices can be
//   heard alone (strata-models' tracks: the tape's sound silenced outside that voice's turns).
// - One filled button: asking the models while some have not answered (the scores mean little before), then the label
//   track once marks are saved (what the work is for).
// - "Ask the other models" queues the `speakers` job for the candidates that have not answered; the tab reads again
//   while it runs. The label track downloads as Audacity's, for strata-models' eval or a check by ear there.
import { keepPreviousData, useQueryClient } from '@tanstack/react-query'
import { Download } from 'lucide-react'
import { useCallback, useMemo, useRef, useState } from 'react'
import {
  AsyncButton,
  Button,
  ButtonLink,
  DataTable,
  DataView,
  EmptyState,
  format,
  MediaPlayer,
  NativeSelect,
  SaveStatus,
  Skeleton,
  type SpeakerReference,
  SpeakerTimeline,
  type SpeakerTurn,
  Switch,
  type TurnEdit,
  useAsyncAction,
  useAutoSave,
  useCommands,
  useHistory,
  useLeaveGuard,
  useLoad,
} from 'strata-react'
import { type Answer, api, type IdentifyResult, keys, type Speakers, type Stems, type VoiceSuggestion } from '../api'

/** How often the tab reads again while models are being asked. */
const FOLLOW = 5000
/** Pixels per second on the timeline at first: a few seconds of talk across a column. */
const ZOOM = 24

/** The person's document: the turns, the answer they started from, and the stretch they have been through. */
type Marks = { turns: SpeakerTurn[]; drafted: string | null; checked: [number, number] | null }

const sameMarks = (a: Marks, b: Marks) => JSON.stringify(a) === JSON.stringify(b)

/** The tab's finding: how far the marks go, and which answer is closest to them. */
export function describeSpeakers(d: Speakers): string {
  if (d.waiting) return `${d.waiting[0]?.toUpperCase()}${d.waiting.slice(1)}.`
  const voices = new Set(d.marks.filter(t => t.speaker !== '?').map(t => t.speaker)).size
  const parts = [
    d.saved
      ? `${format.count(voices, 'voice')} marked${d.checked ? `, checked from ${format.runningTime(d.checked[0])} to ${format.runningTime(d.checked[1])}` : ''}`
      : `A draft from answer ${d.drafted_from}, not checked yet`,
  ]
  const scored = d.answers.flatMap(a => (a.der === null ? [] : [{ ...a, der: a.der }])).sort((a, b) => a.der - b.der)
  const best = scored[0]
  if (best) parts.push(`answer ${best.id}${best.model ? ` (${best.model})` : ''} is closest, ${format.share(best.der)} wrong`)
  if (d.comparing) parts.push(`${format.count(d.comparing, 'model')} still listening`)
  return `${parts.join('; ')}.`
}

/** "A: 3 voices" or, revealed, "A: nemotron-3-diarization, 3 voices". */
export const answerName = (a: Pick<Answer, 'id' | 'model' | 'voices'>) =>
  `${a.id}: ${a.model ? `${a.model}, ` : ''}${format.count(a.voices, 'voice')}`

/** Read again every few seconds while models are still being asked, and not otherwise. */
export const followWhileComparing = (d: Pick<Speakers, 'comparing'> | undefined) => (d?.comparing ? FOLLOW : false)

/** Read again every few seconds while audio or speaker stems are being separated. */
export const followWhileStemsRunning = (d: Pick<Stems, 'separating' | 'extracting_speakers'> | undefined) =>
  d?.separating || d?.extracting_speakers ? FOLLOW : false

const toTurns = (d: Pick<Speakers, 'marks'>): SpeakerTurn[] => d.marks.map(t => ({ ...t }))

export function TapeSpeakers({
  id,
  time,
  onSeek,
}: {
  id: number
  /** The page player's time: splits and the checked stretch are made here. */
  time: number
  onSeek: (t: number, play?: boolean) => void
}) {
  const [reveal, setReveal] = useState(false)
  const key = [...keys.speakers(id), reveal]
  // A save or a compare answers the tab as it is now: written into the read, so its `comparing` starts the reads again
  // while models are asked, and the scores show without another request.
  const queryClient = useQueryClient()
  const shown = useCallback((fresh: Speakers) => queryClient.setQueryData([...keys.speakers(id), reveal], fresh), [queryClient, id, reveal])
  const load = useLoad({
    queryKey: key,
    queryFn: () => api.get('/api/sources/{source_id}/speakers', { path: { source_id: id }, query: { reveal } }),
    refetchInterval: q => followWhileComparing(q.state.data),
    // Revealing the names is another read; the editor stays as it is (and keeps its unsaved steps) while it comes.
    placeholderData: keepPreviousData,
  })
  return (
    <DataView
      state={load}
      isEmpty={d => d.answers.length === 0 && !d.saved}
      skeleton={
        <div className="grid gap-4" aria-hidden>
          <Skeleton className="h-5 w-2/3" />
          <Skeleton className="h-48 w-full" />
          <Skeleton className="h-32 w-full" />
        </div>
      }
      empty={
        <EmptyState title="Nobody heard yet">
          The voices are told apart by the analysis step "Tell the voices apart", and the marks start from its answer. A tape with no sound
          has none to tell apart.
        </EmptyState>
      }
    >
      {d => <SpeakersEditor id={id} data={d} reveal={reveal} onReveal={setReveal} onFresh={shown} time={time} onSeek={onSeek} />}
    </DataView>
  )
}

function SpeakersEditor({
  id,
  data,
  reveal,
  onReveal,
  onFresh,
  time,
  onSeek,
}: {
  id: number
  data: Speakers
  reveal: boolean
  onReveal: (on: boolean) => void
  onFresh: (fresh: Speakers) => void
  time: number
  onSeek: (t: number, play?: boolean) => void
}) {
  // The marks are the person's from here on: the server's copy is read once, and every later read only brings scores.
  const [marks, setMarks] = useState<Marks>(() => ({ turns: toTurns(data), drafted: data.drafted_from, checked: data.checked }))
  const scores = data
  const history = useHistory()
  // The marks as of the last step, so a step and its undo are worked out when it is taken (two keys pressed before React
  // renders still make two steps, each undoing to the one before).
  const current = useRef(marks)
  const show = useCallback((m: Marks) => {
    current.current = m
    setMarks(m)
  }, [])
  const change = useCallback(
    (step: string, next: (m: Marks) => Marks) => {
      const before = current.current
      const after = next(before)
      show(after)
      history.push({ label: step, undo: () => show(before), redo: () => show(after) })
    },
    [history, show],
  )
  useCommands(history.commands)
  const save = useAutoSave({
    value: marks,
    equals: sameMarks,
    save: m =>
      api
        .put('/api/sources/{source_id}/speakers/marks', {
          path: { source_id: id },
          query: { reveal },
          json: {
            turns: m.turns.map((t): [number, number, string] => [t.start, t.end, t.speaker]),
            drafted_from: m.drafted,
            checked: m.checked,
          },
        })
        .then(onFresh),
  })
  useLeaveGuard(save.state.status !== 'saved')
  const onChange = useCallback((edit: NonNullable<TurnEdit>) => change(edit.step, m => ({ ...m, turns: edit.turns })), [change])
  const references = useMemo<SpeakerReference[]>(
    () => scores.answers.map(a => ({ id: a.id, label: a.model ? `${a.id}: ${a.model}` : `Answer ${a.id}`, turns: a.turns })),
    [scores.answers],
  )
  const [zoom, setZoom] = useState(ZOOM)
  const duration = data.duration ?? Math.max(0, ...marks.turns.map(t => t.end), ...scores.answers.flatMap(a => a.turns.map(t => t.end)))
  const compare = useAsyncAction(() =>
    api.post('/api/sources/{source_id}/speakers/compare', { path: { source_id: id }, query: { reveal } }).then(onFresh),
  )
  // The checked stretch grows from the playhead: its start or end moves there, and one that would end before it starts
  // is refused (the button is off), so a stretch always has a length.
  const checked = marks.checked ?? [0, duration]
  const checkFrom = (t: number) =>
    change(`Checked from ${format.runningTime(t)}`, m => ({ ...m, checked: [t, m.checked?.[1] ?? duration] }))
  const checkTo = (t: number) => change(`Checked to ${format.runningTime(t)}`, m => ({ ...m, checked: [m.checked?.[0] ?? 0, t] }))
  const startFrom = (a: Answer) =>
    change(`Started from answer ${a.id}`, m => ({ ...m, turns: a.turns.map(t => ({ ...t, id: `m-${t.id}` })), drafted: a.id }))

  return (
    <div className="grid min-w-0 gap-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="type-body-sm text-muted-foreground">{describeSpeakers(scores)}</p>
        <SaveStatus state={save.state} onRetry={() => void save.saveNow()} />
      </div>
      <SpeakerTimeline
        label="Who speaks when"
        turns={marks.turns}
        onChange={onChange}
        references={references}
        to={duration}
        zoom={zoom}
        onZoomChange={setZoom}
        position={time}
        onPositionChange={t => onSeek(t)}
        follow
      />
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" disabled={time >= checked[1]} onClick={() => checkFrom(time)}>
          Checked from here
        </Button>
        <Button size="sm" disabled={time <= checked[0]} onClick={() => checkTo(time)}>
          Checked to here
        </Button>
        {marks.checked && (
          <span className="type-body-sm tabular-nums text-muted-foreground">
            Checked {format.runningTime(marks.checked[0])} to {format.runningTime(marks.checked[1])}
          </span>
        )}
        <Button size="sm" variant="ghost" disabled={!history.canUndo} onClick={history.undo}>
          {history.undoLabel ? `Undo ${history.undoLabel.charAt(0).toLowerCase()}${history.undoLabel.slice(1)}` : 'Nothing to undo'}
        </Button>
      </div>
      <Answers
        data={scores}
        reveal={reveal}
        onReveal={onReveal}
        onStartFrom={startFrom}
        compare={compare}
        labels={api.url(`/api/sources/${id}/speakers/labels`)}
      />
      <AudioStems id={id} />
    </div>
  )
}

function Answers({
  data,
  reveal,
  onReveal,
  onStartFrom,
  compare,
  labels,
}: {
  data: Speakers
  reveal: boolean
  onReveal: (on: boolean) => void
  onStartFrom: (a: Answer) => void
  compare: ReturnType<typeof useAsyncAction>
  labels: string
}) {
  const tracks = data.answers.flatMap(a => a.tracks.map(t => ({ value: t.url, label: `Answer ${a.id}: ${t.speaker}` })))
  const [heard, setHeard] = useState<string>('')
  const track = tracks.find(t => t.value === heard) ?? tracks[0]
  return (
    <section aria-labelledby="answers-heading" className="grid gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id="answers-heading" className="type-heading">
          The models' answers
        </h3>
        <div className="flex flex-wrap items-center gap-2">
          <Switch label="Show the models" on={reveal} onChange={onReveal} />
          {data.missing > 0 && (
            <AsyncButton
              size="sm"
              variant="default"
              phase={data.comparing > 0 ? 'pending' : compare.phase}
              error={compare.error}
              labels={{ idle: 'Ask the other models', pending: 'Asking…', done: 'Asked' }}
              onClick={() => void compare.run()}
            />
          )}
          {data.saved && (
            <ButtonLink size="sm" variant={data.missing > 0 ? 'outline' : 'default'} href={labels} download icon={Download}>
              Label track
            </ButtonLink>
          )}
        </div>
      </div>
      <DataTable
        caption="How far each answer is from the marks, over the checked stretch"
        rows={data.answers}
        rowKey={a => a.id}
        columns={[
          { key: 'id', header: 'Answer', cell: a => answerName(a) },
          { key: 'der', header: 'Wrong', numeric: true, cell: a => format.share(a.der) },
          { key: 'miss', header: 'Missed', numeric: true, cell: a => format.share(a.miss) },
          { key: 'false_alarm', header: 'Heard in silence', numeric: true, cell: a => format.share(a.false_alarm) },
          { key: 'confusion', header: 'Wrong voice', numeric: true, cell: a => format.share(a.confusion) },
          {
            key: 'start',
            header: 'Start from',
            hideHeader: true,
            cell: a => (
              <Button size="sm" variant="ghost" onClick={() => onStartFrom(a)}>
                Start from {a.id}
              </Button>
            ),
          },
        ]}
      />
      {tracks.length > 0 && track && (
        <div className="grid max-w-xl gap-2">
          <span className="type-label">Hear one voice alone</span>
          <NativeSelect aria-label="Hear one voice alone" value={track.value} onChange={e => setHeard(e.target.value)}>
            {tracks.map(t => (
              <option key={t.value} value={t.value}>
                {t.label}
              </option>
            ))}
          </NativeSelect>
          <MediaPlayer key={track.value} label={`Play ${track.label}`} kind="audio" src={api.url(track.value)} />
        </div>
      )}
    </section>
  )
}

function AudioStems({ id }: { id: number }) {
  const queryClient = useQueryClient()
  const [suggestions, setSuggestions] = useState<IdentifyResult['suggestions']>({})
  const update = useCallback((fresh: Stems) => queryClient.setQueryData(keys.stems(id), fresh), [queryClient, id])
  const load = useLoad({
    queryKey: keys.stems(id),
    queryFn: () => api.get('/api/sources/{source_id}/stems', { path: { source_id: id } }),
    refetchInterval: q => followWhileStemsRunning(q.state.data),
  })
  const separate = useAsyncAction(() => api.post('/api/sources/{source_id}/stems/separate', { path: { source_id: id } }).then(update))
  const extractSpeakers = useAsyncAction(() =>
    api.post('/api/sources/{source_id}/stems/speakers', { path: { source_id: id }, json: { separate_overlaps: true } }).then(update),
  )
  const identify = useAsyncAction(() =>
    api.post('/api/sources/{source_id}/stems/identify', { path: { source_id: id } }).then(res => setSuggestions(res.suggestions)),
  )
  const confirm = useAsyncAction((speakerLabel: string, match: VoiceSuggestion) => {
    if (match.identity_id == null) return Promise.resolve()
    return api
      .post('/api/sources/{source_id}/stems/confirm', {
        path: { source_id: id },
        json: { speaker_label: speakerLabel, identity_id: match.identity_id, name: match.name ?? null },
      })
      .then(update)
  })

  if (load.status !== 'ready' || !load.data.has_audio) return null
  const d = load.data
  const confirmedBySpeaker = new Map(d.identities.map(x => [x.speaker, x]))

  return (
    <section aria-labelledby="stems-heading" className="grid gap-4 border-t border-border pt-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="grid gap-0.5">
          <h3 id="stems-heading" className="type-heading">
            Audio stems
          </h3>
          <p className="type-body-sm text-muted-foreground">
            {d.ready
              ? `Separated with ${d.model ?? 'separate-audio'}${d.sample_rate ? ` (${Math.round(d.sample_rate / 1000)} kHz FLAC)` : ''}.`
              : 'Split the soundtrack into speech, music, sound effects, and lossless residual stems.'}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <AsyncButton
            size="sm"
            variant={d.ready ? 'outline' : 'default'}
            phase={d.separating ? 'pending' : separate.phase}
            error={separate.error}
            labels={{
              idle: d.ready ? 'Re-split stems' : 'Split audio into stems',
              pending: 'Splitting stems…',
              done: 'Queued',
            }}
            onClick={() => void separate.run()}
          />
          {d.ready && d.has_turns && (
            <AsyncButton
              size="sm"
              variant={d.speakers_ready ? 'outline' : 'default'}
              phase={d.extracting_speakers ? 'pending' : extractSpeakers.phase}
              error={extractSpeakers.error}
              labels={{
                idle: d.speakers_ready ? 'Rebuild speaker stems' : 'Extract speaker stems',
                pending: 'Extracting speakers…',
                done: 'Queued',
              }}
              onClick={() => void extractSpeakers.run()}
            />
          )}
        </div>
      </div>

      {d.stems.length > 0 && (
        <div className="grid gap-3 sm:grid-cols-2">
          {d.stems.map(stem => (
            <div key={stem.name} className="grid gap-1.5 rounded-lg border border-border p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="type-label">{stem.label}</span>
                {stem.level_db !== null && (
                  <span className="type-body-sm tabular-nums text-muted-foreground">{stem.level_db.toFixed(1)} dB</span>
                )}
              </div>
              <MediaPlayer key={stem.url} label={`Play ${stem.label} stem`} kind="audio" src={api.url(stem.url)} />
            </div>
          ))}
        </div>
      )}

      {d.speaker_tracks.length > 0 && (
        <div className="grid gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="grid gap-0.5">
              <h4 className="type-label">Isolated speaker stems</h4>
              {d.speakers_degraded && (
                <p className="type-body-sm text-muted-foreground">
                  Overlap separation was unavailable; overlapping speech uses balanced time-masking.
                </p>
              )}
            </div>
            <AsyncButton
              size="sm"
              variant="outline"
              phase={identify.phase}
              error={identify.error}
              labels={{ idle: 'Identify voices', pending: 'Identifying…', done: 'Identified' }}
              onClick={() => void identify.run()}
            />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            {d.speaker_tracks.map(track => {
              const speakerLabel = track.name.replace(/^speaker:/, '')
              const confirmed = confirmedBySpeaker.get(speakerLabel)
              const matches = suggestions[speakerLabel] ?? []
              return (
                <div key={track.name} className="grid gap-2 rounded-lg border border-border p-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="type-label">{track.label}</span>
                    {confirmed && (
                      <span className="type-body-sm text-muted-foreground">
                        Confirmed{confirmed.name ? `: ${confirmed.name}` : ` #${confirmed.identity_id}`}
                      </span>
                    )}
                  </div>
                  <MediaPlayer key={track.url} label={`Play ${track.label} stem`} kind="audio" src={api.url(track.url)} />
                  {matches.length > 0 && (
                    <div className="flex flex-wrap items-center gap-2">
                      {matches.slice(0, 3).map(m => (
                        <Button
                          key={`${speakerLabel}-${m.identity_id ?? m.clip_id ?? m.similarity}`}
                          size="sm"
                          variant="ghost"
                          disabled={m.identity_id == null || confirm.phase === 'pending'}
                          onClick={() => void confirm.run(speakerLabel, m)}
                        >
                          Confirm {m.name ?? `#${m.identity_id}`} ({Math.round(m.similarity * 100)}%)
                        </Button>
                      ))}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      )}
    </section>
  )
}
