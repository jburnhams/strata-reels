import { HttpResponse, http } from 'msw'
import { describe, expect, it, vi } from 'vitest'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

const TAPE = 'christmas-1996.mkv'

async function openOnTape() {
  const app = openApp('/projects/1?tab=timeline')
  await screen.findByRole('region', { name: 'Add from a tape' })
  await app.user.selectOptions(screen.getByRole('combobox', { name: 'Tape' }), TAPE)
  return app
}

describe('Timeline tab', () => {
  it('starts empty and says where to add from', async () => {
    openApp('/projects/1?tab=timeline')
    expect((await screen.findAllByText('Nothing on the timeline yet')).length).toBeGreaterThan(0)
    expect(await screen.findByText('Nothing saved yet')).toBeInTheDocument()
  })

  it('adds a scene as a group, saved as a revision listed in the history', async () => {
    const { user } = await openOnTape()
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    expect(mock.timelines[1]?.[0]?.doc.groups[0]?.name).toBe('Scene 1')
    const history = await screen.findByRole('grid', { name: /saved states/ })
    expect(await within(history).findByText('Added scene 1')).toBeInTheDocument()
    const urls: string[] = []
    server.use(
      http.get('*/api/projects/:id/timeline/still', ({ request }) => {
        urls.push(request.url)
        return new HttpResponse(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
          headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="tl.png"' },
        })
      }),
    )
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:tl-still')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    await user.click(screen.getByRole('button', { name: 'Export still' }))
    await waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(1))
    expect(urls).toEqual([expect.stringMatching(/\/api\/projects\/1\/timeline\/still\?at=0\.000$/)])
    createUrl.mockRestore()
    revokeUrl.mockRestore()
    clickSpy.mockRestore()
  })

  it('ungroups the selection and goes back to an earlier state', async () => {
    const { user } = await openOnTape()
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click((await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ }))[0]!)
    await user.click(screen.getByRole('button', { name: 'Ungroup' }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.groups).toEqual([]))
    await screen.findByText('Ungrouped')
    await user.click(await screen.findByRole('button', { name: /Go back to: Added scene 1/ }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.label).toBe('Went back to: Added scene 1'))
    expect(mock.timelines[1]?.at(-1)?.doc.groups).toHaveLength(1)
  })

  it('says so when another window saved first, and reads the timeline again', async () => {
    const { user } = await openOnTape()
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    server.use(
      http.post('*/api/projects/1/timeline/add', () =>
        HttpResponse.json({ detail: 'The timeline has changed since you loaded it: reload it and make the edit again.' }, { status: 409 }),
      ),
    )
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    expect(await screen.findByText('That edit was not saved')).toBeInTheDocument()
  })

  it('lists chapters and shots to add from', async () => {
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Chapters' }))
    expect(await screen.findByRole('grid', { name: 'Chapters of the tape' })).toBeInTheDocument()
    await user.click(screen.getByRole('radio', { name: 'Shots' }))
    expect(await screen.findByRole('grid', { name: 'Shots of the tape' })).toBeInTheDocument()
  })

  it('moves a group together and ungroups it', async () => {
    const { user } = await openOnTape()
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    const last = () => mock.timelines[1]?.at(-1)
    const member = (await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ }))[0]!
    await user.click(member)
    await user.keyboard('{Control>}{ArrowRight}{/Control}')
    await waitFor(() => expect(last()?.label).toBe('Moved a group'))
    expect(Number(last()?.doc.shots[0]?.at)).toBeGreaterThan(0)
    await user.click(screen.getByRole('button', { name: 'Ungroup' }))
    await waitFor(() => expect(last()?.label).toBe('Ungrouped'))
  })

  it('moves a shot alone and trims it at either end', async () => {
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const list = await screen.findByRole('grid', { name: 'Shots of the tape' })
    for (const n of [1, 2]) {
      await user.click(within(list).getByRole('button', { name: `Add shot Shot ${n}` }))
      await waitFor(() => expect(mock.timelines[1]?.length).toBe(n))
    }
    const last = () => mock.timelines[1]?.at(-1)
    const shots = () => screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })
    ;(await shots()).at(-1)!.focus()
    await user.keyboard('{Alt>}{ArrowRight}{/Alt}')
    await waitFor(() => expect(last()?.label).toBe('Trimmed a shot'))
    ;(await shots()).at(-1)!.focus()
    await user.keyboard('{Alt>}{Shift>}{ArrowRight}{/Shift}{/Alt}')
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(4))
    ;(await shots()).at(-1)!.focus()
    await user.keyboard('{Control>}{ArrowRight}{/Control}')
    await waitFor(() => expect(last()?.label).toBe('Moved a shot'))
  }, 30_000)

  it('groups two shots by hand', async () => {
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const list = await screen.findByRole('grid', { name: 'Shots of the tape' })
    for (const n of [1, 2]) {
      await user.click(within(list).getByRole('button', { name: `Add shot Shot ${n}` }))
      await waitFor(() => expect(mock.timelines[1]?.length).toBe(n))
    }
    const last = () => mock.timelines[1]?.at(-1)
    const [a, b] = await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })
    await user.click(a!)
    await user.keyboard('{Control>}')
    await user.click(b!)
    await user.keyboard('{/Control}')
    await user.click(screen.getByRole('button', { name: 'Group selection' }))
    await waitFor(() => expect(last()?.doc.groups[0]?.how).toBe('manual'))
  }, 30_000)

  it('deletes a selected group and a lone shot, each as its own saved edit', async () => {
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const shotsTable = await screen.findByRole('grid', { name: 'Shots of the tape' })
    await user.click(within(shotsTable).getByRole('button', { name: 'Add shot Shot 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click(await screen.findByRole('radio', { name: 'Scenes' }))
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(2))
    const all = await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })
    expect(all).toHaveLength(7) // the lone shot and the scene's six
    await user.click(all[0]!)
    await user.keyboard('{Control>}')
    await user.click(all.at(-1)!)
    await user.keyboard('{/Control}')
    await user.click(screen.getByRole('button', { name: 'Delete selection' }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots).toEqual([]))
    expect(mock.timelines[1]?.length).toBe(4)
  }, 15_000)

  it("refuses a move onto another shot with the server's sentence", async () => {
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const shotsTable = await screen.findByRole('grid', { name: 'Shots of the tape' })
    await user.click(within(shotsTable).getByRole('button', { name: 'Add shot Shot 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click(within(shotsTable).getByRole('button', { name: 'Add shot Shot 2' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(2))
    const [first] = await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })
    first!.focus()
    await user.keyboard('{Control>}{ArrowRight}{/Control}')
    expect(await screen.findByText(/would play at the same moment/)).toBeInTheDocument()
  }, 30_000)

  it('names a shot of a tape that has left the project, and fits the timeline to the view', async () => {
    mock.timelines[1] = [
      {
        id: 1,
        label: 'Added scene 1',
        created: '2026-12-08T12:00:00Z',
        doc: {
          version: 1,
          seq: 1,
          groups: [],
          shots: [{ id: 's1', source_id: 999, start: '0', end: '5', at: '0', gain_db: 0, stems: [] }],
        },
      },
    ]
    const { user } = openApp('/projects/1?tab=timeline')
    expect(await screen.findByRole('button', { name: /Tape 999 from 0:00/ })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Fit to view' }))
  })

  it('deletes just a group when no lone shot is chosen', async () => {
    const { user } = await openOnTape()
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click((await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ }))[0]!)
    await user.click(screen.getByRole('button', { name: 'Delete selection' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(2))
    expect(mock.timelines[1]?.at(-1)?.doc.shots).toEqual([])
  })

  it('says what is missing for a project with no tapes and for a tape with no chapters yet', async () => {
    const { user } = openApp('/projects/1?tab=timeline')
    await screen.findByRole('region', { name: 'Add from a tape' })
    const other = within(screen.getByRole('combobox', { name: 'Tape' }))
      .getAllByRole('option')
      .find(o => o.textContent !== TAPE)
    await user.selectOptions(screen.getByRole('combobox', { name: 'Tape' }), other!)
    await user.click(await screen.findByRole('radio', { name: 'Chapters' }))
    expect(await screen.findByText('No chapters yet')).toBeInTheDocument()
  })

  it('says to add footage first when the project has no tapes', async () => {
    mock.projects[0]!.sourceIds = []
    openApp('/projects/1?tab=timeline')
    expect(await screen.findByText('No tapes yet')).toBeInTheDocument()
  })

  it('plays the stems a shot is given in sub-lanes, muted when asked, and edits them with the shot', async () => {
    mock.stems[5] = {
      has_audio: true,
      ready: true,
      model: 'bandit-v2-multi',
      duration: 100,
      sample_rate: 48000,
      stems: [
        { name: 'speech', label: 'Speech', url: '/s', level_db: -14 },
        { name: 'music', label: 'Music', url: '/m', level_db: -20 },
      ],
      speakers_ready: true,
      speaker_stems_key: 'spk1',
      speakers_degraded: false,
      speaker_tracks: [{ name: 'speaker:S1', label: 'S1', url: '/api/sources/5/stems/file/speaker%3AS1?v=spk1', level_db: null }],
      identities: [],
      turns: [],
      turns_stale: false,
      has_turns: false,
      separating: false,
      extracting_speakers: false,
    }
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const list = await screen.findByRole('grid', { name: 'Shots of the tape' })
    await user.click(within(list).getByRole('button', { name: 'Add shot Shot 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click(await screen.findByRole('button', { name: /christmas-1996\.mkv from/ }))
    await user.click(await screen.findByRole('checkbox', { name: 'Speech' }))
    await user.click(screen.getByRole('checkbox', { name: 'Music' }))
    await user.click(screen.getByRole('checkbox', { name: 'Music' }))
    screen.getByRole('slider', { name: 'Level of Speech' }).focus()
    await user.keyboard('{ArrowRight}{ArrowLeft}')
    await user.click(screen.getByRole('switch', { name: 'Mute Speech' }))
    await user.click(screen.getByRole('button', { name: 'Apply sound' }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toEqual([{ stem: 'speech', gain_db: 0, mute: true }]))
    // The stem has its own sub-lane under the shot (collapsed by default); unfolding reveals its bar, which chooses the shot.
    expect(screen.queryByRole('button', { name: /Speech \(muted\)/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Unfold Video' }))
    const bar = await screen.findByRole('button', { name: /Speech \(muted\)/ })
    await user.click(bar)
    expect(screen.getByRole('region', { name: 'Sound of the chosen shot' })).toBeInTheDocument()
    // A stem is not moved on its own.
    const before = mock.timelines[1]?.length
    bar.focus()
    await user.keyboard('{Control>}{ArrowRight}{/Control}')
    expect(mock.timelines[1]?.length).toBe(before)
    // Back to the mix.
    await user.click(screen.getByRole('checkbox', { name: 'Speech' }))
    await user.click(await screen.findByRole('button', { name: 'Apply sound' }, { timeout: 4000 }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toEqual([]))
  }, 30_000)

  it('stacks all video and audio sources onto their own lanes and lets an audio track be added alone', async () => {
    const audioId = 99
    const unknownAudioId = 100
    mock.sources.push(
      {
        id: audioId,
        name: 'jingle bells.mp3',
        kind: 'audio',
        path: '/music/jingle bells.mp3',
        size: 1_000_000,
        duration: 105.6,
        video: null,
        added: '2026-12-10T09:00:00Z',
        clip_start: null,
        clip_end: null,
        clip_start_frame: null,
        clip_end_frame: null,
        group_id: null,
      },
      {
        id: unknownAudioId,
        name: 'pending.mp3',
        kind: 'audio',
        path: '/music/pending.mp3',
        size: 1000,
        duration: null,
        video: null,
        added: '2026-12-10T09:00:00Z',
        clip_start: null,
        clip_end: null,
        clip_start_frame: null,
        clip_end_frame: null,
        group_id: null,
      },
    )
    mock.projects[0]!.sourceIds.push(audioId, unknownAudioId)

    const { user } = await openOnTape()
    // Select an audio source with unknown duration first, then the probed audio track.
    await user.selectOptions(screen.getByRole('combobox', { name: 'Tape' }), String(unknownAudioId))
    expect(await screen.findByText('Audio track')).toBeInTheDocument()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Tape' }), String(audioId))
    await user.click(await screen.findByRole('button', { name: 'Add audio track' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    expect(mock.timelines[1]?.at(-1)?.doc.shots[0]).toMatchObject({ source_id: audioId, domain: 'audio' })

    // "Add all sources" stacks every playable video and audio source onto its own lane at 0:00.
    await user.click(screen.getByRole('button', { name: 'Add all sources' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(2))
    const shots = mock.timelines[1]?.at(-1)?.doc.shots ?? []
    expect(shots.some(s => s.domain === 'audio' && s.lane === 1)).toBe(true)
    expect(shots.some(s => (s.domain ?? 'video') === 'video' && (s.lane ?? 0) === 0)).toBe(true)

    // "Align to jingle bells.mp3" runs alignment, moves shots for pre-roll, and displays the per-clip alignment report.
    await user.click(await screen.findByRole('button', { name: 'Align to jingle bells.mp3' }))
    expect(await screen.findByText('Aligned to jingle bells.mp3')).toBeInTheDocument()
    expect(screen.getByText(/-5\.00s \(gcc-phat, score 42\)/)).toBeInTheDocument()
    expect(screen.getByText(/\+1\.50s \(gcc-phat, score 42, speed 0\.9982x, 8 sync pts\)/)).toBeInTheDocument()
    expect(screen.getByText(/no confident audio match found/)).toBeInTheDocument()
    expect(screen.getAllByText(/unchanged/).length).toBeGreaterThan(0)
    const alignedRef = mock.timelines[1]?.at(-1)?.doc.shots.find(s => s.source_id === audioId)
    expect(alignedRef?.at).toBe('5')

    // Any subsequent edit clears the stale alignment report banner.
    await user.click(await screen.findByRole('button', { name: 'Add all sources' }, { timeout: 4000 }))
    await waitFor(() => expect(screen.queryByText('Aligned to jingle bells.mp3')).not.toBeInTheDocument())
  })

  it('shows a no-match banner when alignment finds no confident audio match', async () => {
    const audioId = 101
    const clipId = 102
    mock.sources.push(
      {
        id: audioId,
        name: 'jingle bells.mp3',
        kind: 'audio',
        path: '/music/jingle bells.mp3',
        size: 1_000_000,
        duration: 105.6,
        video: null,
        added: '2026-12-10T09:00:00Z',
        clip_start: null,
        clip_end: null,
        clip_start_frame: null,
        clip_end_frame: null,
        group_id: null,
      },
      {
        id: clipId,
        name: 'unmatched-clip.mp4',
        kind: 'video',
        path: '/video/unmatched-clip.mp4',
        size: 1_000_000,
        duration: 30,
        video: { codec: 'h264', field_order: null, height: 1080, rate: '30', width: 1920 },
        added: '2026-12-10T09:00:00Z',
        clip_start: null,
        clip_end: null,
        clip_start_frame: null,
        clip_end_frame: null,
        group_id: null,
      },
    )
    mock.projects[0]!.sourceIds = [audioId, clipId]

    const { user } = openApp('/projects/1?tab=timeline')
    await screen.findByRole('region', { name: 'Add from a tape' })
    await user.click(screen.getByRole('button', { name: 'Add all sources' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click(await screen.findByRole('button', { name: 'Align to jingle bells.mp3' }))
    expect(await screen.findByText('No confident match to jingle bells.mp3')).toBeInTheDocument()
    // No-op alignment does not save a spurious revision.
    expect(mock.timelines[1]?.length).toBe(1)
  })

  it('says there are no stems yet for a tape that has not been split', async () => {
    const { user } = await openOnTape()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const list = await screen.findByRole('grid', { name: 'Shots of the tape' })
    await user.click(within(list).getByRole('button', { name: 'Add shot Shot 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click(await screen.findByRole('button', { name: /christmas-1996\.mkv from/ }))
    expect(await screen.findByText('No stems yet')).toBeInTheDocument()
  }, 15_000)

  it('lists a stem the shot plays that the tape no longer has, so it can be taken off', async () => {
    mock.timelines[1] = [
      {
        id: 1,
        label: 'Added shot 1',
        created: '2026-12-08T12:00:00Z',
        doc: {
          version: 1,
          seq: 1,
          groups: [],
          shots: [
            { id: 's1', source_id: 5, start: '0', end: '5', at: '0', gain_db: 0, stems: [{ stem: 'speaker:S1', gain_db: 0, mute: false }] },
          ],
        },
      },
    ]
    const { user } = openApp('/projects/1?tab=timeline')
    await user.click(await screen.findByRole('button', { name: /christmas-1996\.mkv from/ }))
    await user.click(await screen.findByRole('checkbox', { name: /Voice S1 \(not on the tape now\)/ }))
    await user.click(screen.getByRole('button', { name: 'Apply sound' }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toEqual([]))
  })

  it('goes back and clears the choice, and stops deleting when a request is refused', async () => {
    const { user } = await openOnTape()
    const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
    await user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
    await user.click((await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ }))[0]!)
    server.use(http.post('*/api/projects/1/timeline/edit', () => HttpResponse.json({ detail: 'the timeline is locked' }, { status: 400 })))
    await user.click(screen.getByRole('button', { name: 'Delete selection' }))
    expect(await screen.findByText(/locked/)).toBeInTheDocument()
    expect(mock.timelines[1]?.length).toBe(1)
  })

  function setupMultiCam() {
    const audioId = 905
    const cam2Id = 906
    mock.sources.push(
      {
        id: audioId,
        name: 'jingle.mp3',
        kind: 'audio',
        path: '/music/jingle.mp3',
        size: 1_000_000,
        duration: 60,
        video: null,
        added: '2026-12-10T09:00:00Z',
        clip_start: null,
        clip_end: null,
        clip_start_frame: null,
        clip_end_frame: null,
        group_id: null,
      },
      {
        id: cam2Id,
        name: 'cam2.mp4',
        kind: 'video',
        path: '/video/cam2.mp4',
        size: 2_000_000,
        duration: 60,
        video: { codec: 'h264', field_order: null, height: 1080, rate: '30', width: 1920 },
        added: '2026-12-10T09:00:00Z',
        clip_start: null,
        clip_end: null,
        clip_start_frame: null,
        clip_end_frame: null,
        group_id: null,
      },
    )
    mock.projects[0]!.sourceIds = [5, cam2Id, audioId]
    mock.stems[5] = {
      has_audio: true,
      ready: true,
      model: 'bandit-v2-multi',
      duration: 60,
      sample_rate: 48000,
      stems: [{ name: 'speech', label: 'Speech', url: '/api/sources/5/stems/file/speech?v=aud1', level_db: -14.2 }],
      speakers_ready: true,
      speaker_stems_key: 'spk1',
      speakers_degraded: false,
      speaker_tracks: [{ name: 'speaker:S1', label: 'S1', url: '/api/sources/5/stems/file/speaker%3AS1?v=spk1', level_db: null }],
      identities: [],
      turns: [],
      turns_stale: false,
      has_turns: false,
      separating: false,
      extracting_speakers: false,
    }
    mock.timelines[1] = [
      {
        id: 1,
        label: 'Multi-cam',
        created: '2026-12-10T10:00:00Z',
        doc: {
          version: 1,
          seq: 3,
          groups: [],
          shots: [
            { id: 'v1', source_id: 5, lane: 0, start: '0', end: '10', at: '0', gain_db: 0, stems: [] },
            { id: 'v2', source_id: cam2Id, lane: 1, start: '0', end: '10', at: '0', gain_db: 0, stems: [] },
            { id: 'a1', source_id: audioId, lane: 0, domain: 'audio', start: '0', end: '10', at: '0', gain_db: 0, stems: [] },
          ],
        },
      },
    ]
  }

  it('switches the live preview camera and toggles video lane visibility', async () => {
    setupMultiCam()
    const cwSpy = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1000)
    try {
      const { user } = openApp('/projects/1?tab=timeline')
      expect(await screen.findByRole('button', { name: 'Play preview' })).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: 'Show cam2.mp4' }))
      expect(screen.getByText('Video 2: cam2.mp4')).toBeInTheDocument()
      // Pressing Show again toggles back to Auto (top visible video)
      await user.click(screen.getByRole('button', { name: 'Show cam2.mp4' }))
      expect(screen.getByText(`Video 1: ${TAPE}`)).toBeInTheDocument()

      // Manual zoom in/out, keyboard zoom on the timeline, and Fit to view (with non-zero measured width)
      const tl = screen.getByRole('group', { name: 'Project timeline' })
      const barWidth = () => {
        const bars = Array.from(tl.querySelectorAll<HTMLElement>('[style*="px"]'))
        const widths = bars.map(b => parseFloat(b.style.width)).filter(n => Number.isFinite(n) && n > 0)
        return widths[0] ?? 0
      }
      const fitWidth = barWidth()
      expect(fitWidth).toBeGreaterThan(0)
      await user.click(screen.getByRole('button', { name: 'Zoom in' }))
      const zoomedInWidth = barWidth()
      expect(zoomedInWidth).toBeGreaterThan(fitWidth)
      await user.click(screen.getByRole('button', { name: 'Zoom out' }))
      expect(barWidth()).toBeLessThan(zoomedInWidth)
      const { fireEvent } = await import('@testing-library/react')
      fireEvent.keyDown(tl, { key: '+' })
      expect(barWidth()).toBeGreaterThan(fitWidth)
      await user.click(screen.getByRole('button', { name: 'Fit to view' }))
      expect(barWidth()).toBe(fitWidth)

      await user.click(screen.getByRole('button', { name: `Disable video on Video 1 · ${TAPE}` }))
      await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.video_mute).toBe(true))
      await user.click(await screen.findByRole('button', { name: `Enable video on Video 1 · ${TAPE}` }))
      await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.video_mute).toBeUndefined())
    } finally {
      cwSpy.mockRestore()
    }
  })

  it('toggles grouped main audio and stem sub-lanes under a video lane', async () => {
    setupMultiCam()
    const { user } = openApp('/projects/1?tab=timeline')
    const unfold = await screen.findByRole('button', { name: `Unfold Video 1 · ${TAPE}` })
    const tl = screen.getByRole('group', { name: 'Project timeline' })
    expect(within(tl).queryByText(/Speech/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: `Enable Speech on Video 1 · ${TAPE}` })).not.toBeInTheDocument()
    await user.click(unfold)
    expect(await screen.findByRole('button', { name: `Enable Speech on Video 1 · ${TAPE}` })).toBeInTheDocument()
    expect(within(tl).getByText('Main audio')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: `Mute main audio on Video 1 · ${TAPE}` }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.mute).toBe(true))
    await user.click(await screen.findByRole('button', { name: `Enable main audio on Video 1 · ${TAPE}` }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.mute).toBe(false))

    await user.click(screen.getByRole('button', { name: `Enable Speech on Video 1 · ${TAPE}` }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toEqual([{ stem: 'speech', gain_db: 0, mute: false }]))
    await user.click(await screen.findByRole('button', { name: `Disable Speech on Video 1 · ${TAPE}` }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toEqual([{ stem: 'speech', gain_db: 0, mute: true }]))

    // Folding collapses the sub-lanes back away
    await user.click(screen.getByRole('button', { name: `Fold Video 1 · ${TAPE}` }))
    expect(screen.queryByRole('button', { name: `Enable Speech on Video 1 · ${TAPE}` })).not.toBeInTheDocument()
  })

  it('toggles mute on a standalone audio lane', async () => {
    setupMultiCam()
    const { user } = openApp('/projects/1?tab=timeline')
    await user.click(await screen.findByRole('button', { name: 'Mute Audio · jingle.mp3' }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[2]?.mute).toBe(true))
    await user.click(await screen.findByRole('button', { name: 'Enable Audio · jingle.mp3' }))
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[2]?.mute).toBe(false))
  })

  it('mixes backing-track subtraction and master audio volume in real time', async () => {
    const { fireEvent } = await import('@testing-library/react')
    setupMultiCam()
    openApp('/projects/1?tab=timeline')
    const subSlider = await screen.findByRole('slider', { name: 'Subtract jingle.mp3 from videos' })
    const volSlider = screen.getByRole('slider', { name: 'jingle.mp3 volume' })

    fireEvent.change(subSlider, { target: { value: '75' } })
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.subtract_audio).toEqual({ reference_shot_id: 'a1', amount: 0.75 }))
    expect(screen.getByText('75%')).toBeInTheDocument()

    fireEvent.change(volSlider, { target: { value: '3' } })
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[2]?.gain_db).toBe(3))
    expect(screen.getAllByText('+3 dB').length).toBeGreaterThan(0)
  })

  it('provides per-video, per-stem, and per-audio-track volume sliders and Normalise checkboxes with video-only default', async () => {
    const { fireEvent } = await import('@testing-library/react')
    setupMultiCam()
    const { user } = openApp('/projects/1?tab=timeline')

    // Groups are collapsed by default; unfold Video 1 to access its Main audio and stem controls
    await user.click(await screen.findByRole('button', { name: `Unfold Video 1 · ${TAPE}` }))
    // By default, video-level Main audio Normalise is checked, while stem and standalone audio Normalise are unchecked
    const v1Norm = await screen.findByRole('checkbox', { name: `Normalise main audio on Video 1 · ${TAPE}` })
    const a1Norm = screen.getByRole('checkbox', { name: 'Normalise Audio · jingle.mp3' })
    const speechNorm = await screen.findByRole('checkbox', { name: `Normalise Speech on Video 1 · ${TAPE}` })
    expect(v1Norm).toBeChecked()
    expect(a1Norm).not.toBeChecked()
    expect(speechNorm).not.toBeChecked()

    // Adjust per-video main audio volume (two rapid drags to cover stale-generation guard) & toggle its Normalise checkbox
    const v1Vol = screen.getByRole('slider', { name: `Main audio volume on Video 1 · ${TAPE}` })
    fireEvent.change(v1Vol, { target: { value: '-2' } })
    fireEvent.change(v1Vol, { target: { value: '-4' } })
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.gain_db).toBe(-4))
    await user.click(v1Norm)
    await waitFor(() => expect((mock.timelines[1]?.at(-1)?.doc.shots[0] as Record<string, unknown>)?.normalize).toBe(false))

    // Adjust per-stem volume & toggle its Normalise checkbox
    fireEvent.change(screen.getByRole('slider', { name: `Speech volume on Video 1 · ${TAPE}` }), { target: { value: '6' } })
    await waitFor(() =>
      expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toContainEqual(expect.objectContaining({ stem: 'speech', gain_db: 6 })),
    )
    await user.click(speechNorm)
    await waitFor(() =>
      expect(mock.timelines[1]?.at(-1)?.doc.shots[0]?.stems).toContainEqual(expect.objectContaining({ stem: 'speech', normalize: true })),
    )

    // Adjust standalone audio lane volume & toggle its Normalise checkbox
    fireEvent.change(screen.getByRole('slider', { name: 'Volume on Audio · jingle.mp3' }), { target: { value: '-6' } })
    await waitFor(() => expect(mock.timelines[1]?.at(-1)?.doc.shots[2]?.gain_db).toBe(-6))
    await user.click(a1Norm)
    await waitFor(() => expect((mock.timelines[1]?.at(-1)?.doc.shots[2] as Record<string, unknown>)?.normalize).toBe(true))
  }, 15_000)

  it('loads the visionmixer plan and renders multi-cam tiles in preview when a visionmixer filter is present', async () => {
    setupMultiCam()
    const head = mock.timelines[1]?.at(-1)
    if (head) {
      head.doc.filters = [
        {
          id: 'fx-vm',
          kind: 'visionmixer',
          domain: 'picture',
          lane: 0,
          at: '0',
          length: '10',
          seed: 0,
          params: { cut_rate: 1, normalize_scores: true },
        },
      ]
    }
    openApp('/projects/1?tab=timeline')
    expect(await screen.findByText('Vision mixer · 120 BPM · 2 cams')).toBeInTheDocument()
  })
})
