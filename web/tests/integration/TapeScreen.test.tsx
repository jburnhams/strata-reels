import { HttpResponse, http } from 'msw'
import { expectOneFilledButton } from 'strata-react/testing'
import { describe, expect, it, vi } from 'vitest'
import { runError, scenesError, scenesPartWay, scenesWaiting, transcriptWaiting } from '../../src/mocks/handlers'
import { tapeRunFailed, tapeRunPartWay, tapeScenes, waitingScenes } from '../../src/mocks/tape'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

// The tape's page (R1 step 4) over the mock server's christmas-1996.mkv: six scenes, five described.

describe('a tape', () => {
  it('opens from the sources list and answers with how many scenes and what is still to check', async () => {
    const { user, router } = openApp('/projects/1')
    await user.click(await screen.findByRole('link', { name: 'christmas-1996.mkv' }))
    expect(router.state.location.pathname).toBe('/projects/1/sources/5')
    expect(await screen.findByRole('heading', { level: 1, name: 'christmas-1996.mkv' })).toBeInTheDocument()
    expect(screen.getByText(/^3\schapters of 6\sscenes over 2:59:48; 1\sscene not described yet; 2 starts to check\.$/)).toBeInTheDocument()
  })

  it('lists each scene with its frames, its description, its faces and what is said', async () => {
    openApp('/sources/5')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    const scenes = within(list).getAllByRole('listitem', { name: /^Scene \d$/ })
    expect(scenes).toHaveLength(6)
    const first = scenes[0]
    expect(within(first).getByRole('toolbar', { name: 'Frames of scene 1' })).toBeInTheDocument()
    expect(first).toHaveTextContent('Two children stand by a decorated tree and wave at the camera.')
    expect(first).toHaveTextContent('Tom, Ella and Grandma Rose')
    expect(scenes[2]).toHaveTextContent(/Up to 1\sface/)
    expect(first).toHaveTextContent('“Is it on? Is the red light on?')
    expect(within(scenes[4]).getByText('Not described yet.')).toBeInTheDocument()
    expect(within(scenes[4]).getByText(/Start unsure \(47%\)/)).toBeInTheDocument()
  })

  it('groups the scenes into named chapters, each with its summary, its guesses and any doubt', async () => {
    const { user } = openApp('/sources/5')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    const chapters = within(list).getAllByRole('listitem', { name: /^Chapter \d/ })
    expect(chapters.map(c => within(c).getAllByRole('heading')[0].textContent)).toEqual([
      'Chapter 1: Christmas morning',
      'Chapter 2: Christmas dinner',
      'Chapter 3: The evening in front of the television',
    ])
    const [morning, dinner, evening] = chapters
    expect(within(morning).getByRole('list', { name: 'Scenes of chapter 1: christmas morning' })).toBeInTheDocument()
    expect(within(morning).getAllByRole('listitem', { name: /^Scene \d$/ })).toHaveLength(3)
    expect(morning).toHaveTextContent(/0:00 to 40:01, 40:01 long, 3\sscenes/)
    expect(morning).toHaveTextContent('open their presents with the family watching')
    expect(morning).toHaveTextContent('Guessed: Christmas Day, because pyjamas')
    expect(within(dinner).queryByText(/^Start unsure \(\d+%\):/)).toBeNull() // 97% sure: nothing to check (its scene 5 is)
    expect(within(evening).getByText(/Start unsure \(61%\): pictures differ \(0\.74\), described differently/)).toBeInTheDocument()
    expect(within(evening).getByText('May be more than one occasion')).toBeInTheDocument()
    expect(within(evening).queryByText(/^Guessed/)).toBeNull()
    await user.click(within(dinner).getByRole('button', { name: 'Play chapter 2' }))
    expect(within(dinner).getByRole('listitem', { name: 'Scene 4' })).toHaveAttribute('aria-current', 'time')
  })

  it('shows a chapter not named yet by its number and says the names are to come', async () => {
    const unnamed = structuredClone(tapeScenes)
    unnamed.chapters![1].name = null
    unnamed.analysis.named = 2
    server.use(http.get('*/api/sources/:id/scenes', () => HttpResponse.json(unnamed)))
    openApp('/sources/5')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    const second = within(list).getByRole('listitem', { name: 'Chapter 2' })
    expect(second).toHaveTextContent('Not named yet: the name step writes a title and summary for each chapter.')
    expect(screen.getByText(/chapter names still to come\.$/)).toBeInTheDocument()
  })

  it('shows what a scene saw apart from what it guessed, and keeps the open scene in the URL', async () => {
    const { user, router } = openApp('/sources/5')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    await user.click(within(list).getByRole('button', { name: 'What scene 4 shows, and why' }))
    expect(router.state.location.search).toContain('scene=3')
    const scene = within(list).getByRole('listitem', { name: 'Scene 4' })
    expect(scene).toHaveTextContent('paper hats')
    expect(scene).toHaveTextContent('Christmas dinner, because paper hats and crackers on the table')
    expect(scene).toHaveTextContent(/88%\ssure a new scene starts here: pictures differ \(0\.66\), black between\./)
  })

  it('says what an undescribed scene and the first scene rest on, and what a plain description leaves out', async () => {
    const plain = structuredClone(tapeScenes)
    const d = plain.scenes[2].description!
    Object.assign(d, { inferred: [], setting: 'unknown', model: null, picture: { quality: 'good', problems: [] } })
    plain.scenes[0].frames = [] // no thumbnail to stand as the player's poster
    server.use(http.get('*/api/sources/:id/scenes', () => HttpResponse.json(plain)))
    const { user } = openApp('/sources/5?scene=0&scene=4')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    expect(within(list).getByRole('listitem', { name: 'Scene 1' })).toHaveTextContent('At the start of the tape.')
    expect(within(list).getByRole('listitem', { name: 'Scene 5' })).toHaveTextContent(
      'Not written yet: the describe job writes one for each scene.',
    )
    await user.click(within(list).getByRole('button', { name: 'What scene 3 shows, and why' }))
    const third = within(list).getByRole('listitem', { name: 'Scene 3' })
    expect(third).toHaveTextContent('Nothing beyond what is seen.')
    expect(third).toHaveTextContent('indoors or out not known')
    expect(third).toHaveTextContent(/PictureGood(?!:)/)
    expect(third).toHaveTextContent('Written by–')
  })

  it('plays a scene from its button or one of its frames, and marks the scene being played', async () => {
    const { user } = openApp('/sources/5')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    expect(within(list).getByRole('listitem', { name: 'Scene 1' })).toHaveAttribute('aria-current', 'time')
    await user.click(within(list).getByRole('button', { name: 'Play scene 2' }))
    expect(within(list).getByRole('listitem', { name: 'Scene 2' })).toHaveAttribute('aria-current', 'time')
    expect(within(list).getByRole('listitem', { name: 'Scene 1' })).not.toHaveAttribute('aria-current')
    await user.click(within(within(list).getByRole('listitem', { name: 'Scene 4' })).getAllByRole('button', { name: /^Play from/ })[0])
    expect(within(list).getByRole('listitem', { name: 'Scene 4' })).toHaveAttribute('aria-current', 'time')
  })

  it('lists the chapters beside the player, marks the one playing, and plays one from its start', async () => {
    const { user } = openApp('/sources/5')
    const contents = await screen.findByRole('list', { name: 'Chapters of the tape' })
    const items = within(contents).getAllByRole('listitem')
    expect(items.map(i => i.getAttribute('aria-current'))).toEqual(['time', null, null])
    await user.click(within(contents).getByRole('button', { name: /^Play Chapter 2: Christmas dinner, from 40:12$/ }))
    expect(
      within(contents)
        .getAllByRole('listitem')
        .map(i => i.getAttribute('aria-current')),
    ).toEqual([null, 'time', null])
    const list = screen.getByRole('list', { name: 'Chapters' })
    expect(within(list).getByRole('listitem', { name: 'Scene 4' })).toHaveAttribute('aria-current', 'time')
  })

  it('skips the tape by its scenes and chapters, and a frame at a time at the tape’s rate', async () => {
    openApp('/sources/5')
    const playback = within(await screen.findByRole('toolbar', { name: 'Playback' }))
    for (const name of ['Previous chapter', 'Previous scene', 'Back one frame', 'Forward one frame', 'Next scene', 'Next chapter'])
      expect(playback.getByRole('button', { name })).toBeInTheDocument()
  })

  it('brings a chapter into view beside the player where the player column stays in sight, and not where it is stacked', async () => {
    const scrolled: string[] = []
    const was = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollIntoView')
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this.id)
    }
    const { user } = openApp('/sources/5')
    const contents = await screen.findByRole('list', { name: 'Chapters of the tape' })
    await user.click(within(contents).getByRole('button', { name: /^Play Chapter 3/ }))
    expect(scrolled).toEqual([])
    // A wide screen: the stylesheet makes the column sticky.
    const sticky = document.createElement('style')
    sticky.textContent = 'section[aria-label="Player"] { position: sticky; }'
    document.head.append(sticky)
    await user.click(within(contents).getByRole('button', { name: /^Play Chapter 2/ }))
    expect(scrolled).toEqual(['chapter-1-heading'])
    sticky.remove()
    if (was) Object.defineProperty(Element.prototype, 'scrollIntoView', was)
    else Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
  })

  it('draws the tape’s quiet sound scaled to fit, with each scene marked', async () => {
    const { user } = openApp('/sources/5')
    const sound = await screen.findByRole('slider', { name: 'Sound of the tape' })
    await waitFor(() => expect(sound).toHaveAccessibleDescription(/3 chapters, shown \d+(\.\d)?× louder/))
    sound.focus()
    await user.keyboard('{End}{ArrowLeft}') // seeks without playing, to 5 s before the end: the last scene
    expect(within(screen.getByRole('list', { name: 'Chapters' })).getByRole('listitem', { name: 'Scene 6' })).toHaveAttribute(
      'aria-current',
      'time',
    )
    // the player reports its time as it plays: the scene it is in is marked
    const video = document.querySelector('video')!
    Object.defineProperty(video, 'paused', { configurable: true, value: false }) // jsdom plays nothing
    video.currentTime = 2500
    video.dispatchEvent(new Event('timeupdate'))
    video.dispatchEvent(new Event('play'))
    video.dispatchEvent(new Event('playing'))
    await waitFor(() =>
      expect(within(screen.getByRole('list', { name: 'Chapters' })).getByRole('listitem', { name: 'Scene 4' })).toHaveAttribute(
        'aria-current',
        'time',
      ),
    )
    expect(within(screen.getByRole('list', { name: 'Marks' })).getByText('Chapter 2: Christmas dinner, 40:12')).toBeInTheDocument()
  })

  it('shows the transcript by scene in its own tab, in the URL', async () => {
    const { user, router } = openApp('/sources/5')
    await screen.findByRole('list', { name: 'Chapters' })
    await user.click(screen.getByRole('tab', { name: 'Transcript' }))
    expect(router.state.location.search).toContain('view=transcript')
    expect(await screen.findByText('Scene 4')).toBeInTheDocument()
    expect(screen.getByRole('grid', { name: 'Transcript of the tape' })).toHaveTextContent('sprouts')
    // a word plays from where it is said: its phrase becomes the one heard
    await user.click(screen.getByRole('button', { name: /^sprouts/ }))
    await waitFor(() => expect(screen.getByRole('button', { name: /^sprouts/ }).closest('[aria-current]')).not.toBeNull())
  })

  it('says the transcript is still to come', async () => {
    server.use(transcriptWaiting)
    openApp('/sources/5?view=transcript')
    expect(await screen.findByText('No transcript yet')).toBeInTheDocument()
    expect(screen.getByText('Listening for speech (the transcript step).')).toBeInTheDocument()
  })

  it('names what the scenes wait for, shows the steps, and links to the jobs', async () => {
    server.use(scenesWaiting)
    const { user, router } = openApp('/sources/5')
    expect(await screen.findByText('No scenes yet')).toBeInTheDocument()
    expect(screen.getByText(/Grouping the shots into scenes/)).toBeInTheDocument()
    expect(await screen.findByRole('list', { name: 'Steps of the analysis' })).toBeInTheDocument()
    await user.click(screen.getByRole('link', { name: 'jobs page' }))
    expect(router.state.location.pathname).toBe('/jobs')
  })

  it('fills in as the tape’s job runs, without a reload', { timeout: 15_000 }, async () => {
    let grouped = false
    server.use(http.get('*/api/sources/:id/scenes', () => HttpResponse.json(grouped ? tapeScenes : waitingScenes(5))))
    mock.runs[5] = tapeRunPartWay
    openApp('/sources/5')
    expect(await screen.findByText('No scenes yet')).toBeInTheDocument()
    expect(await screen.findByText('Analysing')).toBeInTheDocument() // the job's word, over the steps
    // the scenes are grouped, and the tape's job finishes the rest
    grouped = true
    mock.runs[5] = {
      ...tapeRunPartWay,
      stages: tapeRunPartWay.stages.map(s => ({ ...s, state: 'done' })),
      state: 'done',
      job: { ...tapeRunPartWay.job!, state: 'done' },
    }
    expect(await screen.findByRole('list', { name: 'Chapters' }, { timeout: 12_000 })).toBeInTheDocument()
  })

  it('names a failed step in the finding, and runs the tape again from its Steps tab', async () => {
    mock.runs[5] = tapeRunFailed
    const { user, router } = openApp('/sources/5')
    expect(await screen.findByText(/"Find the faces" failed: the Steps tab says why\.$/)).toBeInTheDocument()
    await user.click(screen.getByRole('tab', { name: 'Steps' }))
    expect(router.state.location.search).toBe('?view=steps')
    const steps = await screen.findByRole('list', { name: 'Steps of the analysis' })
    expect(within(steps).getAllByRole('listitem')).toHaveLength(17) // fifteen steps and the person's two (the people's names, the chapters' check)
    const faces = within(steps)
      .getAllByRole('listitem')
      .find(li => li.textContent?.includes('Find the faces'))!
    expect(faces).toHaveTextContent('strata-models is not answering')
    await user.click(within(faces).getByRole('button', { name: /Try again/ }))
    await waitFor(() => expect(mock.runs[5].job?.state).toBe('queued'))
    expect(await screen.findByText('Analysing')).toBeInTheDocument() // the job's progress while it runs again
    expect(screen.getByText('Trying the failed step again shortly')).toBeInTheDocument() // the same job, retrying
    expect(screen.queryByText(/failed: the Steps tab says why/)).toBeNull()
  })

  it('says the steps could not be read without losing the scenes', async () => {
    server.use(runError)
    const { user } = openApp('/sources/5?view=steps')
    expect(await screen.findByRole('alert')).toHaveTextContent('The server could not answer (503)')
    await user.click(screen.getByRole('tab', { name: 'Scenes' }))
    expect(screen.getByRole('list', { name: 'Chapters' })).toBeInTheDocument()
  })

  it('shows a tape part way through its jobs without calling anything missing', async () => {
    server.use(scenesPartWay)
    openApp('/sources/5')
    expect(
      await screen.findByText(
        /^6\sscenes over 2:59:48; not described yet; 2 starts to check; speech still to come; chapters still to come\.$/,
      ),
    ).toBeInTheDocument()
    expect(screen.getAllByText('Not described yet.')).toHaveLength(tapeScenes.scenes.length)
    expect(screen.getByText('The browser copy is still being made')).toBeInTheDocument()
    expect(screen.queryByRole('slider', { name: 'Sound of the tape' })).toBeNull()
    expect(screen.getByRole('img', { name: 'Frames of scene 1: No picture' })).toBeInTheDocument()
    // not grouped into chapters yet: the scenes are one list
    expect(screen.queryByRole('list', { name: 'Chapters' })).toBeNull()
    expect(within(screen.getByRole('list', { name: 'Scenes' })).getAllByRole('listitem')).toHaveLength(6)
  })

  it('says the server could not answer', async () => {
    server.use(scenesError)
    openApp('/sources/5')
    expect(await screen.findByRole('alert')).toHaveTextContent('The server could not answer (503)')
  })

  describe('corrections', () => {
    const headings = (list: HTMLElement) =>
      within(list)
        .getAllByRole('listitem', { name: /^Chapter \d/ })
        .map(c => within(c).getAllByRole('heading')[0].textContent)

    it('asks the person to confirm the chapters, with the view’s one filled button, and says when they did', async () => {
      const { user } = openApp('/sources/5')
      const confirm = await screen.findByRole('button', { name: 'Confirm the chapters' })
      expectOneFilledButton()
      await user.click(confirm)
      expect(await screen.findByText(/^Chapters confirmed /)).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Confirm the chapters' })).toBeNull()
      expect(mock.runs[5].stages.at(-1)).toMatchObject({ name: 'check_chapters', state: 'done' })
    })

    it('confirms the chapters from the Steps tab too', async () => {
      const { user } = openApp('/sources/5?view=steps')
      const steps = await screen.findByRole('list', { name: 'Steps of the analysis' })
      const check = within(steps)
        .getAllByRole('listitem')
        .find(li => li.textContent?.includes('Check the chapters'))!
      await user.click(within(check).getByRole('button', { name: /Approve/ }))
      await waitFor(() => expect(mock.runs[5].state).toBe('done'))
    })

    it('starts a chapter at a scene, shows the mark, and gives it back to the grouping', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      // the first scene of a chapter is joined from its chapter, so only the scenes inside one offer a start
      expect(within(list).queryByRole('button', { name: 'Start a chapter at scene 1' })).toBeNull()
      expect(within(list).queryByRole('button', { name: 'Start a chapter at scene 4' })).toBeNull()
      await user.click(within(list).getByRole('button', { name: 'Start a chapter at scene 3' }))
      await waitFor(() => expect(headings(list)).toHaveLength(4))
      expect(headings(list)[1]).toBe('Chapter 2') // a new chapter: named once the job has run
      await user.click(within(list).getByRole('button', { name: 'Rename chapter 2' }))
      expect(await screen.findByRole('textbox', { name: 'Title of chapter 2' })).toHaveValue('') // nothing to start from
      await user.keyboard('{Escape}')
      const third = within(list).getByRole('listitem', { name: 'Scene 3' })
      expect(within(third).getByText('You started a chapter here')).toBeInTheDocument()
      expect(mock.marks).toEqual({ 2: true })
      await user.click(within(third).getByRole('button', { name: 'Undo your mark on scene 3' }))
      await waitFor(() => expect(headings(list)).toHaveLength(3))
      expect(mock.marks).toEqual({})
    })

    it('lists the shots of a scene, plays one, and starts or joins a scene at a cut', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      const first = within(list).getByRole('listitem', { name: 'Scene 1' })
      await user.click(within(first).getByRole('button', { name: 'The shots of scene 1' }))
      const shots = within(first).getByRole('list', { name: 'Shots of scene 1' })
      expect(within(shots).getAllByRole('listitem')).toHaveLength(6)
      expect(within(shots).getByRole('img', { name: 'Shot 2 of scene 1' })).toBeInTheDocument()
      // the tape's first shot has no cut before it to correct
      expect(
        within(within(shots).getAllByRole('listitem')[0])
          .getAllByRole('button')
          .map(b => b.textContent),
      ).toEqual(['Play shot 1', 'Export shot 1', 'Date shot 1', 'Delete shot 1'])
      await user.click(within(shots).getByRole('button', { name: 'Play shot 2' }))
      await user.click(within(shots).getByRole('button', { name: 'Start a new scene at shot 2' }))
      expect(await within(shots).findByText('You started a scene here')).toBeInTheDocument()
      expect(mock.cutMarks).toEqual({ 1: true })
      expect(screen.getByText(/; grouping the scenes again by your marks\.$/)).toBeInTheDocument()
      await user.click(within(shots).getByRole('button', { name: 'Undo your mark on shot 2' }))
      await waitFor(() => expect(mock.cutMarks).toEqual({}))
      // a later scene's first shot can be kept with the scene before
      const second = within(list).getByRole('listitem', { name: 'Scene 2' })
      await user.click(within(second).getByRole('button', { name: 'The shots of scene 2' }))
      await user.click(within(second).getByRole('button', { name: 'Keep with scene 1' }))
      expect(await within(second).findByText('You kept this with the scene before')).toBeInTheDocument()
      expect(mock.cutMarks).toEqual({ 6: false })
    })

    it('lists the shots before their pictures are made', async () => {
      server.use(scenesPartWay)
      const { user } = openApp('/sources/5')
      const first = await screen.findByRole('listitem', { name: 'Scene 1' })
      await user.click(within(first).getByRole('button', { name: 'The shots of scene 1' }))
      const shots = within(first).getByRole('list', { name: 'Shots of scene 1' })
      expect(within(shots).getAllByText('No picture')).toHaveLength(6)
    })

    it('joins a chapter to the one before', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      expect(within(list).queryByRole('button', { name: /^Join chapter 1/ })).toBeNull()
      await user.click(within(list).getByRole('button', { name: 'Join chapter 3 to chapter 2' }))
      await waitFor(() => expect(headings(list)).toEqual(['Chapter 1: Christmas morning', 'Chapter 2']))
      expect(within(list).getByText('You kept this with the chapter before')).toBeInTheDocument()
    })

    it('gives a chapter the person’s own title, keeps the namer’s in sight, and gives it back', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Rename chapter 2' }))
      const field = await screen.findByRole('textbox', { name: 'Title of chapter 2' })
      expect(field).toHaveValue('Christmas dinner')
      await user.clear(field)
      await user.click(screen.getByRole('button', { name: 'Save title' }))
      expect(field).toHaveAccessibleDescription(/Give the chapter a title of a word or more\./)
      await user.type(field, 'Dinner at Grandma’s')
      await user.click(screen.getByRole('button', { name: 'Save title' }))
      await waitFor(() => expect(headings(list)[1]).toBe('Chapter 2: Dinner at Grandma’s'))
      expect(screen.queryByRole('textbox', { name: 'Title of chapter 2' })).toBeNull() // saved: closed
      expect(within(list).getByText('Your title. The namer called it “Christmas dinner”.')).toBeInTheDocument()
      await user.click(within(list).getByRole('button', { name: 'Rename chapter 2' }))
      await user.click(await screen.findByRole('button', { name: 'Use “Christmas dinner”' }))
      await waitFor(() => expect(headings(list)[1]).toBe('Chapter 2: Christmas dinner'))
    })

    it('renames a chapter not named yet, shows a refused title under its field, and closes on Escape', async () => {
      server.use(
        http.put('*/api/sources/:id/scenes/:scene/chapter-title', () =>
          HttpResponse.json({ detail: 'that title is taken' }, { status: 400 }),
        ),
      )
      const unnamed = structuredClone(tapeScenes)
      unnamed.chapters![1].name = null
      unnamed.chapters![1].title = 'Tea'
      server.use(http.get('*/api/sources/:id/scenes', () => HttpResponse.json(unnamed)))
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Rename chapter 3' }))
      const field = await screen.findByRole('textbox', { name: 'Title of chapter 3' })
      expect(field).toHaveValue('The evening in front of the television')
      await user.type(field, ' and the film')
      await user.click(screen.getByRole('button', { name: 'Save title' }))
      await waitFor(() => expect(field).toHaveAccessibleDescription(/that title is taken/))
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Title of chapter 3' })).toBeNull())
      // a title of the person's on a chapter the namer has not named: nothing to go back to
      await user.click(within(list).getByRole('button', { name: 'Rename chapter 2' }))
      expect(await screen.findByRole('textbox', { name: 'Title of chapter 2' })).toHaveValue('Tea')
      expect(screen.queryByRole('button', { name: /^Use “/ })).toBeNull()
    })

    it('says a refused correction in the server’s words', async () => {
      server.use(http.put('*/api/sources/:id/scenes/:scene/chapter-mark', () => HttpResponse.json({ detail: 'no' }, { status: 400 })))
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Start a chapter at scene 2' }))
      expect(await within(list).findByRole('button', { name: 'Try again' })).toBeInTheDocument()
    })

    it('says the chapters are being grouped again', async () => {
      server.use(http.get('*/api/sources/:id/scenes', () => HttpResponse.json({ ...tapeScenes, regrouping: true })))
      openApp('/sources/5')
      expect(await screen.findByText('Grouping the chapters again by your marks')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Confirm the chapters' })).toBeNull()
    })

    it('offers a direct download link at chapter, scene and shot level', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      const chapterLink = within(list).getByRole('link', { name: 'Download chapter 1' })
      expect(chapterLink).toHaveAttribute('href', expect.stringContaining('/api/sources/5/chapters/0/clip'))
      expect(chapterLink).toHaveAttribute('download')
      const sceneLink = within(list).getByRole('link', { name: 'Download scene 1' })
      expect(sceneLink).toHaveAttribute('href', expect.stringContaining('/api/sources/5/scenes/0/clip'))
      expect(sceneLink).toHaveAttribute('download')
      // Open scene 1's shots and check shot download links
      await user.click(within(list).getByRole('button', { name: 'The shots of scene 1' }))
      const shots = within(list).getByRole('list', { name: 'Shots of scene 1' })
      const shotLink = within(shots).getByRole('link', { name: 'Download shot 1' })
      expect(shotLink).toHaveAttribute('href', expect.stringContaining('/api/sources/5/shots/0/clip'))
      expect(shotLink).toHaveAttribute('download')
    })

    it('overrides and clears capture dates at chapter, scene and shot level', async () => {
      const inherited = { date: '1989-12-25', precision: 'day', source: 'human', inherited_from: 'video' }
      server.use(
        http.get('*/api/sources/:id/scenes', () =>
          HttpResponse.json({
            ...tapeScenes,
            capture_date: inherited,
            chapters: tapeScenes.chapters?.map(c => ({ ...c, capture_date: null, effective_capture_date: inherited })) ?? null,
            scenes: tapeScenes.scenes.map(s => ({
              ...s,
              capture_date: null,
              effective_capture_date: inherited,
              cuts: s.cuts.map(c => ({ ...c, capture_date: null, effective_capture_date: inherited })),
            })),
          }),
        ),
      )
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })

      // Chapter date override (shows inherited hint first, then own override + Clear override)
      await user.click(within(list).getByRole('button', { name: /Date chapter 1: 1989-12-25/ }))
      const chInput = await screen.findByRole('textbox', { name: 'Date of chapter 1' })
      expect(screen.getByText(/Inherited from video/)).toBeInTheDocument()
      await user.clear(chInput)
      await user.type(chInput, '199108')
      await user.click(screen.getByRole('button', { name: 'Save date' }))
      await waitFor(() => expect(within(list).getByRole('button', { name: /Date chapter 1: 1991-08/ })).toBeInTheDocument())
      await user.click(within(list).getByRole('button', { name: /Date chapter 1: 1991-08/ }))
      expect(await screen.findByText(/Override set here/)).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: 'Clear override' }))
      await waitFor(() => expect(within(list).getByRole('button', { name: 'Date chapter 1' })).toBeInTheDocument())

      // Scene date override
      await user.click(within(list).getByRole('button', { name: /Date scene 1/ }))
      const scInput = await screen.findByRole('textbox', { name: 'Date of scene 1' })
      await user.clear(scInput)
      await user.type(scInput, '19910814')
      await user.click(screen.getByRole('button', { name: 'Save date' }))
      await waitFor(() => expect(within(list).getByRole('button', { name: /Date scene 1: 1991-08-14/ })).toBeInTheDocument())

      // Cut (shot) date override
      await user.click(within(list).getByRole('button', { name: 'The shots of scene 1' }))
      const shots = within(list).getByRole('list', { name: 'Shots of scene 1' })
      await user.click(within(shots).getByRole('button', { name: /Date shot 1/ }))
      const cutInput = await screen.findByRole('textbox', { name: 'Date of shot 1 in scene 1' })
      await user.clear(cutInput)
      await user.type(cutInput, '19920101')
      await user.click(screen.getByRole('button', { name: 'Save date' }))
      await waitFor(() => expect(within(shots).getByRole('button', { name: /Date shot 1: 1992-01-01/ })).toBeInTheDocument())
    })

    it('splits a video at a chosen timestamp, validates bad times, and links to the new part', async () => {
      const { parseSplitTime } = await import('../../src/screens/TapeScreen')
      expect(parseSplitTime('')).toBeNull()
      expect(parseSplitTime('1:2:3:4')).toBeNull()
      expect(parseSplitTime('-5')).toBeNull()
      expect(parseSplitTime('1:23.5')).toBe(83.5)
      expect(parseSplitTime('45')).toBe(45)

      const { user } = openApp('/projects/1/sources/5')
      await screen.findByRole('list', { name: 'Chapters' })

      // Open Split video popover and test client validation on blank & out-of-range times, plus Escape close.
      await user.click(screen.getByRole('button', { name: 'Split video' }))
      const atField = await screen.findByRole('textbox', { name: 'Split at' })
      await user.clear(atField)
      await user.click(screen.getByRole('button', { name: 'Split here' }))
      expect(atField).toHaveAccessibleDescription(/Enter a time between/)
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Split at' })).toBeNull())
      await user.click(screen.getByRole('button', { name: 'Split video' }))
      const atFieldOpen = await screen.findByRole('textbox', { name: 'Split at' })

      // Test server refusal displayed under field.
      server.use(
        http.post('*/api/sources/:id/split', () => HttpResponse.json({ detail: 'split refused by server' }, { status: 400 }), {
          once: true,
        }),
      )
      await user.clear(atFieldOpen)
      await user.type(atFieldOpen, '10:00')
      await user.click(screen.getByRole('button', { name: 'Split here' }))
      await waitFor(() => expect(atFieldOpen).toHaveAccessibleDescription(/split refused by server/))

      // Successful split with custom name under a project route.
      const nameField = screen.getByRole('textbox', { name: 'Second video name' })
      await user.type(nameField, 'Evening tape.mkv')
      await user.click(screen.getByRole('button', { name: 'Try again' }))
      const link = await screen.findByRole('link', { name: 'Evening tape.mkv' })
      expect(link).toHaveAttribute('href', expect.stringMatching(/^\/projects\/1\/sources\/\d+$/))
    })

    it('prefills split time from the playhead and links standalone sources', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Play scene 2' }))
      await user.click(screen.getByRole('button', { name: 'Split video' }))
      const atField = await screen.findByRole('textbox', { name: 'Split at' })
      expect(atField).toHaveValue('6:58')
      await user.click(screen.getByRole('button', { name: 'Split here' }))
      const link = await screen.findByRole('link', { name: /Part 2/ })
      expect(link).toHaveAttribute('href', expect.stringMatching(/^\/sources\/\d+$/))

      // Export a full-pipeline still from the tape preview player
      const urls: string[] = []
      server.use(
        http.get('*/api/sources/:id/still', ({ request }) => {
          urls.push(request.url)
          return new HttpResponse(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
            headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="tape.png"' },
          })
        }),
      )
      const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:tape-still')
      const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
      const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
      await user.click(screen.getByRole('button', { name: 'Export still' }))
      await waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(1))
      expect(urls).toEqual([expect.stringMatching(/\/api\/sources\/5\/still\?at=0\.000$/)])
      createUrl.mockRestore()
      revokeUrl.mockRestore()
      clickSpy.mockRestore()

      // Record a 1-5 moment rating from the tape preview player
      await user.click(screen.getByRole('button', { name: 'Rate 5 (best)' }))
      expect(await screen.findByRole('button', { name: /Rating 5 at/ })).toBeInTheDocument()
    })

    it('deletes a chapter at the start by trimming clip_start and at the end by trimming clip_end', async () => {
      const { user } = openApp('/projects/1/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Delete chapter 1' }))
      const chapterDialog = await screen.findByRole('dialog', { name: 'Delete chapter 1' })
      expect(within(chapterDialog).getByText(/Trims the start of this video/)).toBeInTheDocument()
      await user.click(within(chapterDialog).getByRole('button', { name: 'Delete chapter 1' }))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Delete chapter 1' })).not.toBeInTheDocument())
      expect(mock.sources.find(s => s.id === 5)?.clip_start).toBe(tapeScenes.chapters?.[0].end)
    })

    it('deletes the final chapter by trimming clip_end', async () => {
      const { user } = openApp('/projects/1/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Delete chapter 3' }))
      const chapterDialog = await screen.findByRole('dialog', { name: 'Delete chapter 3' })
      expect(within(chapterDialog).getByText(/Trims the end of this video/)).toBeInTheDocument()
      await user.click(within(chapterDialog).getByRole('button', { name: 'Delete chapter 3' }))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Delete chapter 3' })).not.toBeInTheDocument())
      expect(mock.sources.find(s => s.id === 5)?.clip_end).toBe(tapeScenes.chapters?.[2].start)
    })

    it('deletes a middle scene by splitting into a group, shows sibling parts, and offers shot delete', async () => {
      const { user } = openApp('/projects/1/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Delete scene 2' }))
      const sceneDialog = await screen.findByRole('dialog', { name: 'Delete scene 2' })
      expect(within(sceneDialog).getByText(/Splits this video around/)).toBeInTheDocument()
      await user.click(within(sceneDialog).getByRole('button', { name: 'Delete scene 2' }))
      expect(await screen.findByRole('link', { name: /Part 2/ })).toBeInTheDocument()
      const groupList = await screen.findByRole('list', { name: /Parts of/ })
      expect(within(groupList).getByText(/Part 1:/)).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: 'Ungroup' }))
      await waitFor(() => expect(screen.queryByRole('list', { name: /Parts of/ })).not.toBeInTheDocument())

      await user.click(within(list).getByText('The shots of scene 1'))
      const shots = await within(list).findByRole('list', { name: 'Shots of scene 1' })
      await user.click(within(shots).getByRole('button', { name: 'Delete shot 1' }))
      const shotDialog = await screen.findByRole('dialog', { name: 'Delete shot 1' })
      await user.click(within(shotDialog).getByRole('button', { name: 'Cancel' }))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Delete shot 1' })).not.toBeInTheDocument())

      // Confirm deleting shot 1
      await user.click(within(shots).getByRole('button', { name: 'Delete shot 1' }))
      const shotDialog2 = await screen.findByRole('dialog', { name: 'Delete shot 1' })
      await user.click(within(shotDialog2).getByRole('button', { name: 'Delete shot 1' }))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Delete shot 1' })).not.toBeInTheDocument())
      expect(mock.sources.find(s => s.id === 5)?.clip_start).toBe(tapeScenes.scenes[0].cuts[0].end)
    })

    it('shows standalone sibling links in SourceGroupBar, handles group load errors, and surfaces a refused delete error', async () => {
      const { user } = openApp('/sources/5')
      const list = await screen.findByRole('list', { name: 'Chapters' })

      // Server error during delete shows an alert inside the popover
      server.use(
        http.delete('*/api/sources/:id/chapters/:chapter', () => HttpResponse.json({ detail: 'Cannot trim right now' }, { status: 400 })),
      )
      await user.click(within(list).getByRole('button', { name: 'Delete chapter 1' }))
      const chDialog = await screen.findByRole('dialog', { name: 'Delete chapter 1' })
      await user.click(within(chDialog).getByRole('button', { name: 'Delete chapter 1' }))
      expect(await within(chDialog).findByRole('alert')).toHaveTextContent('Cannot trim right now')
      await user.click(within(chDialog).getByRole('button', { name: 'Cancel' }))

      // Simulate a transient error loading the group bar, then retry to see standalone sibling links
      let failOnce = true
      server.use(
        http.get('*/api/source-groups/:id', () => {
          if (failOnce) {
            failOnce = false
            return HttpResponse.json({ detail: 'Group service unavailable' }, { status: 500 })
          }
          return undefined
        }),
      )
      await user.click(within(list).getByRole('button', { name: 'Delete scene 2' }))
      const sceneDialog = await screen.findByRole('dialog', { name: 'Delete scene 2' })
      await user.click(within(sceneDialog).getByRole('button', { name: 'Delete scene 2' }))
      const errAlert = await screen.findByRole('alert')
      expect(errAlert).toHaveTextContent(/The group’s parts could not be read/)
      await user.click(within(errAlert).getByRole('button', { name: 'Try again' }))
      const groupList = await screen.findByRole('list', { name: /Parts of/ })
      const sibling = within(groupList).getByRole('link', { name: /Part 2:/ })
      expect(sibling).toHaveAttribute('href', expect.stringMatching(/^\/sources\/\d+$/))
    })

    it('resets a clipped video back to the full source', async () => {
      const { user } = openApp('/sources/5')
      await screen.findByRole('list', { name: 'Chapters' })
      expect(screen.queryByRole('button', { name: 'Reset to full video' })).not.toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: 'Split video' }))
      await user.click(await screen.findByRole('button', { name: 'Split here' }))
      await screen.findByRole('link', { name: /Part 2/ })

      // After splitting at 1:30:06, the clipped duration is half; opening Split video shows 45:03.
      await user.click(screen.getByRole('button', { name: 'Split video' }))
      expect(await screen.findByRole('textbox', { name: 'Split at' })).toHaveValue('45:03')
      await user.keyboard('{Escape}')

      const resetBtn = await screen.findByRole('button', { name: 'Reset to full video' })
      await user.click(resetBtn)
      await waitFor(() => {
        expect(screen.queryByRole('button', { name: 'Reset to full video' })).not.toBeInTheDocument()
      })
      expect(screen.queryByRole('link', { name: /Part 2/ })).not.toBeInTheDocument()

      // Full duration is restored (midpoint back to 1:30:06 instead of 45:03).
      await user.click(screen.getByRole('button', { name: 'Split video' }))
      expect(await screen.findByRole('textbox', { name: 'Split at' })).toHaveValue('1:30:06')
      await user.keyboard('{Escape}')

      // Resetting a grouped part also dissolves/invalidates its SourceGroup.
      const list = await screen.findByRole('list', { name: 'Chapters' })
      await user.click(within(list).getByRole('button', { name: 'Delete scene 2' }))
      const sceneDialog = await screen.findByRole('dialog', { name: 'Delete scene 2' })
      await user.click(within(sceneDialog).getByRole('button', { name: 'Delete scene 2' }))
      await screen.findByRole('list', { name: /Parts of/ })
      await user.click(await screen.findByRole('button', { name: 'Reset to full video' }))
      await waitFor(() => {
        expect(screen.queryByRole('list', { name: /Parts of/ })).not.toBeInTheDocument()
      })
    })

    it('splits at an exact frame number from a sub-second playhead or #frame input', async () => {
      const sentBodies: Array<Record<string, unknown>> = []
      server.use(
        http.post('*/api/sources/:id/split', async ({ request }) => {
          sentBodies.push((await request.clone().json()) as Record<string, unknown>)
          return undefined
        }),
      )
      const { user } = openApp('/sources/5')
      await screen.findByRole('list', { name: 'Chapters' })

      // Sub-second playhead time (10.04s at 25 fps = frame 251) prefills #251 directly.
      const video = document.querySelector('video')
      expect(video).not.toBeNull()
      if (video) {
        video.currentTime = 10.04
        video.dispatchEvent(new Event('timeupdate'))
      }
      await user.click(screen.getByRole('button', { name: 'Split video' }))
      const atField = await screen.findByRole('textbox', { name: 'Split at' })
      expect(atField).toHaveValue('#251')
      await user.click(screen.getByRole('button', { name: 'Split here' }))
      await screen.findByRole('link', { name: /Part 2/ })
      expect(sentBodies).toEqual([{ at_frame: 251, name: null }])
    })

    it('falls back to timestamp splitting when the source has no frame rate', async () => {
      const target = mock.sources.find(s => s.id === 5)
      if (target?.video) target.video.rate = null
      const sentBodies: Array<Record<string, unknown>> = []
      server.use(
        http.post('*/api/sources/:id/split', async ({ request }) => {
          sentBodies.push((await request.clone().json()) as Record<string, unknown>)
          return undefined
        }),
      )
      const { user } = openApp('/sources/5')
      await screen.findByRole('list', { name: 'Chapters' })

      await user.click(screen.getByRole('button', { name: 'Split video' }))
      const atField = await screen.findByRole('textbox', { name: 'Split at' })
      await user.clear(atField)
      await user.type(atField, '45')
      await user.click(screen.getByRole('button', { name: 'Split here' }))
      await screen.findByRole('link', { name: /Part 2/ })
      expect(sentBodies).toEqual([{ at: 45, name: null }])
    })
  })

  describe('Stills tab', () => {
    it('shows extracted stills, opens the lightbox with details, and jumps to the moment', async () => {
      const { user } = openApp('/sources/5?view=stills')
      expect(await screen.findByText(/^5\sstills$/)).toBeInTheDocument()
      const panTile = await screen.findByRole('row', { name: /Still at 0:14 \(Pan\)/ })
      await user.click(panTile)

      const dialog = await screen.findByRole('dialog', { name: /Stills of/ })
      expect(within(dialog).getByText('Selected for')).toBeInTheDocument()
      expect(within(dialog).getByText('Pan')).toBeInTheDocument()
      expect(within(dialog).getByText('Faces')).toBeInTheDocument()
      expect(within(dialog).getByText('Sharpness')).toBeInTheDocument()

      // Export full PNG from the lightbox, then jump to moment.
      await user.click(within(dialog).getByRole('button', { name: 'Export still' }))
      await user.click(within(dialog).getByRole('button', { name: 'Jump to moment' }))
      await waitFor(() => expect(screen.queryByRole('dialog', { name: /Stills of/ })).not.toBeInTheDocument())

      // Open a 0-face still and close with Escape to exercise Lightbox onOpenChange + no-faces branch.
      const zeroFaceTile = await screen.findByRole('row', { name: /Still at 0:27 \(Pan\)/ })
      await user.click(zeroFaceTile)
      const dialog2 = await screen.findByRole('dialog', { name: /Stills of/ })
      expect(within(dialog2).queryByText('Faces')).not.toBeInTheDocument()
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('dialog', { name: /Stills of/ })).not.toBeInTheDocument())
    })

    it('shows only in-range stills and file-time details for a clipped source', async () => {
      const target = mock.sources.find(s => s.id === 5)
      if (target) {
        target.clip_start = 10
        target.clip_end = 50
      }
      const { user } = openApp('/projects/1/sources/5?view=stills')
      expect(await screen.findByText(/^3\sstills in this clip \(5 across the full file\)$/)).toBeInTheDocument()
      // 14s file_time - 10s clip_start = 0:04 clip time.
      const panTile = await screen.findByRole('row', { name: /Still at 0:04 \(Pan\)/ })
      await user.click(panTile)

      const dialog = await screen.findByRole('dialog', { name: /Stills of/ })
      expect(within(dialog).getByText('File time')).toBeInTheDocument()
      expect(within(dialog).getByText('0:14')).toBeInTheDocument()
      await user.click(within(dialog).getByRole('button', { name: 'Export still' }))
    })

    it('shows a waiting state before stills are extracted and an empty state when none fall in range', async () => {
      server.use(
        http.get('*/api/sources/:id/stills', ({ params }) =>
          HttpResponse.json({
            ready: false,
            source_id: Number(params.id),
            duration: 90.0,
            clip_start: null,
            clip_end: null,
            total_in_file: 0,
            stills: [],
          }),
        ),
      )
      openApp('/sources/5?view=stills')
      expect(await screen.findByText('Stills are still being extracted')).toBeInTheDocument()
    })

    it('shows an empty state when stills are ready but none fall in the clip range', async () => {
      server.use(
        http.get('*/api/sources/:id/stills', ({ params }) =>
          HttpResponse.json({
            ready: true,
            source_id: Number(params.id),
            duration: 1.0,
            clip_start: 100.0,
            clip_end: 101.0,
            total_in_file: 5,
            stills: [],
          }),
        ),
      )
      openApp('/sources/5?view=stills')
      expect(await screen.findByText('No stills in this range')).toBeInTheDocument()
    })
  })
})
