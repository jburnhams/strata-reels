import { HttpResponse, http } from 'msw'
import { asyncButtonPhase, expectOneFilledButton } from 'strata-react/testing'
import { describe, expect, it } from 'vitest'
import { speakerMarksFailing, speakersComparing, speakersMarked, speakersOne } from '../../src/mocks/handlers'
import { speakersWaiting, tapeSpeakersDraft } from '../../src/mocks/speakers'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

// The tape page's Speakers tab over the mock server's christmas-1996.mkv: three models' answers about the first half
// minute (src/mocks/speakers.ts), a draft from A until the person saves, or (after `speakersMarked`) marks checked over
// the first 32 seconds with every answer scored.

const answersTable = async () => screen.findByRole('grid', { name: /How far each answer is from the marks/ })
const rowsOf = (table: HTMLElement) =>
  within(table)
    .getAllByRole('row')
    .slice(1)
    .map(r => [...r.querySelectorAll('[role=rowheader], [role=gridcell]')].map(c => c.textContent))

describe('who speaks when on a tape', { timeout: 20_000 }, () => {
  it('starts from a draft of the pipeline answer, with every answer named blind until asked', async () => {
    const { user } = openApp('/sources/5?view=speakers')
    expect(await screen.findByText('A draft from answer A, not checked yet.')).toBeInTheDocument()
    expect(screen.getByRole('group', { name: 'Who speaks when' })).toBeInTheDocument()
    const table = await answersTable()
    expect(rowsOf(table).map(r => r.slice(0, 2))).toEqual([
      ['A: 3 voices', '–'],
      ['B: 2 voices', '–'],
      ['C: 5 voices', '–'],
    ])
    await user.click(screen.getByRole('switch', { name: 'Show the models' }))
    await waitFor(() => expect(rowsOf(table)[0][0]).toBe('A: pyannote-community-1, 3 voices'))
    expect(screen.queryByRole('link', { name: 'Label track' })).toBeNull() // nothing saved to download
  })

  it('saves an edit as the marks, scores every answer against them, and can take it back', async () => {
    const { user } = openApp('/sources/5?view=speakers')
    await screen.findByText('A draft from answer A, not checked yet.')
    expect(mock.speakers[5]).toBeUndefined()
    expect(screen.getByRole('button', { name: 'Checked to here' })).toBeDisabled() // at 0:00 it would end before it starts
    await user.click(screen.getByRole('button', { name: 'Checked from here' }))
    expect(screen.getByText(/^Checked 0:00 to 3:00:1\d$/)).toBeInTheDocument() // to the end of the tape, until said
    expect(screen.getByRole('button', { name: /^Undo checked from 0:00/ })).toBeEnabled()
    // saved once the edits settle: the marks are the person's now, and every answer is scored against them
    await waitFor(() => expect(mock.speakers[5]?.saved).toBe(true), { timeout: 4000 })
    expect(mock.speakers[5].drafted_from).toBe('A')
    expect(await screen.findByText(/answer A is closest, 0% wrong\.$/)).toBeInTheDocument()
    expect(rowsOf(await answersTable()).map(r => r[1])).toEqual(['0%', '26%', '12%'])
    await user.click(screen.getByRole('button', { name: /^Undo checked from 0:00/ }))
    expect(screen.queryByText(/^Checked 0:00 to/)).toBeNull()
    await waitFor(() => expect(mock.speakers[5].checked).toBeNull(), { timeout: 4000 })
  }, 15_000)

  it('starts the marks again from another answer', async () => {
    mock.speakers[5] = { ...structuredClone(tapeSpeakersDraft), duration: null } // not probed: the axis ends with the last turn
    const { user } = openApp('/sources/5?view=speakers')
    await answersTable()
    await user.click(screen.getByRole('button', { name: 'Start from B' }))
    await waitFor(() => expect(mock.speakers[5]?.drafted_from).toBe('B'), { timeout: 4000 })
    expect(mock.speakers[5].marks.map(t => t.speaker)).toEqual(['SPEAKER_00', 'SPEAKER_00', 'SPEAKER_01'])
    await user.click(screen.getByRole('button', { name: 'Checked from here' }))
    expect(screen.getByText('Checked 0:00 to 0:31')).toBeInTheDocument()
  })

  it('checks a stretch from the playhead, and steps back and forward through the edits', async () => {
    const { user } = openApp('/sources/5?view=speakers')
    const now = await screen.findByRole('slider', { name: 'Current time' })
    now.focus()
    await user.keyboard('{ArrowRight}{ArrowRight}{ArrowRight}') // the playhead moves a tenth a key
    await user.click(screen.getByRole('button', { name: 'Checked to here' }))
    expect(screen.getByText('Checked 0:00 to 0:00')).toBeInTheDocument() // a third of a second: shown in whole seconds
    expect(screen.getByRole('button', { name: 'Checked from here' })).toBeDisabled() // at the end: nothing to check
    await user.click(screen.getByRole('button', { name: /^Undo checked to/ }))
    expect(screen.queryByText(/^Checked 0:00/)).toBeNull()
    await user.keyboard('{Control>}{Shift>}z{/Shift}{/Control}')
    expect(screen.getByText('Checked 0:00 to 0:00')).toBeInTheDocument()
    await waitFor(() => expect(mock.speakers[5]?.checked).toEqual([0, 0.3]), { timeout: 4000 })
  })

  it('says when the marks are not saved, and tries again', async () => {
    server.use(speakerMarksFailing)
    const { user } = openApp('/sources/5?view=speakers')
    await user.click(await screen.findByRole('button', { name: 'Checked from here' }))
    const again = await screen.findByRole('button', { name: 'Try again' }, { timeout: 4000 })
    expect(screen.getByTitle(/^Not saved: /)).toBeInTheDocument()
    server.resetHandlers()
    await user.click(again)
    await waitFor(() => expect(mock.speakers[5]?.saved).toBe(true))
  })

  it('waits for the models still being asked, with the label track one step down', async () => {
    speakersComparing()
    openApp('/sources/5?view=speakers')
    expect(await screen.findByText(/; 2\smodels still listening\.$/)).toBeInTheDocument()
    expect(asyncButtonPhase(screen.getByRole('button', { name: /^Asking/ }))).toBe('pending')
    expectOneFilledButton() // asking, not the label track
    expect(screen.getByRole('link', { name: 'Label track' })).toBeInTheDocument()
  })

  it('asks the models that have not answered, and reads again until they have', async () => {
    speakersOne()
    const { user } = openApp('/sources/5?view=speakers')
    expect(rowsOf(await answersTable())).toHaveLength(1)
    expectOneFilledButton() // asking the other models
    await user.click(screen.getByRole('button', { name: 'Ask the other models' }))
    // the answer says the models are being asked, which starts the reads again; the next one brings their answers
    expect(await screen.findByText(/; 2\smodels still listening\.$/)).toBeInTheDocument()
    await waitFor(async () => expect(rowsOf(await answersTable())).toHaveLength(3), { timeout: 8000 })
    expect(screen.queryByRole('button', { name: /^Ask the other models|^Asking/ })).toBeNull()
  }, 12_000)

  it('offers the checked marks as a label track and each answer voice to hear alone', async () => {
    speakersMarked()
    const { user } = openApp('/sources/5?view=speakers')
    expect(await screen.findByText(/^3\svoices marked, checked from 0:00 to 0:32; answer A is closest/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Label track' })).toHaveAttribute(
      'href',
      expect.stringMatching(/\/api\/sources\/5\/speakers\/labels$/),
    )
    expectOneFilledButton() // the label track
    const voice = screen.getByRole('combobox', { name: 'Hear one voice alone' })
    expect(
      within(voice)
        .getAllByRole('option')
        .map(o => o.textContent),
    ).toContain('Answer C: speaker_4')
    await user.selectOptions(voice, 'Answer C: speaker_4')
    expect(await screen.findByRole('group', { name: /^Play Answer C: speaker_4/ })).toBeInTheDocument()
  })

  it('gives a turn to a voice from the keys, and saves it', async () => {
    const { user } = openApp('/sources/5?view=speakers')
    await answersTable()
    await user.click(screen.getByRole('button', { name: /^S3, / })) // S3's turn at 0:21
    await user.keyboard('u')
    await waitFor(() => expect(mock.speakers[5]?.marks.map(t => t.speaker)).toEqual(['S1', 'S2', 'S1', '?']), { timeout: 4000 })
    expect(screen.getByRole('button', { name: /^Undo marked turn unclear/ })).toBeEnabled()
  })

  it('says what it waits for before any model has answered', async () => {
    mock.speakers[5] = speakersWaiting()
    openApp('/sources/5?view=speakers')
    expect(await screen.findByText('Nobody heard yet')).toBeInTheDocument()
  })

  it('splits audio into stems, extracts speaker stems, identifies voices, and confirms an identity', async () => {
    const { user } = openApp('/sources/5?view=speakers')

    const split = await screen.findByRole('button', { name: 'Split audio into stems' })
    await user.click(split)
    expect(await screen.findByText('Separated with bandit-v2-multi (48 kHz FLAC).', {}, { timeout: 8000 })).toBeInTheDocument()
    expect(screen.getByText('-14.2 dB')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Extract speaker stems' }))
    expect(await screen.findByText('Isolated speaker stems', {}, { timeout: 8000 })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Identify voices' }))
    const confirmBtn = await screen.findByRole('button', { name: 'Confirm Mum (91%)' })
    await user.click(confirmBtn)
    expect(await screen.findByText('Confirmed: Mum')).toBeInTheDocument()
  }, 20000)

  it('shows degraded overlap note, confirmation errors, unnamed identities, and hides stems without audio', async () => {
    mock.stems[5] = {
      has_audio: true,
      ready: true,
      model: 'bandit-v2-multi',
      duration: 120,
      sample_rate: 48000,
      stems: [{ name: 'speech', label: 'Speech', url: '/api/sources/5/stems/file/speech?v=a1', level_db: null }],
      speakers_ready: true,
      speaker_stems_key: 'spk-deg',
      speakers_degraded: true,
      speaker_tracks: [{ name: 'speaker:S1', label: 'S1', url: '/api/sources/5/stems/file/speaker%3AS1?v=spk-deg', level_db: null }],
      identities: [{ speaker: 'S1', identity_id: 9, name: null }],
      turns: [{ start: 0, end: 20, speaker: 'S1', level: 1 }],
      turns_stale: false,
      has_turns: true,
      separating: false,
      extracting_speakers: false,
    }
    server.use(
      http.post('*/api/sources/:id/stems/identify', () =>
        HttpResponse.json({
          speaker_stems_key: 'spk-deg',
          suggestions: { S1: [{ identity_id: 9, name: null, similarity: 0.82, clip_id: 4, source_kind: 'studio' }] },
        }),
      ),
      http.post('*/api/sources/:id/stems/confirm', () => HttpResponse.json({ detail: 'voice store offline' }, { status: 400 })),
    )

    const { user, unmount } = openApp('/sources/5?view=speakers')
    expect(await screen.findByText(/Overlap separation was unavailable/)).toBeInTheDocument()
    expect(screen.getByText('Confirmed #9')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Identify voices' }))
    await user.click(await screen.findByRole('button', { name: 'Confirm #9 (82%)' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('voice store offline')
    unmount()

    mock.stems[5] = { ...mock.stems[5], has_audio: false }
    openApp('/sources/5?view=speakers')
    expect(await screen.findByRole('heading', { name: "The models' answers" })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Audio stems' })).not.toBeInTheDocument()
  })
})
