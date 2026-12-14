import { readFileSync } from 'node:fs'
import { colorSchemeScript, format } from 'strata-react'
import { describe, expect, it } from 'vitest'
import { isProjectPeople, keys, type Revision } from '../../src/api'
import { initialSources, systemModelsDown, systemNearlyFull, systemStatus } from '../../src/mocks/fixtures'
import { clipsOf, renderOf, sideAReel, tapeReel } from '../../src/mocks/reels'
import { speakersWaiting, tapeSpeakersDraft, tapeSpeakersMarked } from '../../src/mocks/speakers'
import {
  fresh,
  groupOf,
  otherRuns,
  peopleWaiting,
  pinMockClock,
  tapePeople,
  tapePeopleNaming,
  tapeRunChecked,
  tapeRunDone,
  tapeRunNaming,
  tapeRunPartWay,
  tapeScenes,
  tapeTranscript,
  waitingScenes,
} from '../../src/mocks/tape'
import { describeJob, describeMore, describeQueue, isBusy } from '../../src/screens/JobsScreen'
import { describeProjectPeople, seen } from '../../src/screens/ProjectPeople'
import { describeProjectSongs } from '../../src/screens/ProjectSongs'
import {
  aspectNumber,
  describeReel,
  describeRender,
  describeRevision,
  editOf,
  playerSource,
  reelScope,
  shownOf,
} from '../../src/screens/ReelScreen'
import { describeReels, parseLength, tapeChoice } from '../../src/screens/ReelsScreen'
import {
  buildSourceRows,
  describePicture,
  describeSources,
  followRuns,
  framesPerSecond,
  rowDuration,
  rowSize,
  rowWorstRun,
} from '../../src/screens/SourcesScreen'
import { describeDisk, describeSystem, homeDisk } from '../../src/screens/SystemScreen'
import {
  answeredNote,
  describeGroup,
  describePeople,
  faceLabel,
  namingOf,
  noFaces,
  personName,
  remainOf,
  splitNote,
} from '../../src/screens/TapePeople'
import {
  aspectOf,
  chapterContents,
  chapterName,
  checkOf,
  describeCast,
  describeDeleteEffect,
  describeFaces,
  describeJobNow,
  describeMark,
  describeScenes,
  frameRate,
  sceneName,
  seekMarks,
  soundMarks,
  transcriptGroups,
} from '../../src/screens/TapeScreen'
import { answerName, describeSpeakers, followWhileComparing } from '../../src/screens/TapeSpeakers'

describe('the Sources finding and picture', () => {
  it('names the tapes that need the person after the footage', () => {
    const runs = new Map([[5, tapeRunDone], ...Object.entries(otherRuns).map(([id, r]) => [Number(id), r] as const)])
    expect(describeSources(initialSources, runs)).toBe(
      `${format.count(5, 'source')} running ${format.runningTime(31_043.1)} in all; ${format.count(1, 'tape')} to check, 1 stopped at a failed step, 1 analysing.`,
    )
    expect(describeSources(initialSources, new Map([[1, otherRuns[1]]]))).toMatch(/in all\.$/)
    // The list is read again only while a tape's job runs.
    expect(followRuns(new Map([[4, otherRuns[4]]]))).toBe(5000)
    expect(followRuns(new Map([[1, otherRuns[1]]]))).toBe(false)
    expect(followRuns(undefined)).toBe(false)
  })

  it('counts sources and adds up their running time, naming those of unknown length', () => {
    expect(describeSources(initialSources)).toBe(`${format.count(5, 'source')} running ${format.runningTime(31_043.1)} in all.`)
    const untimed = { ...initialSources[0], id: 9, duration: null }
    expect(describeSources([untimed, initialSources[1]])).toBe(
      `${format.count(2, 'source')} running ${format.runningTime(94.5)} in all (${format.count(1, 'source')} of unknown length).`,
    )
    expect(describeSources([untimed])).toBe(`${format.count(1, 'source')} (${format.count(1, 'source')} of unknown length).`)
    expect(describeSources([])).toBe('No footage yet. Add a tape transfer or a clip below.')
  })

  it("reads ffprobe's frame rate and says what a person checks of the picture", () => {
    expect(framesPerSecond('25/1')).toBe(25)
    expect(framesPerSecond('30000/1001')).toBeCloseTo(29.97, 2)
    expect(framesPerSecond('0/0')).toBeNull()
    expect(framesPerSecond(null)).toBeNull()
    const pal = initialSources[0].video
    expect(describePicture(pal)).toBe(`720\u00a0×\u00a0576, ${format.withUnit(25, 'fps')}, interlaced`)
    expect(describePicture(initialSources[1].video)).toBe(`1920\u00a0×\u00a01080, ${format.withUnit(29.97, 'fps')}`)
    expect(describePicture({ codec: null, width: null, height: null, rate: null, field_order: 'unknown' })).toBeNull()
    expect(describePicture(null)).toBeNull()
  })
})

describe('the System finding', () => {
  it("reads the home folder's disk and names the threshold crossed", () => {
    expect(homeDisk(systemStatus)).toEqual({ size: 512e9, used: 512e9 - 210.4e9, free: 210.4e9 })
    expect(
      homeDisk({ ...systemStatus, folders: [{ name: 'home', path: '/x', exists: false, free_bytes: null, total_bytes: null }] }),
    ).toBeUndefined()
    expect(describeDisk(systemStatus)).toBe(`Everything is running. The data disk is 59% full, with ${format.bytes(210.4e9)} free.`)
    expect(describeDisk(systemNearlyFull)).toMatch(/^The data disk is 96% full, .* Free space before adding more footage\.$/)
    const filling = { ...systemStatus, folders: [{ name: 'home', path: '/x', exists: true, total_bytes: 100, free_bytes: 15 }] }
    expect(describeDisk(systemStatus, false)).toBe(
      `The server is not answering. When last read, the data disk was 59% full, with ${format.bytes(210.4e9)} free.`,
    )
    expect(describeDisk(filling)).toBe(`The data disk is 85% full, with ${format.bytes(15)} free. Nothing needs doing yet.`)
    const unread = { ...systemStatus, folders: [] }
    expect(describeDisk(unread)).toBe('Everything is running. The data disk could not be read.')
    expect(describeDisk(unread, false)).toBe('The server is not answering.')
  })

  it('says first that strata-models is down, since no tape is analysed meanwhile', () => {
    expect(describeSystem(systemStatus)).toBe(describeDisk(systemStatus))
    expect(describeSystem(systemModelsDown)).toBe(
      `strata-models is not answering, so no tape is analysed until it is. The data disk is 59% full, with ${format.bytes(210.4e9)} free.`,
    )
    // a poll that failed says nothing new about the services: the server is the news
    expect(describeSystem(systemModelsDown, false)).toBe(describeDisk(systemModelsDown, false))
    expect(describeSystem({ ...systemStatus, services: [] })).toBe(describeDisk(systemStatus))
  })
})

describe('the mock clock', () => {
  it('keeps "minutes ago" the same against a pinned now, as the visual suite pins it', () => {
    const ago = 33 * 60_000
    const fixture = { t: new Date(Date.now() - ago).toISOString() }
    pinMockClock('2026-11-09T09:00:00Z')
    const moved = Date.parse(fresh(fixture).t)
    expect(Date.parse('2026-11-09T09:00:00Z') - moved).toBeGreaterThan(ago - 5000)
    expect(Date.parse('2026-11-09T09:00:00Z') - moved).toBeLessThanOrEqual(ago)
  })
})

describe('index.html', () => {
  it('inlines the colour-scheme script ThemeProvider expects, so a dark page does not flash light', () => {
    const html = readFileSync(new URL('../../index.html', import.meta.url), 'utf8')
    expect(html).toContain(`<script>${colorSchemeScript()}</script>`)
  })
})

describe('the tape page', () => {
  it('says how many scenes, what is not described, which starts to check and what is to come', () => {
    expect(describeScenes(tapeScenes)).toBe(
      `${format.count(3, 'chapter')} of ${format.count(6, 'scene')} over 2:59:48; ${format.count(1, 'scene')} not described yet; 2 starts to check.`,
    )
    expect(describeScenes(waitingScenes(4))).toBe('Grouping the shots into scenes (the keyframes and scenes steps).')
    const one = {
      ...tapeScenes,
      chapters: [],
      scenes: [{ ...tapeScenes.scenes[0] }],
      analysis: { ...tapeScenes.analysis, transcript: false },
    }
    expect(describeScenes(one)).toBe(`${format.count(1, 'scene')} over 6:52; speech still to come.`)
    expect(describeScenes({ ...one, scenes: [], waiting: null })).toBe('No scenes found.')
    const unsure = { ...one, scenes: [{ ...tapeScenes.scenes[4] }] }
    expect(describeScenes(unsure)).toBe(`${format.count(1, 'scene')} over 7:12; not described yet; 1 start to check; speech still to come.`)
  })

  it('names chapters from one, and marks the sound at chapters once there are any', () => {
    const [first] = tapeScenes.chapters!
    expect(chapterName(first)).toBe('Chapter 1: Christmas morning')
    expect(chapterName({ index: 1, name: null, title: null })).toBe('Chapter 2')
    expect(chapterName({ ...first, title: 'Presents at home' })).toBe('Chapter 1: Presents at home') // the person's wins
    expect(chapterName({ index: 1, name: null, title: 'Tea' })).toBe('Chapter 2: Tea')
    expect(soundMarks(tapeScenes.scenes, tapeScenes.chapters).map(m => m.label)).toEqual([
      'Chapter 1: Christmas morning',
      'Chapter 2: Christmas dinner',
      'Chapter 3: The evening in front of the television',
    ])
    expect(soundMarks(tapeScenes.scenes, null)).toHaveLength(6)
    // The seek bar's marks leave out the first chapter, which starts where the bar does (the contents keep every one), and
    // add each scene that does not start a chapter, as a scene.
    expect(seekMarks(tapeScenes.scenes, tapeScenes.chapters).map(m => [m.label, m.kind])).toEqual([
      ['Scene 2', 'scene'],
      ['Scene 3', 'scene'],
      ['Chapter 2: Christmas dinner', 'chapter'],
      ['Scene 5', 'scene'],
      ['Chapter 3: The evening in front of the television', 'chapter'],
    ])
    expect(seekMarks(tapeScenes.scenes, null).every(m => m.kind === 'scene')).toBe(true)
    expect(seekMarks([], null)).toEqual([])
    expect(chapterContents(tapeScenes.chapters).map(c => [c.title, c.detail])).toEqual([
      ['Chapter 1: Christmas morning', format.count(3, 'scene')],
      ['Chapter 2: Christmas dinner', format.count(2, 'scene')],
      ['Chapter 3: The evening in front of the television', format.count(1, 'scene')],
    ])
    expect(describeScenes({ ...tapeScenes, chapters: null })).toMatch(/; chapters still to come\.$/)
    expect(describeScenes({ ...tapeScenes, regrouping: true })).toMatch(/; grouping the chapters again by your marks\.$/)
  })

  it('says what a mark on a scene says, and where the chapters’ check stands', () => {
    expect(describeMark(true)).toBe('You started a chapter here')
    expect(describeMark(false)).toBe('You kept this with the chapter before')
    expect(describeMark(null)).toBeNull()
    expect(checkOf(tapeRunDone)).toEqual({ state: 'waiting' })
    expect(checkOf(tapeRunChecked)).toEqual({ state: 'done', at: tapeRunChecked.stages.at(-1)!.last!.at })
    expect(checkOf(tapeRunPartWay)).toBeNull() // still blocked behind the steps
  })

  it('says what the tape’s job is doing now', () => {
    const progress = { done: 4, total: 10, text: 'Find the faces', stage: 'faces', at: null }
    expect(describeJobNow({ state: 'running', attempts: 1, progress })).toBe('Find the faces')
    expect(describeJobNow({ state: 'running', attempts: 1, progress: null })).toBe('Starting')
    expect(describeJobNow({ state: 'queued', attempts: 0, progress: null })).toBe('Waiting for its turn')
    expect(describeJobNow({ state: 'queued', attempts: 2, progress: null })).toBe('Trying the failed step again shortly')
  })

  it('counts faces as a floor, and names scenes from one', () => {
    expect(describeFaces(null)).toBeNull()
    expect(describeFaces(0)).toBe('No faces')
    expect(describeFaces(3)).toBe(`Up to ${format.count(3, 'face')}`)
    expect(sceneName({ index: 0 })).toBe('Scene 1')
  })

  it('shows a tape 4:3 whatever its stored pixels, anything else as it is', () => {
    expect(aspectOf(initialSources[0])).toBe('4/3')
    expect(aspectOf(initialSources[1])).toBe('1920/1080')
    expect(aspectOf(initialSources[2])).toBeUndefined()
    expect(frameRate(initialSources[0])).toBe(25)
    expect(frameRate(initialSources[2])).toBeUndefined()
    expect(aspectOf({ ...initialSources[0], video: { ...initialSources[0].video!, height: 480 } })).toBe('4/3')
    expect(aspectOf({ ...initialSources[0], video: { ...initialSources[0].video!, height: 400 } })).toBe('720/400')
  })

  it('puts each phrase under the scene it starts in, with its words, doubt kept', () => {
    const groups = transcriptGroups(tapeTranscript, tapeScenes.scenes)
    expect(groups.map(g => g.title)).toEqual(['Scene 1', 'Scene 2', 'Scene 4', 'Scene 5', 'Scene 6'])
    expect(groups[0].phrases[0].words[0]).toEqual({ text: 'Is', start: 4, end: 4.4, confidence: 0.93 })
    const hiss = groups[4].phrases[0]
    expect(hiss.words).toEqual([{ text: 'Thank you.', start: 6000, end: 6004, doubtful: true }])
    const odd = transcriptGroups(
      {
        ...tapeTranscript,
        segments: [
          { start: 1, end: 2, text: 'mm', doubtful: true, words: [{ start: 1, end: 2, word: ' mm', probability: 0.9 }] },
          { start: 3, end: 4, text: 'yes', doubtful: false, words: [{ start: 3, end: 4, word: ' yes', probability: null }] },
        ],
      },
      tapeScenes.scenes,
    )
    expect(odd[0].phrases.map(p => p.words[0])).toEqual([
      { text: 'mm', start: 1, end: 2, doubtful: true },
      { text: 'yes', start: 3, end: 4 },
    ])
  })
})

describe('the jobs page', () => {
  it('names a job by what it does to which source', () => {
    expect(describeJob({ kind: 'workflow:tape', domain: 'tape:source:5' }, initialSources)).toBe('Analyse christmas-1996.mkv')
    expect(describeJob({ kind: 'workflow:tape', domain: 'tape:source:77' }, initialSources)).toBe('Analyse source 77')
    expect(describeJob({ kind: 'workflow:tape', domain: null }, initialSources)).toBe('Analyse a source')
    expect(describeJob({ kind: 'restore', domain: 'tape:source:5' }, initialSources)).toBe('restore (christmas-1996.mkv)')
    expect(describeJob({ kind: 'restore', domain: null }, [])).toBe('restore')
  })
  it('says what the queue is doing', () => {
    expect(describeQueue({ running: 1, queued: 2, done: 7 })).toBe('1 running, 2 waiting.')
    expect(describeQueue({ done: 1 })).toBe('Nothing to do: every job has finished.')
    expect(describeQueue({})).toBe('Nothing to do: every job has finished.')
    expect([isBusy(undefined), isBusy({ done: 3, failed: 1 }), isBusy({ queued: 1 }), isBusy({ running: 1 })]).toEqual([
      false,
      false,
      true,
      true,
    ])
  })
  it('says when the list is cut, and how to find the rest', () => {
    expect(describeMore({ items: Array(200), total: 1340 })).toBe(
      `Showing the newest 200 of ${format.count(1340, 'job')}. Choose Failed or Waiting to find older ones that need you.`,
    )
    expect(describeMore({ items: Array(200), total: null })).toBe(
      'Showing the newest 200. Choose Failed or Waiting to find older ones that need you.',
    )
  })
})

describe('reels', () => {
  it('reads a length as a clock or seconds', () => {
    expect(parseLength('2:00')).toBe(120)
    expect(parseLength(' 90 ')).toBe(90)
    expect(parseLength('1:02:30')).toBe(3750)
    expect(parseLength('0')).toBeNull()
    expect(parseLength('2m')).toBeNull()
    expect(parseLength('1:2:3:4')).toBeNull()
  })

  it('counts the reels and the ones waiting', () => {
    expect(describeReels([])).toBe('No reels yet.')
    expect(describeReels([{ proposals: 0 }])).toBe(`${format.count(1, 'reel')}.`)
    expect(describeReels([{ proposals: 1 }, { proposals: 0 }])).toBe(
      `${format.count(2, 'reel')}. ${format.count(1, 'reel')} has a version for you to accept.`,
    )
  })

  it('says which version is current and what waits, out of date apart', () => {
    expect(describeReel(tapeReel)).toBe(
      `Version 2 is current: 2:00 in ${format.count(12, 'clip')}. ${format.count(1, 'proposal')} to accept or reject.`,
    )
    expect(describeReel({ current: null, open: [], proposals: 0 })).toBe('No version is accepted yet.')
    expect(describeReel({ ...tapeReel, proposals: 0 })).toMatch(/1\sproposal out of date\.$/)
    expect(describeRevision(tapeReel.current as Revision)).toBe(
      `Version 2: 2:00 in ${format.count(12, 'clip')}, planned by baseline (seed 0), accepted by person.`,
    )
  })

  it('shows the version the URL names, else the current one, else the newest proposal', () => {
    expect(shownOf(tapeReel, '3')?.id).toBe(3)
    expect(shownOf(tapeReel, '99')?.id).toBe(2)
    expect(shownOf(tapeReel, '')?.id).toBe(2)
    expect(shownOf(sideAReel, '')?.id).toBe(5)
    expect(shownOf({ current: null, open: [] }, '')).toBeNull()
  })

  it('plays each clip from its tape’s browser copy, in seconds', () => {
    const [first] = editOf(clipsOf(2, 40, 600, 10))
    expect(first).toMatchObject({ src: '/api/sources/5/proxy', start: 40, end: 50, label: 'From 0:40 on the tape' })
    expect(aspectNumber(initialSources[0])).toBeCloseTo(4 / 3)
    expect(aspectNumber(undefined)).toBeCloseTo(16 / 9)
    expect(aspectNumber({ ...initialSources[0], video: null })).toBeCloseTo(16 / 9)
  })

  it('says what a render is doing in words', () => {
    const rev = tapeReel.current as Revision
    expect(describeRender(renderOf(1, rev, 'done'))).toBe(`Rendered to one file of ${format.bytes(182_400_000)}.`)
    expect(describeRender(renderOf(1, rev, 'failed'))).toMatch(/has changed since it was added/)
    expect(describeRender({ state: 'failed', error: null, bytes: null })).toBe('The render stopped.')
    expect(describeRender({ state: 'done', error: null, bytes: null })).toBe('Rendered to one file.')
    expect(describeRender({ state: 'cancelled', error: null, bytes: null })).toBe('The render was cancelled.')
    expect(describeRender({ state: 'running', error: null, bytes: null })).toMatch(/^Cutting/)
  })
})

describe('the people on a tape', () => {
  it('says who is named, what is left to answer and what was set aside', () => {
    expect(describePeople(tapePeople)).toBe(
      `${format.count(3, 'person', 'people')} named; ${format.count(4, 'track')} skipped; ${format.count(1, 'track')} not faces; ${format.count(9, 'track')} too small or unsure to ask about.`,
    )
    expect(describePeople({ ...tapePeopleNaming, people: [], skipped: 0, not_faces: 0, hidden: 0 })).toBe(
      `Nobody named yet; ${format.count(3, 'group')} of faces to answer.`,
    )
    expect(describePeople(peopleWaiting())).toBe('Faces are followed once the shots are found.')
  })

  it('tells a tape with no faces from one not followed yet or all answered', () => {
    expect(noFaces({ ...peopleWaiting(), waiting: null })).toBe(true)
    expect(noFaces(peopleWaiting())).toBe(false)
    expect(noFaces(tapePeople)).toBe(false)
    expect(noFaces({ ...peopleWaiting(), waiting: null, hidden: 2 })).toBe(false)
  })

  it('reads the naming gate from the run', () => {
    expect(namingOf(tapeRunNaming)).toBe('waiting')
    expect(namingOf(tapeRunDone)).toBe('done')
    expect(namingOf({ stages: [] })).toBeNull()
    expect(
      namingOf({ stages: tapeRunNaming.stages.map(s => (s.name === 'name_people' ? { ...s, state: 'blocked' as const } : s)) }),
    ).toBeNull()
  })

  it('names a person, or says who they are without one', () => {
    expect(personName({ id: 4, name: 'Uncle Pete' })).toBe('Uncle Pete')
    expect(personName({ id: 7, name: null })).toBe('Person 7')
    expect(describeGroup({ seconds: 252, first: 31 })).toBe('On screen for 4:12, first at 0:31')
    expect(faceLabel({ seconds: 96.5, start: 1210.4 }, 3)).toBe('Face 3, on screen for 1:36 from 20:10')
    expect(splitNote(0, 1)).toBe('One face in this group.')
    const g = groupOf([
      ['a', 1, 60, 10],
      ['b', 2, 20.5, 300],
    ])
    expect(remainOf(g, () => false)).toEqual(g)
    expect(remainOf(g, (t: string) => t === 'a')).toMatchObject({
      tracks: ['a', 'b'],
      seconds: 20.5,
      first: 300,
      members: [{ track: 'b' }],
    })
    expect(remainOf(g, () => true).members).toEqual([])
    expect(answeredNote({ answer: 'name', who: 'Ann' }, 3, true)).toBe('Named Ann.')
    expect(answeredNote({ answer: 'skip' }, 3, false)).toBe('Skipped a group of faces.')
    expect(answeredNote({ answer: 'skip' }, 2, true)).toBe('Skipped 2\u00a0faces.')
    expect(answeredNote({ answer: 'not-faces' }, 4, false)).toBe('Marked a group as not faces.')
    expect(answeredNote({ answer: 'not-faces' }, 1, true)).toBe('Marked 1\u00a0face as not faces.')
    expect(splitNote(0, 8)).toBe('No face is chosen: choose the faces your answer is for.')
    expect(splitNote(8, 8)).toMatch(/^Every face is chosen, so your answer is for the whole group\. Untick any/)
    expect(splitNote(1, 8)).toBe('Your answer is for the 1\u00a0chosen face; the other 7\u00a0faces stay in the group.')
  })

  it('lists the people in a scene', () => {
    expect(describeCast([{ id: 1, name: 'Tom', seconds: 3 }])).toBe('Tom')
    expect(
      describeCast([
        { id: 1, name: 'Tom', seconds: 3 },
        { id: 2, name: null, seconds: 2 },
        { id: 3, name: 'Ella', seconds: 1 },
      ]),
    ).toBe('Tom, someone unnamed and Ella')
  })
})

describe('the speakers tab', () => {
  it('says how far the marks go and which answer is closest', () => {
    expect(describeSpeakers(tapeSpeakersDraft)).toBe('A draft from answer A, not checked yet.')
    expect(describeSpeakers(tapeSpeakersMarked)).toBe(
      `${format.count(3, 'voice')} marked, checked from 0:00 to 0:32; answer A (pyannote-community-1) is closest, 0% wrong.`,
    )
    expect(describeSpeakers({ ...tapeSpeakersMarked, checked: null, comparing: 2 })).toMatch(
      /marked; answer A .*; 2\smodels still listening\.$/,
    )
    expect(describeSpeakers(speakersWaiting())).toBe('Strata-models has not answered yet.')
  })

  it('reads again only while models are being asked', () => {
    expect(followWhileComparing({ comparing: 2 })).toBe(5000)
    expect(followWhileComparing({ comparing: 0 })).toBe(false)
    expect(followWhileComparing(undefined)).toBe(false)
  })

  it('names an answer blind until the models are shown', () => {
    const [a] = tapeSpeakersDraft.answers
    expect(answerName({ ...a, model: null })).toBe(`A: ${format.count(3, 'voice')}`)
    expect(answerName(a)).toBe(`A: pyannote-community-1, ${format.count(3, 'voice')}`)
  })
})

describe('reelScope', () => {
  it('names the tape, or the whole project', () => {
    expect(reelScope(null)).toBe('A highlight reel of a tape')
    expect(reelScope({ source_id: 5, source_name: 'wedding.mp4' })).toBe('A highlight reel of wedding.mp4')
    expect(reelScope({ source_id: null, source_name: 'Whole project' })).toBe('A highlight reel across the whole project')
  })
})

describe('playerSource', () => {
  it('takes the tape of the reel, else of the first clip', () => {
    const tapes = [{ id: 1 }, { id: 2 }]
    expect(playerSource(tapes, 2, [{ source_id: 1 }])).toEqual({ id: 2 })
    expect(playerSource(tapes, null, [{ source_id: 1 }, { source_id: 2 }])).toEqual({ id: 1 })
    expect(playerSource(tapes, null, [])).toBeUndefined()
  })
})

describe('tapeChoice', () => {
  it('keeps All sources only while there is more than one tape', () => {
    expect(tapeChoice('all', [{ id: 1 }, { id: 2 }])).toBe('all')
    expect(tapeChoice('all', [{ id: 7 }])).toBe('7')
    expect(tapeChoice('all', [])).toBe('')
    expect(tapeChoice('', [{ id: 1 }, { id: 2 }])).toBe('1')
    expect(tapeChoice('2', [{ id: 1 }, { id: 2 }])).toBe('2')
  })
})

describe('describeProjectPeople', () => {
  it('counts the people and names the tapes not yet counted', () => {
    expect(describeProjectPeople({ people: [], waiting: [] })).toBe('Nobody is named yet.')
    const who = { id: 1, name: 'Ann', tracks: 3, seconds: 9, face: null, crop: null, tapes: [] }
    expect(describeProjectPeople({ people: [who], waiting: ['a.mkv', 'b.mkv'] }).replaceAll('\u00a0', ' ')).toBe(
      '1 person named; 2 tapes not counted yet (a.mkv, b.mkv).',
    )
    expect([seen(1), seen(4)]).toEqual(['once', '4 times'])
  })
})

describe('isProjectPeople', () => {
  it('matches only the People read of a project', () => {
    expect(isProjectPeople(keys.projectPeople(3))).toBe(true)
    expect([keys.project(3), keys.people(3), keys.projects, ['projects', 3, 'look']].map(k => isProjectPeople(k))).toEqual([
      false,
      false,
      false,
      false,
    ])
  })
})

describe('describeProjectSongs', () => {
  it('counts the songs and names the tapes not asked or without music', () => {
    const say = (f: Parameters<typeof describeProjectSongs>[0]) => describeProjectSongs(f).replaceAll('\u00a0', ' ')
    expect(say({ songs: [], not_asked: [], no_music: [] })).toBe('No songs found.')
    const song = { title: 'A', artist: 'B', url: null, seconds: 5, plays: [] }
    expect(say({ songs: [song], not_asked: ['a.mkv'], no_music: [] })).toBe('1 song; 1 tape not asked yet (a.mkv).')
    expect(say({ songs: [song, song], not_asked: [], no_music: ['c.mkv'] })).toBe('2 songs; 1 tape with no music split out (c.mkv).')
    expect(say({ songs: [], not_asked: ['a.mkv'], no_music: ['c.mkv'] })).toBe(
      'No songs found; 1 tape not asked yet (a.mkv), 1 tape with no music split out (c.mkv).',
    )
  })
})

describe('segment deletion and source grouping helpers', () => {
  it('describes trim_start, trim_end, split, and whole-video refusal', () => {
    expect(describeDeleteEffect(0, 25, 100)).toMatch(/Trims the start of this video to 0:25/)
    expect(describeDeleteEffect(75, 100, 100)).toMatch(/Trims the end of this video to 1:15/)
    expect(describeDeleteEffect(25, 70, 100)).toMatch(/Splits this video around 0:25–1:10 into two grouped parts/)
    expect(describeDeleteEffect(0, 100, 100)).toBeNull()
    expect(describeDeleteEffect(0, 25, null)).toBeNull()
  })

  it('collapses grouped sources into one row, handles null durations and missing runs, and keeps lone members single', () => {
    const a = { ...initialSources[0], id: 10, group_id: 1, duration: null }
    const b = { ...initialSources[1], id: 11, group_id: 1, duration: null }
    const c = { ...initialSources[2], id: 12, group_id: null }
    const lone = { ...initialSources[3], id: 13, group_id: 2 }
    const groups = [
      { id: 1, name: 'Grouped Tape', source_ids: [10, 11, 999] },
      { id: 2, name: 'Singleton', source_ids: [13] },
    ]
    const rows = buildSourceRows([a, b, c, lone], groups)
    expect(rows.map(r => r.key)).toEqual(['group:1', 'source:12', 'source:13'])
    expect(rows[0].kind).toBe('group')
    if (rows[0].kind === 'group') expect(rows[0].members.map(m => m.id)).toEqual([10, 11])
    expect(rowDuration(rows[0])).toBeNull()
    expect(rowSize(rows[0])).toBe(a.size + b.size)
    // Split parts sharing the same underlying path count the file size once
    const splitGroup = buildSourceRows(
      [
        { ...initialSources[0], id: 20, group_id: 3 },
        { ...initialSources[0], id: 21, group_id: 3 },
      ],
      [{ id: 3, name: 'Split', source_ids: [20, 21] }],
    )[0]
    expect(rowSize(splitGroup)).toBe(initialSources[0].size)
    expect(rowWorstRun(rows[0], new Map([[11, tapeRunDone]]))).toBe(tapeRunDone)
    expect(rowWorstRun(rows[0], null)).toBeNull()
  })
})
