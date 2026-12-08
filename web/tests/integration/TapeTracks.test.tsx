import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { scenesPartWay } from '../../src/mocks/handlers'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

// The tape page's Tracks tab: the separated stems at the level a person is listening to (the whole video, a chapter, a
// scene or a cut), the voices that speak there, and assigning a voice to a person for the whole tape.

const stems = {
  has_audio: true,
  ready: true,
  model: 'bandit-v2-multi',
  duration: 10_812.4,
  sample_rate: 48000,
  stems: [
    { name: 'speech', label: 'Speech', url: '/api/sources/5/stems/file/speech?v=aud1', level_db: -14.2 },
    { name: 'music', label: 'Music', url: '/api/sources/5/stems/file/music?v=aud1', level_db: -22.5 },
    { name: 'sfx', label: 'Sound effects', url: '/api/sources/5/stems/file/sfx?v=aud1', level_db: -28.0 },
    { name: 'residual', label: 'Residual', url: '/api/sources/5/stems/file/residual?v=aud1', level_db: -38.4 },
  ],
  speakers_ready: true,
  speaker_stems_key: 'spk1',
  speakers_degraded: false,
  speaker_tracks: [
    { name: 'speaker:S1', label: 'S1', url: '/api/sources/5/stems/file/speaker%3AS1?v=spk1', level_db: null },
    { name: 'speaker:S2', label: 'S2', url: '/api/sources/5/stems/file/speaker%3AS2?v=spk1', level_db: null },
  ],
  identities: [],
  // S1 speaks in scene 1, S2 much later, so choosing a level can hide a voice.
  turns: [
    { start: 10, end: 30, speaker: 'S1', level: 1 },
    { start: 6000, end: 6020, speaker: 'S2', level: 1 },
  ],
  turns_stale: false,
  has_turns: true,
  separating: false,
  extracting_speakers: false,
}

// The stems' peaks at a steady loud level, so every turn is loud (a quiet turn is dropped from the links; see loudTurns).
const loudPeaks = () =>
  server.use(
    http.get('*/api/sources/:id/stems/peaks/*', () =>
      HttpResponse.json({ seconds: 10_812.4, min: Array(2000).fill(-0.8), max: Array(2000).fill(0.8) }),
    ),
  )

describe('audio tracks for a part of the tape', () => {
  it('plays every stem for the whole video and assigns a voice to a person across the tape', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks')

    expect(await screen.findByRole('heading', { name: 'Audio tracks' })).toBeInTheDocument()
    expect(
      screen.getByText('Separated with bandit-v2-multi; every track plays only the chosen part (0:00 to 3:00:12).'),
    ).toBeInTheDocument()
    expect(await screen.findByRole('group', { name: 'Play S1 in whole video' })).toBeInTheDocument()
    expect(screen.getByRole('group', { name: 'Play S2 in whole video' })).toBeInTheDocument()
    expect(screen.getByRole('group', { name: 'Play Speech in whole video' })).toBeInTheDocument()
    expect(screen.getByRole('group', { name: 'Play Residual in whole video' })).toBeInTheDocument()

    const person = screen.getByRole('combobox', { name: 'Person for S1' })
    expect(
      within(person)
        .getAllByRole('option')
        .map(o => o.textContent),
    ).toContain('Tom')
    await user.selectOptions(person, '2')
    expect(await screen.findByText('Assigned to Tom')).toBeInTheDocument()
    await waitFor(() => expect(mock.stems[5].identities).toEqual([{ speaker: 'S1', identity_id: 2, name: 'Tom' }]))
    expect(screen.getByText('Tom (S1)')).toBeInTheDocument()
  })

  it('draws each voice over the whole tape, with where it speaks as spans', async () => {
    mock.stems[5] = structuredClone(stems)
    openApp('/sources/5?view=tracks')

    // The waveform is the server's peaks of the voice's stem; its spans are the turns of that voice.
    expect(await screen.findByRole('slider', { name: 'Sound of S1 over the tape' }, { timeout: 8000 })).toBeInTheDocument()
    // The turns are spans once the voice's peaks are read, and the spans' list is named on the waveform.
    await waitFor(() => {
      const spans = within(screen.getAllByRole('list', { name: 'Spans' })[0]).getAllByRole('listitem')
      expect(spans.length).toBeGreaterThan(0)
      expect(spans[0]).toHaveTextContent('Speaks at')
    })
  })

  it("jumps a voice's own player to its turn, from its list, not the tape's", async () => {
    mock.stems[5] = structuredClone(stems)
    loudPeaks()
    const { user } = openApp('/sources/5?view=tracks')
    const player = (await screen.findByRole('group', { name: 'Play S1 in whole video' }, { timeout: 8000 })).querySelector('audio')
    expect(player).not.toBeNull()
    // The turns are listed beneath the waveform, in a scrollable list of their own.
    // The list is there once the voice's peaks are read: only the loud turns are listed.
    expect(await screen.findByRole('list', { name: 'Where S1 speaks' })).toBeInTheDocument()
    // jsdom loads no media: report the file as ready, so a seek moves the element now rather than when it loads.
    Object.defineProperty(player, 'readyState', { value: 4 })
    await user.click(await screen.findByRole('button', { name: 'Speaks at 0:10 to 0:30' }))
    await waitFor(() => expect(player!.currentTime).toBe(10))
    // The voice's waveform seeks that player too: an arrow key moves its playhead 5 seconds on from the turn.
    screen.getByRole('slider', { name: 'Sound of S1 over the tape' }).focus()
    await user.keyboard('{ArrowRight}')
    await waitFor(() => expect(player!.currentTime).toBe(15))
  })

  it('jumps a voice out of the chosen part to a turn outside it, and plays the whole voice from there', async () => {
    loudPeaks()
    mock.stems[5] = {
      ...structuredClone(stems),
      turns: [...stems.turns, { start: 6000, end: 6020, speaker: 'S1', level: 1 }, { start: 7000, end: 7020, speaker: 'S1', level: 1 }],
    }
    const { user } = openApp('/sources/5?view=tracks')
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Part of the tape' }), 'scene:0')
    const player = (await screen.findByRole('group', { name: 'Play S1 in scene 1' })).querySelector('audio')
    Object.defineProperty(player, 'readyState', { value: 4 })
    // The turn is in the list, outside scene 1: the part's window would send the seek back to the scene's start.
    await user.click(await screen.findByRole('button', { name: /^Speaks at 1:40/ }))
    await waitFor(() => expect(player!.currentTime).toBe(6000))
    // A second jump out of the part, once the window is gone, seeks too.
    await user.click(await screen.findByRole('button', { name: /^Speaks at 1:56/ }))
    await waitFor(() => expect(player!.currentTime).toBe(7000))
  })

  it('draws each separated stem with its own waveform and the zoom controls', async () => {
    mock.stems[5] = structuredClone(stems)
    loudPeaks()
    openApp('/sources/5?view=tracks')
    expect(await screen.findByRole('slider', { name: 'Sound of Speech over the tape' }, { timeout: 8000 })).toBeInTheDocument()
    // Every waveform has its zoom controls, the stems and the voices as well as the tape's own sound.
    for (const name of ['Speech', 'Music', 'Sound effects', 'Residual', 'S1', 'S2']) {
      expect(await screen.findByRole('button', { name: `Zoom in Sound of ${name} over the tape` })).toBeInTheDocument()
    }
  })

  it('shows only the voices that speak in the chosen scene', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks')
    const part = await screen.findByRole('combobox', { name: 'Part of the tape' })
    expect(
      within(part)
        .getAllByRole('option')
        .map(o => o.textContent),
    ).toContain('Scene 1')

    await user.selectOptions(part, 'scene:0')
    expect(await screen.findByRole('group', { name: 'Play S1 in scene 1' })).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Play S2 in scene 1' })).toBeNull()
    expect(screen.getByText('0:20 in scene 1')).toBeInTheDocument()

    await user.selectOptions(part, 'scene:5')
    expect(await screen.findByRole('group', { name: 'Play S2 in scene 6' })).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Play S1 in scene 6' })).toBeNull()

    await user.selectOptions(part, 'scene:2')
    expect(await screen.findByText('No speaker tracks in this part of the tape.')).toBeInTheDocument()
  })

  it("leaves out a turn that is quiet next to its voice's loudest moment", async () => {
    // A turn at a tenth of the voice's loudest sound is breath or room noise: it is not a "Speaks at" to jump to.
    mock.stems[5] = {
      ...structuredClone(stems),
      turns: [...stems.turns, { start: 6000, end: 6020, speaker: 'S1', level: 0.05 }],
    }
    const { user } = openApp('/sources/5?view=tracks')
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Part of the tape' }), 'video')
    const s1 = await screen.findByRole('list', { name: 'Where S1 speaks' })
    expect(within(s1).queryByRole('button', { name: /^Speaks at 1:40/ })).toBeNull()
    expect(within(s1).getByRole('button', { name: /^Speaks at 0:10/ })).toBeInTheDocument()
  })

  it('draws a waveform for each separated stem, beside its player', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks')
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Part of the tape' }), 'video')
    expect(await screen.findByRole('slider', { name: 'Sound of Speech over the tape' })).toBeInTheDocument()
    expect(await screen.findByRole('slider', { name: 'Sound of Music over the tape' })).toBeInTheDocument()
    // The stem's waveform seeks that stem's own player, not the tape's.
    const player = (await screen.findByRole('group', { name: 'Play Speech in whole video' })).querySelector('audio')
    Object.defineProperty(player, 'readyState', { value: 4 })
    screen.getByRole('slider', { name: 'Sound of Speech over the tape' }).focus()
    await user.keyboard('{ArrowRight}')
    await waitFor(() => expect(player!.currentTime).toBeGreaterThan(0))
  })

  it('lets a stem waveform jump out of the chosen part, as a voice does', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks')
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Part of the tape' }), 'scene:0')
    const player = (await screen.findByRole('group', { name: 'Play Speech in scene 1' })).querySelector('audio')
    Object.defineProperty(player, 'readyState', { value: 4 })
    // The end of the stem is well after scene 1: the window is lifted and the seek lands there, not at the part's end.
    screen.getByRole('slider', { name: 'Sound of Speech over the tape' }).focus()
    await user.keyboard('{End}')
    await waitFor(() => expect(player!.currentTime).toBeGreaterThan(30))
  })

  it('opens at a level named in the URL, and plays that part on the tape', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks&track=chapter:0')
    expect(await screen.findByRole('combobox', { name: 'Part of the tape' })).toHaveValue('chapter:0')
    await user.click(screen.getByRole('button', { name: 'Play this part on the tape' }))
    expect(screen.getByRole('combobox', { name: 'Part of the tape' })).toHaveValue('chapter:0')
  })

  it('takes the duration from the scenes when the stems do not give one, and allows no chapters', async () => {
    server.use(scenesPartWay)
    mock.stems[5] = { ...structuredClone(stems), duration: null }
    openApp('/sources/5?view=tracks')
    const part = await screen.findByRole('combobox', { name: 'Part of the tape' })
    expect(part).toHaveValue('video')
    expect(within(part).queryByRole('group', { name: 'Chapters' })).toBeNull()
  })

  it('offers the cuts of the scenes as levels too', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks')
    const part = await screen.findByRole('combobox', { name: 'Part of the tape' })
    const cut = within(part)
      .getAllByRole('option')
      .find(o => o.textContent?.match(/^Cut 1 /))
    expect(cut).toBeTruthy()
    await user.selectOptions(part, cut?.getAttribute('value') ?? '')
    expect(await screen.findByRole('group', { name: 'Play S1 in cut 1 (scene 1)' })).toBeInTheDocument()
    expect(screen.getByText('0:20 in cut 1 (scene 1)')).toBeInTheDocument()
  })

  it('says the speaker stems are stale when the marks changed after they were built', async () => {
    mock.stems[5] = { ...structuredClone(stems), turns_stale: true }
    openApp('/sources/5?view=tracks')
    expect(await screen.findByText(/The speaker marks changed after these stems were built/)).toBeInTheDocument()
  })

  it('says what to do when there are no speaker turns yet, and shows extraction in flight', async () => {
    mock.stems[5] = {
      ...structuredClone(stems),
      speakers_ready: false,
      speaker_tracks: [],
      has_turns: false,
    }
    const first = openApp('/sources/5?view=tracks')
    expect(await screen.findByText(/There are no speaker turns yet/)).toBeInTheDocument()
    first.unmount()

    mock.stems[5] = {
      ...structuredClone(stems),
      speakers_ready: false,
      speaker_tracks: [],
      extracting_speakers: true,
    }
    openApp('/sources/5?view=tracks')
    expect(await screen.findByRole('button', { name: /^Extracting speakers/ })).toBeDisabled()
  })

  it('extracts speaker stems from the tab', async () => {
    mock.stems[5] = {
      ...structuredClone(stems),
      speakers_ready: false,
      speaker_stems_key: null,
      speaker_tracks: [],
      identities: [],
    }
    const { user } = openApp('/sources/5?view=tracks')
    await user.click(await screen.findByRole('button', { name: 'Extract speaker stems' }))
    expect(await screen.findByRole('group', { name: 'Play S1 in whole video' }, { timeout: 8000 })).toBeInTheDocument()
  }, 15_000)

  it('shows an unnamed known person, a failed people read and a failed assignment', async () => {
    mock.stems[5] = structuredClone(stems)
    server.use(http.get('*/api/people', () => HttpResponse.json([{ id: 9, name: null, faces: 0 }])))
    const first = openApp('/sources/5?view=tracks')
    expect((await screen.findAllByRole('option', { name: 'Person #9' })).length).toBeGreaterThan(0)
    first.unmount()

    server.use(http.get('*/api/people', () => HttpResponse.json({ detail: 'no face store' }, { status: 500 })))
    const second = openApp('/sources/5?view=tracks')
    expect((await screen.findAllByRole('alert', {}, { timeout: 5000 })).length).toBeGreaterThan(0)
    second.unmount()

    server.resetHandlers()
    mock.stems[5] = { ...structuredClone(stems), identities: [{ speaker: 'S1', identity_id: 2, name: 'Tom' }] }
    server.use(http.post('*/api/sources/:id/stems/confirm', () => HttpResponse.json({ detail: 'voice store offline' }, { status: 400 })))
    const { user } = openApp('/sources/5?view=tracks')
    expect(await screen.findByText('Assigned to Tom')).toBeInTheDocument()
    const person = await screen.findByRole('combobox', { name: 'Person for S1' })
    await user.selectOptions(person, '')
    await user.selectOptions(person, '2')
    expect((await screen.findAllByRole('alert', {}, { timeout: 5000 })).length).toBeGreaterThan(0)
  }, 20_000)

  it('shows a confirmed voice with no name, and takes the duration from the chapters when the stems give none', async () => {
    mock.stems[5] = {
      ...structuredClone(stems),
      duration: null,
      identities: [{ speaker: 'S1', identity_id: 9, name: null }],
    }
    openApp('/sources/5?view=tracks')
    const part = await screen.findByRole('combobox', { name: 'Part of the tape' })
    expect(within(part).getByRole('group', { name: 'Chapters' })).toBeInTheDocument()
    expect(await screen.findByText('Assigned to person #9')).toBeInTheDocument()
  })

  it('splits the soundtrack from the tab before there are stems', async () => {
    mock.stems[5] = {
      ...structuredClone(stems),
      ready: false,
      model: null,
      stems: [],
      speakers_ready: false,
      speaker_stems_key: null,
      speaker_tracks: [],
      identities: [],
      turns: [],
      has_turns: false,
    }
    const { user } = openApp('/sources/5?view=tracks')
    const split = await screen.findByRole('button', { name: 'Split audio into stems' })
    await user.click(split)
    expect(
      await screen.findByText(
        'Separated with bandit-v2-multi; every track plays only the chosen part (0:00 to 3:00:12).',
        {},
        { timeout: 8000 },
      ),
    ).toBeInTheDocument()
  }, 15_000)

  it('asks for the songs in the music on request and plays one on the tape', async () => {
    mock.stems[5] = structuredClone(stems)
    const { user } = openApp('/sources/5?view=tracks')

    expect(await screen.findByRole('heading', { name: 'Songs in the music' })).toBeInTheDocument()
    expect(await screen.findByText("Songs have not been looked for in this tape's music yet.")).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Find songs' }))

    expect(await screen.findByText('Happy New Year')).toBeInTheDocument()
    expect(screen.getByText('Carol of the Bells')).toBeInTheDocument()
    expect(screen.getByText(/ABBA/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open' })).toHaveAttribute('href', 'https://example.com/song')
    expect(screen.getByRole('button', { name: 'Look again' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Play Happy New Year on the tape' }))
  })

  it('says when no song was recognised and while the service is being asked', async () => {
    mock.stems[5] = structuredClone(stems)
    const none = {
      has_music: true,
      ready: true,
      identifying: false,
      model: 'shazamio',
      queried: 3,
      music_s: 10,
      named_music_s: 0,
      songs: [],
    }
    mock.songs[5] = none
    const { unmount } = openApp('/sources/5?view=tracks')
    expect(await screen.findByText('No songs were recognised in the music.')).toBeInTheDocument()
    unmount()

    mock.songs[5] = { ...none, ready: false, identifying: true, songs: [] }
    openApp('/sources/5?view=tracks')
    expect(await screen.findByRole('button', { name: 'Listening for songs…' })).toBeInTheDocument()
  })
})
