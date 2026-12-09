// The tape page's People tab. The one question: "Who is on this tape?" (R2's people, src/app/people.py). strata-models
// follows each face through its shot (its `face-tracks` role) and keeps the stills in its face store; the face store
// groups the tracks that look like one person and suggests who, from the faces the family has named before. The
// person answers a group at a time, and the answers are what the scenes' cast and descriptions use ("Tom opens a toy
// car"), so the tape's describe step waits for them (the pipeline's `name_people` gate).
// - One group at a time, the longest on screen first, as the server orders them: a family tape has a few people on
//   screen for most of it and many in passing, so the first few answers name most of the tape. Every track of the
//   group is shown, one still each, the longest first, in a box that scrolls, so the person sees all of it.
// - A group can be more than one person (two cousins the face store cannot tell apart). Choosing some of its faces
//   (a `SelectableGrid`) makes every answer apply to those tracks only: they go, and the rest stay as the group,
//   to be answered next. Nothing chosen means the whole group, the common case.
// - The suggestion, when there is one, is the view's one filled button ("This is Grandma Rose"), since agreeing is the
//   common answer once a few are named; a name of the person's own goes in the field (the filled action when nothing
//   is suggested), or the group is added to someone known already. "Skip" leaves it unnamed (it still counts as on
//   screen, nameless), and "Not faces" says the face finder was wrong (a picture on the wall, a doll), which the face
//   store learns from. Each answer is a `useUndoable` removal: the next group shows at once, and Undo is in reach
//   before the answer goes to the server (no answer is sent until its window closes).
// - "Skip the rest" approves the gate (strata-python's approve route), so the describe step goes on with the faces
//   named so far; a name given later still reaches the scenes, because each answer is one of the cast step's inputs.
// - Faces too small or unsure to name are hidden by the face store's bar and never asked about; the finding says how
//   many, so a person knows why a passer-by is not here.
// - The people named on the tape are listed under it, longest on screen first, each with a face to recognise them by.
import { useQueryClient } from '@tanstack/react-query'
import { Play, RotateCw } from 'lucide-react'
import { type FormEvent, useEffect, useId, useMemo, useRef, useState } from 'react'
import {
  AsyncButton,
  Button,
  DataView,
  Disclosure,
  EmptyState,
  Field,
  format,
  formatPartialDate,
  Input,
  type Job,
  PartialDateField,
  type PartialDatePrecision,
  type PartialDateValue,
  SelectableGrid,
  Skeleton,
  Status,
  Thumbnail,
  UndoBar,
  useAsyncAction,
  useLoad,
  useSelection,
  useUndoable,
} from 'strata-react'
import {
  api,
  type CaptureDate,
  type CastPersonPacks,
  type FaceGroup,
  type FaceMember,
  isProjectPeople,
  type Known,
  keys,
  type People,
  type Person,
  type ReferencePack,
  subjectOf,
  type WorkflowRun,
} from '../api'

/** How often the faces are read again while the tape's job runs (its stages fill them in). */
const FOLLOW = 5000

/** The `name_people` gate as the tab tells it: waiting for the person, or nothing to ask. */
export function namingOf(run: Pick<WorkflowRun, 'stages'>): 'waiting' | 'done' | null {
  const gate = run.stages.find(s => s.name === 'name_people')
  return gate?.state === 'waiting' ? 'waiting' : gate?.state === 'done' ? 'done' : null
}

/** The tab's finding: who is named, what is left to answer, and what was set aside. */
export function describePeople(p: People): string {
  if (p.waiting) return `${p.waiting}.`
  const parts = [p.people.length ? `${format.count(p.people.length, 'person', 'people')} named` : 'Nobody named yet']
  if (p.groups.length) parts.push(`${format.count(p.groups.length, 'group')} of faces to answer`)
  if (p.skipped) parts.push(`${format.count(p.skipped, 'track')} skipped`)
  if (p.not_faces) parts.push(`${format.count(p.not_faces, 'track')} not faces`)
  if (p.hidden) parts.push(`${format.count(p.hidden, 'track')} too small or unsure to ask about`)
  return `${parts.join('; ')}.`
}

/** Nothing at all to show: the face finder found nobody on the tape (as against faces not followed yet, or all answered). */
export const noFaces = (p: People) =>
  p.waiting === null && p.groups.length + p.people.length + p.named + p.skipped + p.not_faces + p.hidden === 0

/** "On screen for 4:12, first at 0:31". */
export const describeGroup = (g: Pick<FaceGroup, 'seconds' | 'first'>) =>
  `On screen for ${format.runningTime(g.seconds)}, first at ${format.runningTime(g.first)}`

/** A person's name, or what they are when the face store has none (a person added without a name). */
export const personName = (p: Pick<Person, 'id' | 'name'>) => p.name ?? `Person ${p.id}`

/** A tile's name for its checkbox: "Face 3, on screen for 1:36 from 20:10". */
export const faceLabel = (m: Pick<FaceMember, 'seconds' | 'start'>, n: number) =>
  `Face ${n}, on screen for ${format.runningTime(m.seconds)} from ${format.runningTime(m.start)}`

/** What a choice of faces does to the answer: the whole group, or the chosen part, the rest left to answer next. */
export function splitNote(chosen: number, of: number): string {
  if (of === 1) return 'One face in this group.'
  if (chosen === 0) return 'No face is chosen: choose the faces your answer is for.'
  if (chosen === of)
    return 'Every face is chosen, so your answer is for the whole group. Untick any that are someone else to leave them for later.'
  return `Your answer is for the ${format.count(chosen, 'chosen face')}; the other ${format.count(of - chosen, 'face')} stay in the group.`
}

/** What the person said about a group, for the Undo bar. */
export type Answer =
  | { answer: 'name'; name?: string; person?: number; who: string }
  | { answer: 'skip' | 'not-faces'; name?: undefined; person?: undefined }

/** A group less the tracks answered while their Undo window is open: its time on screen and first sight are the rest's,
 * so "Play from" goes to a face still asked about. `tracks` stays whole, as the group's key. */
export function remainOf(g: FaceGroup, isRemoved: (track: string) => boolean): FaceGroup {
  const members = g.members.filter(m => !isRemoved(m.track))
  if (members.length === g.members.length || members.length === 0) return { ...g, members }
  return {
    ...g,
    members,
    seconds: Math.round(members.reduce((n, m) => n + m.seconds, 0) * 10) / 10,
    first: Math.min(...members.map(m => m.start)),
  }
}

/** The Undo bar's sentence for an answer about `n` tracks, the whole group or (`part`) the chosen ones. */
export function answeredNote(said: Answer, n: number, part: boolean): string {
  if (said.answer === 'name') return `Named ${said.who}.`
  const which = part ? format.count(n, 'face') : 'a group of faces'
  return said.answer === 'skip' ? `Skipped ${which}.` : `Marked ${part ? which : 'a group'} as not faces.`
}

// The server's signed link (served from disk, no database): only the base path goes in front.
const cropUrl = (crop: string | null) => (crop === null ? null : api.url(crop))

export function TapePeople({ id, run, onSeek }: { id: number; run: Job<WorkflowRun>; onSeek: (t: number, play?: boolean) => void }) {
  const load = useLoad({
    queryKey: keys.people(id),
    queryFn: () => api.get('/api/sources/{source_id}/people', { path: { source_id: id } }),
    refetchInterval: run.running ? FOLLOW : false,
  })
  return (
    <DataView
      state={load}
      skeleton={
        <div className="grid gap-4" aria-hidden>
          <Skeleton className="h-5 w-2/3" />
          <div className="flex gap-2">
            {Array.from({ length: 4 }, (_, i) => (
              <Skeleton key={i} className="size-24" />
            ))}
          </div>
          <Skeleton className="h-10 w-full max-w-md" />
        </div>
      }
      empty={<EmptyState title="No faces on this tape">The face finder found nobody to name in any shot of the tape.</EmptyState>}
      isEmpty={p =>
        p.groups.length === 0 && p.people.length === 0 && p.open === 0 && p.waiting === null && !p.hidden && !p.skipped && !p.not_faces
      }
    >
      {p => <PeopleBoard id={id} people={p} run={run} onSeek={onSeek} />}
    </DataView>
  )
}

function PeopleBoard({
  id,
  people,
  run,
  onSeek,
}: {
  id: number
  people: People
  run: Job<WorkflowRun>
  onSeek: (t: number, play?: boolean) => void
}) {
  const queryClient = useQueryClient()
  const undoable = useUndoable()
  // A reload or a closed tab inside the Undo window is not Undo either (the hook commits on unmount, which a page that
  // goes away never reaches): send the waiting answer as the page goes, `keepalive` so the browser finishes the request.
  const { flush } = undoable
  useEffect(() => {
    const send = () => void flush().catch(() => undefined)
    window.addEventListener('pagehide', send)
    return () => window.removeEventListener('pagehide', send)
  }, [flush])
  const naming = run.status === 'ready' ? namingOf(run.data) : null
  // `tracks` is the whole group, or the part of it the person chose; each track is removed on its own, so the rest of
  // a split group stays on screen while the answer waits out its Undo window.
  const answer = (tracks: string[], part: boolean, said: Answer) => {
    undoable.schedule({
      id: tracks.join(),
      ids: tracks,
      message: answeredNote(said, tracks.length, part),
      failure: part ? 'The faces are back: the answer did not go through.' : 'The group is back: the answer did not go through.',
      commit: () =>
        api
          .post('/api/sources/{source_id}/people', {
            path: { source_id: id },
            keepalive: true,
            json: {
              tracks,
              answer: said.answer,
              name: said.name ?? null,
              person: said.person ?? null,
            },
          })
          .then(p => {
            queryClient.setQueryData(keys.people(id), p)
            void queryClient.invalidateQueries({ queryKey: keys.known })
            // a project that holds this tape adds its people up (the key is ['projects', id, 'people'])
            void queryClient.invalidateQueries({ predicate: q => isProjectPeople(q.queryKey) })
            void queryClient.invalidateQueries({ queryKey: keys.castReferences(id) })
            void queryClient.invalidateQueries({ queryKey: keys.castAges(id) })
            void queryClient.invalidateQueries({ queryKey: keys.castReferencePacks(id) })
            run.poll()
          }),
    })
  }
  const skipRest = useAsyncAction(async () => {
    await undoable.flush()
    await api
      .post('/api/workflows/tape/subjects/{subject}/stages/{stage}/approve', {
        path: { subject: subjectOf(id), stage: 'name_people' },
        json: { value: null },
      })
      .then(run.poll)
  })
  const left = people.groups.map(g => remainOf(g, undoable.isRemoved)).filter(g => g.members.length > 0)
  const skippedLeft = people.skipped_groups.map(g => remainOf(g, undoable.isRemoved)).filter(g => g.members.length > 0)
  const group = left[0]
  return (
    <div className="grid gap-8">
      <p className="type-body max-w-2xl">{describePeople(people)}</p>
      {naming === 'waiting' && (
        <div className="flex max-w-2xl flex-wrap items-center gap-x-4 gap-y-2">
          <p className="type-body min-w-0 flex-1">
            The scenes are described once the people are named, so a description can say who does what. Answer each group, or skip the rest
            and name them later.
          </p>
          <AsyncButton
            variant="outline"
            phase={skipRest.phase}
            error={skipRest.error}
            labels={{ idle: 'Skip the rest', pending: 'Skipping…', done: 'Skipped the rest', error: 'Try again' }}
            onClick={() => void skipRest.run()}
          />
        </div>
      )}
      {group ? (
        <GroupAnswer
          key={group.tracks[0]}
          group={group}
          left={left.length}
          onAnswer={(tracks, said) => answer(tracks, tracks.length < group.members.length, said)}
          onSeek={onSeek}
        />
      ) : !people.waiting ? (
        <div>
          <Status tone="success">{people.done && people.groups.length === 0 ? 'Everyone is answered' : 'Every group is answered'}</Status>
        </div>
      ) : null}
      <UndoBar undoable={undoable} />
      {skippedLeft.length > 0 && <SkippedSection groups={skippedLeft} onAnswer={answer} onSeek={onSeek} />}
      <TapeCaptureDate id={id} />
      {people.people.length > 0 && <Named id={id} people={people.people} />}
    </div>
  )
}

function toPartialDate(cd: CaptureDate | null): PartialDateValue {
  if (!cd) return null
  return { date: cd.date, precision: cd.precision as PartialDatePrecision }
}

function TapeCaptureDate({ id }: { id: number }) {
  const load = useLoad({
    queryKey: keys.captureDate(id),
    queryFn: () => api.get('/api/sources/{source_id}/capture-date', { path: { source_id: id } }),
  })
  return (
    <section aria-labelledby="capture-date-heading" className="grid max-w-2xl gap-3">
      <h3 id="capture-date-heading" className="type-heading">
        When this tape was recorded
      </h3>
      <DataView state={load} skeleton={<Skeleton className="h-14 w-full max-w-md" />} isEmpty={() => false} empty={null}>
        {cd => <TapeCaptureDateForm id={id} loaded={toPartialDate(cd)} />}
      </DataView>
    </section>
  )
}

function TapeCaptureDateForm({ id, loaded }: { id: number; loaded: PartialDateValue }) {
  const queryClient = useQueryClient()
  const [draft, setDraft] = useState<PartialDateValue>(null)
  const [dirty, setDirty] = useState(false)
  const value = dirty ? draft : loaded
  const save = useAsyncAction(async () => {
    const next = await api.put('/api/sources/{source_id}/capture-date', {
      path: { source_id: id },
      json: { date: value?.date ?? null, precision: value?.precision ?? null },
    })
    queryClient.setQueryData(keys.captureDate(id), next)
    setDirty(false)
    void queryClient.invalidateQueries({ queryKey: keys.castReferences(id) })
    void queryClient.invalidateQueries({ queryKey: keys.castAges(id) })
    void queryClient.invalidateQueries({ queryKey: keys.castReferencePacks(id) })
    void queryClient.invalidateQueries({ queryKey: keys.scenes(id) })
  })
  return (
    <form
      className="flex flex-wrap items-end gap-3"
      onSubmit={e => {
        e.preventDefault()
        void save.run()
      }}
    >
      <Field
        label="Capture date"
        hint={
          loaded
            ? `Recorded ${formatPartialDate(loaded)}. Used to match face restoration references by age.`
            : 'Year, month or exact day (e.g. 1989-12-25 or 19891225). Used to match face restoration references by age.'
        }
        error={save.error}
      >
        <PartialDateField
          value={value}
          onChange={next => {
            setDraft(next)
            setDirty(true)
          }}
        />
      </Field>
      <AsyncButton
        type="submit"
        variant="outline"
        disabled={!dirty}
        phase={save.phase === 'done' && dirty ? 'idle' : save.phase}
        error={save.error}
        labels={{ idle: 'Save date', pending: 'Saving…', done: 'Saved', error: 'Try again' }}
      />
    </form>
  )
}

function SkippedSection({
  groups,
  onAnswer,
  onSeek,
}: {
  groups: FaceGroup[]
  onAnswer: (tracks: string[], part: boolean, said: Answer) => void
  onSeek: (t: number, play?: boolean) => void
}) {
  const [activeKey, setActiveKey] = useState<string | null>(null)
  return (
    <section className="grid max-w-2xl gap-3">
      <Disclosure summary={`Skipped (${format.count(groups.length, 'group')})`}>
        <ul className="grid gap-4 pt-2" aria-label="Skipped face groups">
          {groups.map(g => {
            const key = g.tracks[0]!
            const expanded = activeKey === key
            return (
              <li key={key} className="grid gap-3 rounded-surface border border-border p-3">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex min-w-0 items-center gap-3">
                    <div className="flex shrink-0 gap-1">
                      {g.members.slice(0, 4).map(m => (
                        <Thumbnail key={m.track} src={cropUrl(m.crop)} alt="" className="w-10 rounded-control" missing="No picture" />
                      ))}
                    </div>
                    <div className="min-w-0">
                      <p className="type-body-sm">{describeGroup(g)}</p>
                      <p className="type-caption text-muted-foreground">{format.count(g.members.length, 'face')}</p>
                    </div>
                  </div>
                  <Button size="sm" variant="outline" onClick={() => setActiveKey(expanded ? null : key)}>
                    {expanded ? 'Hide' : 'Re-answer'}
                  </Button>
                </div>
                {expanded && (
                  <GroupAnswer
                    key={key}
                    group={g}
                    left={groups.length}
                    allowSkip={false}
                    heading="Re-answer skipped group"
                    onAnswer={(tracks, said) => onAnswer(tracks, tracks.length < g.members.length, said)}
                    onSeek={onSeek}
                  />
                )}
              </li>
            )
          })}
        </ul>
      </Disclosure>
    </section>
  )
}

function GroupAnswer({
  group,
  left,
  allowSkip = true,
  heading = 'Who is this?',
  onAnswer,
  onSeek,
}: {
  group: FaceGroup
  /** Groups still to answer, this one included. Its `members` are the tracks not answered yet. */
  left: number
  allowSkip?: boolean
  heading?: string
  /** The answer, for the tracks it is about: the chosen ones, or the whole group. */
  onAnswer: (tracks: string[], said: Answer) => void
  onSeek: (t: number, play?: boolean) => void
}) {
  const known = useLoad({ queryKey: keys.known, queryFn: () => api.get('/api/people') })
  const members = group.members
  // every face starts chosen: an answer given straight away is for the whole group, and the grid shows it (Jonathan,
  // 2026-11-28: with nothing chosen meaning "all", it was not clear the faces would count). Untick the ones that are
  // someone else; the rest of the group comes back after the answer, all chosen again.
  const selection = useSelection(
    members,
    m => m.track,
    () => true,
  )
  const none = selection.count === 0
  const labels = useMemo(() => new Map(members.map((m, i) => [m.track, faceLabel(m, i + 1)])), [members])
  const part = selection.count > 0 && selection.count < members.length
  const answerFor = (said: Answer) => {
    // never with nothing chosen: every answer's control is disabled then, and the name form says so
    const [chosen, rest] = [members.filter(m => selection.selected.has(m.track)), members.filter(m => !selection.selected.has(m.track))]
    onAnswer(
      chosen.map(m => m.track),
      said,
    )
    selection.onChange(new Set(rest.map(m => m.track))) // the rest of the group, asked about next, all chosen again
  }
  const suggested = group.suggested
  const headingId = `group-${group.tracks[0]}-heading`
  const others = useMemo(() => (known.status === 'ready' ? known.data.filter(k => k.id !== suggested?.id) : []), [known, suggested?.id])
  return (
    <section aria-labelledby={headingId} className="grid max-w-2xl gap-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h3 id={headingId} className="type-heading">
          {heading}
        </h3>
        {allowSkip && (
          <p className="type-body-sm tabular-nums text-muted-foreground">{left === 1 ? 'The last group' : `${left} groups left`}</p>
        )}
      </div>
      <div className="max-h-80 overflow-y-auto">
        <SelectableGrid
          label="Their faces"
          rows={members}
          rowKey={m => m.track}
          tileSize="sm"
          renderImage={m => <Thumbnail src={cropUrl(m.crop)} alt="" className="size-full" missing="No picture" />}
          detail={m => <span className="tabular-nums">{format.runningTime(m.seconds)}</span>}
          selection={{ selected: selection.selected, onChange: selection.onChange, rowLabel: m => labels.get(m.track)! }}
        />
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 type-body-sm text-muted-foreground">
        <span aria-live="polite">{splitNote(selection.count, members.length)}</span>
        {selection.count > 0 && (
          <Button size="sm" variant="ghost" onClick={selection.clear}>
            Choose none
          </Button>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 type-body-sm text-muted-foreground">
        <span>
          {describeGroup(group)}, seen {members.length === 1 ? 'once' : `${members.length} times`}
        </span>
        <Button size="sm" variant="outline" onClick={() => onSeek(group.first, true)}>
          <Play aria-hidden />
          Play from {format.runningTime(group.first)}
        </Button>
      </div>
      {suggested && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <Button
            variant="default"
            disabled={none}
            onClick={() => answerFor({ answer: 'name', person: suggested.id, who: personName(suggested) })}
          >
            {part
              ? `${selection.count === 1 ? 'This one is' : `These ${selection.count} are`} ${personName(suggested)}`
              : `This is ${personName(suggested)}`}
          </Button>
          <span className="type-body-sm text-muted-foreground">
            {format.share(suggested.share)} of the nearest faces named before are {personName(suggested)}’s
          </span>
        </div>
      )}
      <PersonCombobox
        key={members.map(m => m.track).join(',')}
        label={suggested ? 'Someone else' : 'Their name'}
        others={others}
        knownStatus={known.status}
        onRetryKnown={known.status === 'error' ? () => void known.retry() : undefined}
        primary={!suggested}
        disabled={none}
        onAnswer={answerFor}
      />
      <div className="flex flex-wrap gap-2">
        {allowSkip && (
          <Button variant="outline" disabled={none} onClick={() => answerFor({ answer: 'skip' })}>
            {part ? `Skip ${format.count(selection.count, 'face')}` : 'Skip'}
          </Button>
        )}
        <Button variant="ghost" disabled={none} onClick={() => answerFor({ answer: 'not-faces' })}>
          {part ? `${format.count(selection.count, 'face')} not faces` : 'Not faces'}
        </Button>
      </div>
    </section>
  )
}

/** Combined combobox: typing filters known people; selecting one shows "Add to", typing a new name shows "Create person". */
function PersonCombobox({
  label,
  others,
  knownStatus,
  onRetryKnown,
  primary,
  disabled,
  onAnswer,
}: {
  label: string
  others: Known[]
  knownStatus: 'loading' | 'ready' | 'error'
  onRetryKnown?: () => void
  primary: boolean
  disabled: boolean
  onAnswer: (said: Answer) => void
}) {
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<Known | null>(null)
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const [problem, setProblem] = useState<string>()
  const listId = useId()
  const activeOptionRef = useRef<HTMLButtonElement | null>(null)

  const trimmed = query.trim()
  const filtered = useMemo(() => {
    const q = trimmed.toLowerCase()
    return q ? others.filter(k => personName(k).toLowerCase().includes(q)) : others
  }, [others, trimmed])

  const pick = (k: Known) => {
    setSelected(k)
    setQuery(personName(k))
    setOpen(false)
    setProblem(undefined)
  }

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (disabled) return setProblem('Choose the faces that are them first.')
    if (selected) {
      onAnswer({ answer: 'name', person: selected.id, who: personName(selected) })
      setQuery('')
      setSelected(null)
      setOpen(false)
      return
    }
    if (!trimmed) return setProblem('Type a name or choose someone from the list.')
    onAnswer({ answer: 'name', name: trimmed, who: trimmed })
    setQuery('')
    setOpen(false)
  }

  const showList = open && filtered.length > 0
  const activeIdx = Math.min(active, Math.max(0, filtered.length - 1))
  const activeOptId = showList ? `${listId}-opt-${filtered[activeIdx]!.id}` : undefined

  useEffect(() => {
    if (showList) activeOptionRef.current?.scrollIntoView?.({ block: 'nearest' })
  }, [showList, activeIdx])

  const hint =
    knownStatus === 'loading'
      ? 'Loading people named before…'
      : knownStatus === 'ready' && others.length === 0
        ? 'Nobody else is named on any tape yet.'
        : undefined

  return (
    <form onSubmit={submit} noValidate className="grid gap-1.5">
      <Field
        label={label}
        hint={hint}
        error={problem ?? (knownStatus === 'error' ? 'Could not load people named before.' : undefined)}
        action={
          <Button type="submit" variant={primary ? 'default' : 'outline'}>
            {selected ? 'Add to' : 'Create person'}
          </Button>
        }
      >
        <div className="relative">
          <Input
            role="combobox"
            aria-expanded={showList}
            aria-controls={listId}
            aria-autocomplete="list"
            aria-activedescendant={activeOptId}
            placeholder="Search people or type a new name"
            value={query}
            autoComplete="off"
            onFocus={() => setOpen(true)}
            onBlur={() => setOpen(false)}
            onChange={e => {
              setQuery(e.target.value)
              setSelected(null)
              setActive(0)
              setOpen(true)
              setProblem(undefined)
            }}
            onKeyDown={e => {
              if (!showList) return
              if (e.key === 'ArrowDown') {
                e.preventDefault()
                setActive(i => (i + 1) % filtered.length)
              } else if (e.key === 'ArrowUp') {
                e.preventDefault()
                setActive(i => (i - 1 + filtered.length) % filtered.length)
              } else if (e.key === 'Enter' && !selected) {
                e.preventDefault()
                pick(filtered[activeIdx]!)
              } else if (e.key === 'Escape') {
                setOpen(false)
              }
            }}
          />
          {showList && (
            <div
              id={listId}
              role="listbox"
              aria-label="People named before"
              className="absolute z-20 mt-1 max-h-56 w-full overflow-y-auto rounded-surface border border-border bg-popover p-1 shadow-md"
            >
              {filtered.map((k, i) => {
                const isActive = i === activeIdx
                return (
                  <button
                    key={k.id}
                    id={`${listId}-opt-${k.id}`}
                    ref={isActive ? activeOptionRef : null}
                    type="button"
                    role="option"
                    aria-selected={isActive}
                    tabIndex={-1}
                    onMouseDown={e => {
                      e.preventDefault()
                      pick(k)
                    }}
                    className={`flex w-full items-center justify-between rounded-control px-2.5 py-1.5 text-left type-body-sm transition-state ${
                      isActive ? 'bg-accent text-accent-foreground' : 'hover:bg-muted'
                    }`}
                  >
                    <span>{personName(k)}</span>
                    <span className="type-caption text-muted-foreground">{format.count(k.faces, 'face')}</span>
                  </button>
                )
              })}
            </div>
          )}
        </div>
      </Field>
      {onRetryKnown && (
        <div>
          <Button size="sm" variant="outline" onClick={onRetryKnown}>
            Try again
          </Button>
        </div>
      )}
    </form>
  )
}

function formatAgeRange(minAge: number | null | undefined, maxAge: number | null | undefined): string | null {
  if (minAge == null || maxAge == null) return null
  const lo = Math.round(minAge)
  const hi = Math.round(maxAge)
  return lo === hi ? `Age ${lo}` : `Ages ${lo}–${hi}`
}

function Named({ id, people }: { id: number; people: Person[] }) {
  const [showRefs, setShowRefs] = useState(false)
  const refs = useLoad({
    queryKey: keys.castReferences(id),
    queryFn: () => api.get('/api/sources/{source_id}/cast-references', { path: { source_id: id } }),
    enabled: showRefs,
  })
  const agesLoad = useLoad({
    queryKey: keys.castAges(id),
    queryFn: () => api.get('/api/sources/{source_id}/cast-ages', { path: { source_id: id } }),
  })
  const ageById = new Map((agesLoad.status === 'ready' ? agesLoad.data.people : []).map(a => [a.id, a]))
  return (
    <section aria-labelledby="named-heading" className="grid max-w-2xl gap-4">
      <h3 id="named-heading" className="type-heading">
        Named on this tape
      </h3>
      <DataView state={agesLoad} skeleton={<Skeleton className="h-6 w-48" />} empty={null} isEmpty={ages => ages.missing_dob.length === 0}>
        {ages => (
          <div>
            <Status tone="warning">{`Missing birth date: ${ages.missing_dob.map(m => personName(m)).join(', ')}`}</Status>
          </div>
        )}
      </DataView>
      <ul className="grid gap-3">
        {people.map(p => {
          const info = ageById.get(p.id)
          const range = formatAgeRange(info?.min_age_years, info?.max_age_years)
          return (
            <li key={p.id} className="flex items-center gap-3">
              <Thumbnail src={cropUrl(p.crop)} alt="" className="w-10 rounded-pill" missing="No picture" />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <p className="type-body">{personName(p)}</p>
                  {info?.missing_dob ? (
                    <Status tone="warning">No DOB</Status>
                  ) : range ? (
                    <span className="type-body-sm text-muted-foreground">{range}</span>
                  ) : null}
                </div>
                <p className="type-body-sm tabular-nums text-muted-foreground">
                  {format.runningTime(p.seconds)} on screen, seen {p.tracks === 1 ? 'once' : `${p.tracks} times`}
                </p>
              </div>
            </li>
          )
        })}
      </ul>
      <CastReferencePacksSection id={id} />
      <Disclosure summary="Restoration references" open={showRefs} onOpenChange={setShowRefs}>
        <DataView
          state={refs}
          isEmpty={r => r.people.length === 0}
          skeleton={<Skeleton className="h-16 w-full" />}
          empty={<p className="type-body-sm text-muted-foreground">No named cast members have references yet.</p>}
        >
          {r => (
            <ul className="grid gap-4 pt-2">
              {r.people.map(cp => (
                <li key={cp.identity_id} className="grid gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="type-label">{cp.name ?? `Person ${cp.identity_id}`}</span>
                    {!cp.allowed ? (
                      <Status tone="warning">{cp.reason ?? 'Not allowed'}</Status>
                    ) : (
                      <span className="type-body-sm text-muted-foreground">{format.count(cp.references.length, 'reference')}</span>
                    )}
                  </div>
                  {cp.allowed && cp.references.length > 0 && (
                    <div className="flex flex-wrap gap-2">
                      {cp.references.map(ref => (
                        <Thumbnail key={ref.face_id} src={cropUrl(ref.crop)} alt="" className="w-12 rounded-control" missing="No picture" />
                      ))}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </DataView>
      </Disclosure>
    </section>
  )
}

const POSE_LABELS: Record<string, string> = {
  front: 'Front',
  left_30: '−30°',
  right_30: '+30°',
  left_45: '−45°',
  right_45: '+45°',
}

function CastReferencePacksSection({ id }: { id: number }) {
  const queryClient = useQueryClient()
  const [polling, setPolling] = useState(false)
  const load = useLoad({
    queryKey: keys.castReferencePacks(id),
    queryFn: () => api.get('/api/sources/{source_id}/cast-reference-packs', { path: { source_id: id } }),
    refetchInterval: polling ? 3000 : false,
  })
  const running = load.status === 'ready' && load.data.running
  useEffect(() => {
    setPolling(running)
  }, [running])
  const genAll = useAsyncAction(async () => {
    const next = await api.post('/api/sources/{source_id}/cast-reference-packs', {
      path: { source_id: id },
      json: {},
    })
    queryClient.setQueryData(keys.castReferencePacks(id), next)
  })
  return (
    <DataView state={load} skeleton={<Skeleton className="h-24 w-full" />} empty={null} isEmpty={data => data.people.length === 0}>
      {data => {
        const missingTotal = data.people.reduce((n, p) => n + p.missing_ages.length, 0)
        return (
          <div className="grid gap-4 border-t border-border pt-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="grid gap-0.5">
                <h4 className="type-label">Target-age reference photos</h4>
                <p className="type-body-sm text-muted-foreground">
                  5-angle studio-clean portraits at each person’s age on this tape, used to guide video restoration.
                </p>
              </div>
              {missingTotal > 0 && (
                <AsyncButton
                  size="sm"
                  variant="outline"
                  phase={genAll.phase}
                  error={genAll.error}
                  labels={{
                    idle: `Generate all missing (${missingTotal})`,
                    pending: 'Starting…',
                    done: 'Queued',
                    error: 'Try again',
                  }}
                  onClick={() => void genAll.run()}
                />
              )}
            </div>
            <ul className="grid gap-4">
              {data.people.map(person => (
                <CastPersonPacksRow key={person.identity_id} sourceId={id} person={person} />
              ))}
            </ul>
          </div>
        )
      }}
    </DataView>
  )
}

function CastPersonPacksRow({ sourceId, person }: { sourceId: number; person: CastPersonPacks }) {
  const queryClient = useQueryClient()
  const [busyAge, setBusyAge] = useState<number | null>(null)
  const genAge = useAsyncAction(async (age: number) => {
    setBusyAge(age)
    const next = await api.post('/api/sources/{source_id}/cast-reference-packs', {
      path: { source_id: sourceId },
      json: { identity_id: person.identity_id, target_age: age },
    })
    queryClient.setQueryData(keys.castReferencePacks(sourceId), next)
  })
  const label = person.name ?? `Person ${person.identity_id}`
  return (
    <li className="grid gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="type-label">{label}</span>
        {person.missing_dob ? (
          <Status tone="warning">No DOB — add birth date in strata-models</Status>
        ) : person.target_ages.length === 0 ? (
          <span className="type-body-sm text-muted-foreground">Set a capture date to compute target age</span>
        ) : (
          person.missing_ages.map(age => (
            <AsyncButton
              key={age}
              size="sm"
              variant="outline"
              phase={busyAge === age ? genAge.phase : 'idle'}
              error={busyAge === age ? genAge.error : undefined}
              labels={{
                idle: `Generate age ${age} (5 poses)`,
                pending: 'Starting…',
                done: 'Queued',
                error: 'Try again',
              }}
              onClick={() => void genAge.run(age)}
            />
          ))
        )}
      </div>
      {person.packs.map(pack => (
        <PackStrip key={pack.id} sourceId={sourceId} pack={pack} personLabel={label} />
      ))}
    </li>
  )
}

function PackStrip({ sourceId, pack, personLabel }: { sourceId: number; pack: ReferencePack; personLabel: string }) {
  const queryClient = useQueryClient()
  const [regenPose, setRegenPose] = useState<string | null>(null)
  const regen = useAsyncAction(async (pose: string) => {
    setRegenPose(pose)
    try {
      await api.post('/api/people/{identity_id}/reference-packs/{pack_id}/regenerate', {
        path: { identity_id: pack.identity_id, pack_id: pack.id },
        json: { pose },
      })
      void queryClient.invalidateQueries({ queryKey: keys.castReferencePacks(sourceId) })
    } finally {
      setRegenPose(null)
    }
  })
  return (
    <div className="grid gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="type-body-sm text-muted-foreground">Age {Math.round(pack.target_age)}</span>
        {regen.error && <span className="type-body-sm text-destructive">{regen.error}</span>}
      </div>
      <div className="grid grid-cols-5 gap-2">
        {pack.slots.map(slot => {
          const poseName = POSE_LABELS[slot.pose] ?? slot.pose
          return (
            <div key={slot.pose} className="grid gap-1">
              <div className="relative aspect-[7/9] overflow-hidden rounded-control bg-muted">
                {slot.image_url ? (
                  <img
                    src={api.url(slot.image_url)}
                    alt={`${personLabel} age ${Math.round(pack.target_age)} ${poseName}`}
                    className="size-full object-cover"
                  />
                ) : slot.status === 'failed' ? (
                  <div className="flex size-full items-center justify-center p-1 text-center type-body-sm text-destructive">Failed</div>
                ) : (
                  <Skeleton className="size-full" />
                )}
              </div>
              <div className="flex items-center justify-between gap-1">
                <span className="type-body-sm text-muted-foreground">{poseName}</span>
                {slot.status !== 'queued' && slot.status !== 'running' && (
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Regenerate ${personLabel} ${poseName}`}
                    disabled={regenPose === slot.pose}
                    onClick={() => void regen.run(slot.pose)}
                  >
                    <RotateCw className="size-3" aria-hidden />
                  </Button>
                )}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
