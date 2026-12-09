import { describe, expect, it } from 'vitest'
import { timelineRenderOf } from '../../src/mocks/timeline'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock } from '../utils/server'

const TAPE = 'christmas-1996.mkv'

/** A timeline with one scene on it, opened on the Timeline tab. */
async function withScene() {
  const app = openApp('/projects/1?tab=timeline')
  await screen.findByRole('region', { name: 'Add from a tape' })
  await app.user.selectOptions(screen.getByRole('combobox', { name: 'Tape' }), TAPE)
  const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
  await app.user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
  await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
  return app
}

/** A button once its last press has settled back to its own words (a done button says Queued for a moment). */
const idle = (name: string) => screen.findByRole('button', { name }, { timeout: 5000 })

describe('Preview and render', () => {
  it('cannot render an empty timeline', async () => {
    openApp('/projects/1?tab=timeline')
    expect(await screen.findByRole('button', { name: 'Preview all of it' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Render the timeline' })).toBeDisabled()
  })

  it('previews all of the timeline without the colour fix and the look, and shows the file when it is made', async () => {
    const { user } = await withScene()
    expect(screen.getByRole('checkbox', { name: 'Colour fix' })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Look' })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Filters' })).toBeChecked()
    await user.click(screen.getByRole('button', { name: 'Preview all of it' }))
    await waitFor(() => expect(mock.timelineRenders[1]).toHaveLength(1))
    const row = mock.timelineRenders[1]?.[0]
    expect([row?.profile, row?.skip, row?.start]).toEqual(['preview', ['colour', 'look'], null])
    expect(await screen.findByText(/Waiting its turn on the queue: the preview/)).toBeInTheDocument()
    // the job ends: the file is there, said in words with what was left out
    mock.timelineRenders[1] = [timelineRenderOf(1, 1, row?.revision_id ?? 1, { profile: 'preview' }, 'done')]
    await user.click(await idle('Preview all of it')) // the same request finds the made file
    expect(await screen.findByText(/Previewed, a file of .*; left out: colour fix, look\./)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Download the preview' })).toBeInTheDocument()
  })

  it('leaves out a step the person turns off, and keeps one they turn on', async () => {
    const { user } = await withScene()
    await user.click(screen.getByRole('checkbox', { name: 'Colour fix' }))
    await user.click(screen.getByRole('checkbox', { name: 'Filters' }))
    await user.click(screen.getByRole('button', { name: 'Preview all of it' }))
    await waitFor(() => expect(mock.timelineRenders[1]).toHaveLength(1))
    expect(mock.timelineRenders[1]?.[0]?.skip).toEqual(['look', 'effects'])
  })

  it('previews the stretch of the chosen shots', async () => {
    const { user } = await withScene()
    await user.click((await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ }))[0]!)
    await user.click(await screen.findByRole('button', { name: /^Preview .* to / }))
    await waitFor(() => expect(mock.timelineRenders[1]).toHaveLength(1))
    expect(mock.timelineRenders[1]?.[0]?.start).toBe('0')
    expect(Number(mock.timelineRenders[1]?.[0]?.end)).toBeGreaterThan(0)
  })

  it('renders in full, and says when the file is of an earlier state of the timeline', async () => {
    const { user } = await withScene()
    await user.click(screen.getByRole('button', { name: 'Render the timeline' }))
    await waitFor(() => expect(mock.timelineRenders[1]).toHaveLength(1))
    const row = mock.timelineRenders[1]?.[0]
    expect([row?.profile, row?.skip]).toEqual(['full', []])
    mock.timelineRenders[1] = [timelineRenderOf(1, 1, 999, { profile: 'full' }, 'done')]
    await user.click(await idle('Render the timeline'))
    expect(await screen.findByText('Render of an earlier state')).toBeInTheDocument()
    expect(screen.getByText(/Rendered, a file of/)).toBeInTheDocument()
  })

  it('says what a running, failed or cancelled job is doing', { timeout: 30_000 }, async () => {
    const { user } = await withScene()
    await user.click(screen.getByRole('button', { name: 'Preview all of it' }))
    await waitFor(() => expect(mock.timelineRenders[1]).toHaveLength(1))
    const revision = mock.timelineRenders[1]?.[0]?.revision_id ?? 1
    // A job that fails or is cancelled is read from the list as it polls: asking again would make a new render, as the server does.
    for (const [state, words] of [
      ['failed', /has changed since it was added/],
      ['cancelled', /The preview was cancelled/],
    ] as const) {
      mock.timelineRenders[1] = [timelineRenderOf(1, 1, revision, { profile: 'preview' }, 'running')]
      await user.click(await idle('Preview all of it'))
      expect((await screen.findAllByText(/Cutting the shots from the tapes at a smaller size/)).length).toBeGreaterThan(0)
      mock.timelineRenders[1] = [timelineRenderOf(1, 1, revision, { profile: 'preview' }, state)]
      expect((await screen.findAllByText(words, {}, { timeout: 8000 })).length).toBeGreaterThan(0)
    }
    mock.timelineRenders[1] = [timelineRenderOf(2, 1, revision, { profile: 'full' }, 'running')]
    await user.click(await idle('Render the timeline'))
    expect(await screen.findByText(/Cutting the shots from the tapes and joining/)).toBeInTheDocument()
  })

  it('shows the refusal in words', async () => {
    const { user } = await withScene()
    mock.timelines[1] = []
    await user.click(screen.getByRole('button', { name: 'Render the timeline' }))
    expect((await screen.findAllByText(/the timeline is empty: there is nothing to render/)).length).toBeGreaterThan(0)
  })
})
