import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

describe('Colour tab', () => {
  it('shows each source three ways and how far apart they are, and keeps no look until it is tagged', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    const sources = await screen.findByRole('list', { name: 'Sources' })
    expect(within(sources).getAllByRole('listitem').length).toBeGreaterThan(1) // the sound is left out
    expect((await screen.findAllByRole('img', { name: /as shot/ })).length).toBeGreaterThan(1)
    expect(screen.getAllByRole('img', { name: /colour fixed/ }).length).toBeGreaterThan(1)
    const header = await screen.findByText(/lower is closer/)
    const [, fixed0, look0] = /colour fixed ([\d.]+), with the look ([\d.]+)/.exec(header.textContent ?? '') ?? []
    expect(fixed0).toMatch(/^[\d.]+$/) // a number to compare, not a missing mark
    expect(look0).toBe(fixed0) // no look chosen: the third way is the second

    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    const withLook = await screen.findAllByRole('img', { name: /with the look/ })
    expect(withLook[0]?.getAttribute('src')).toContain('look=builtin%3Awarm-slide')
    await waitFor(() => {
      const [, fixed, look] =
        /colour fixed ([\d.]+), with the look ([\d.]+)/.exec(screen.getByText(/lower is closer/).textContent ?? '') ?? []
      expect(Number(look)).toBeLessThan(Number(fixed)) // the set's spread fell with the look
    })
    expect(mock.projects[0]?.sourceLooks).toBeUndefined()
  })

  it('tags the ticked sources and no others, in this project', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    const sources = await screen.findByRole('list', { name: 'Sources' })
    const boxes = within(sources).getAllByRole('checkbox')
    const members = mock.projects[0]!.sourceIds.filter(id => mock.sources.find(s => s.id === id)?.kind !== 'audio')
    expect(boxes.every(b => (b as HTMLInputElement).checked)).toBe(true) // all, until one is unticked
    await user.click(boxes[0] as HTMLElement)
    await user.click(boxes[1] as HTMLElement)
    await user.click(boxes[1] as HTMLElement) // ticked again
    await user.click(await screen.findByRole('radio', { name: /Cool day/ }))
    const tag = await screen.findByRole('button', { name: new RegExp(`Tag ${boxes.length - 1}\\ssources`) })
    await user.click(tag)
    await waitFor(() => expect(Object.keys(mock.projects[0]?.sourceLooks ?? {}).length).toBe(boxes.length - 1))
    const wanted = within(sources)
      .getAllByRole('checkbox')
      .flatMap((b, i) => ((b as HTMLInputElement).checked ? (members[i] ?? []) : []))
    expect(
      Object.keys(mock.projects[0]?.sourceLooks ?? {})
        .map(Number)
        .sort(),
    ).toEqual([...wanted].sort()) // the ticked ones, not just as many
    expect(Object.values(mock.projects[0]?.sourceLooks ?? {}).every(v => v.look === 'builtin:cool-day')).toBe(true)
    expect(await screen.findAllByText(/Tagged: Cool day at 100%/)).not.toHaveLength(0)
    expect(await screen.findByRole('button', { name: 'Tagged' })).toBeInTheDocument()
  })

  it('takes a look off when no look is chosen', async () => {
    const first = mock.sources.find(s => s.kind !== 'audio')!.id
    mock.projects[0]!.sourceLooks = { [first]: { look: 'builtin:cool-day', strength: 1 } }
    const { user } = openApp('/projects/1?tab=colour')
    expect(await screen.findAllByText(/Tagged: Cool day/)).toHaveLength(1)
    await user.click(await screen.findByRole('button', { name: /Take the look off \d+\ssources/ }))
    await waitFor(() => expect(mock.projects[0]?.sourceLooks).toEqual({}))
  })

  it('says what the light is where it is known, unclear or unread, and that a source has no picture yet', async () => {
    openApp('/projects/1?tab=colour')
    expect((await screen.findAllByText(/warm light, about 3,200 K, normal/)).length).toBeGreaterThan(0)
    expect(screen.getByText(/Light unclear, normal \(low confidence\)/)).toBeInTheDocument()
    expect(screen.getByText(/No picture of it yet/)).toBeInTheDocument()
  })

  it('names a look by its id when the server no longer offers it, and has no spread for one source', async () => {
    const first = mock.sources.find(s => s.kind !== 'audio')!.id
    mock.projects[0]!.sourceIds = [first]
    mock.projects[0]!.sourceLooks = { [first]: { look: 'builtin:gone', strength: 0.5 } }
    openApp('/projects/1?tab=colour')
    expect(await screen.findByText(/Tagged: builtin:gone at 50%/)).toBeInTheDocument()
    expect(screen.getByText(/lower is closer/).textContent).toContain('as shot –, colour fixed –, with the look –')
  })

  it('says the server could not answer', async () => {
    server.use(http.get('*/api/projects/1/colour-studio', () => new HttpResponse(null, { status: 503, statusText: 'Service Unavailable' })))
    openApp('/projects/1?tab=colour')
    expect(await screen.findByRole('alert')).toHaveTextContent('The server could not answer (503)')
  })

  it('does not call the third picture fixed when the project does not fix colour', async () => {
    mock.projects[0]!.neutralise = false
    openApp('/projects/1?tab=colour')
    expect(await screen.findByText(/colour fix off/)).toBeInTheDocument()
    const third = (await screen.findAllByRole('img', { name: /with the look/ }))[0]
    const body = await (await fetch(third?.getAttribute('src') ?? '')).text()
    expect(body).toContain('#9aa59a') // the unfixed colour of the mock's picture
  })

  it('says so when the project has nothing with a picture', async () => {
    mock.projects[0]!.sourceIds = []
    openApp('/projects/1?tab=colour')
    expect(await screen.findByText('Nothing to match')).toBeInTheDocument()
  })

  it('fits a look from a reference source and offers a .cube download', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    await screen.findByRole('list', { name: 'Sources' })
    expect(screen.queryByRole('link', { name: 'Export .cube' })).not.toBeInTheDocument()

    const select = await screen.findByRole('combobox', { name: 'Reference source' })
    const options = within(select).getAllByRole('option')
    expect(options.length).toBeGreaterThan(1)
    await user.selectOptions(select, (options[1] as HTMLOptionElement).value)

    await user.click(await screen.findByRole('button', { name: 'Fit from reference' }))
    expect(await screen.findByRole('radio', { name: /Reference:/ })).toBeChecked()
    const exportLink = await screen.findByRole('link', { name: 'Export .cube' })
    expect(exportLink.getAttribute('href')).toContain('/api/looks/export?look=ref%3A0123456789abcdef')
    expect(exportLink).toHaveAttribute('download')
  })

  it('fits with a single source and labels a stored reference look tag', async () => {
    const first = mock.sources.find(s => s.kind !== 'audio')!.id
    mock.projects[0]!.sourceIds = [first]
    mock.projects[0]!.sourceLooks = { [first]: { look: 'ref:abcdef0123456789', strength: 0.75 } }
    const { user } = openApp('/projects/1?tab=colour')
    expect(await screen.findByText(/Tagged: Reference look \(abcdef\) at 75%/)).toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: 'Fit from reference' }))
    expect(await screen.findByRole('radio', { name: /Reference:/ })).toBeChecked()
  })

  it('matches exposure and colour across the set and tags per-source looks', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    await screen.findByRole('list', { name: 'Sources' })

    // Match with no shared look first (covers chosen === NONE fallback for sources without a picture)
    await user.click(await screen.findByRole('button', { name: 'Match set' }))
    expect(await screen.findByText(/Matched \(0\.\d+ stops\)/)).toBeInTheDocument()
    expect(screen.getByText(/lower is closer/).textContent).toContain('with the look 4.2')

    // Tagging commits per-source matched looks via apply-set (pictured sources get ref looks; picture-less has none)
    const nonAudio = mock.projects[0]!.sourceIds.filter(id => mock.sources.find(s => s.id === id)?.kind !== 'audio')
    const expectedLooks = Object.fromEntries(
      nonAudio.filter((_, i) => i !== 2).map(id => [id, { look: `ref:${String(id).padStart(16, 'a')}`, strength: 1 }]),
    )
    await user.click(await screen.findByRole('button', { name: /Tag \d+\ssources/ }))
    await waitFor(() => expect(mock.projects[0]?.sourceLooks).toEqual(expectedLooks))

    // Choosing a look and changing strength clears the match; matching again includes the shared look
    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    expect(screen.queryByText(/Matched \(0\.\d+ stops\)/)).not.toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: /Match set|Matched/ }))
    expect(await screen.findByText(/Matched \(0\.\d+ stops\)/)).toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: /Tag \d+\ssources|Tagged/ }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Tagged' })).toBeInTheDocument())

    // Adjusting strength, exposure, or colour match clears matched state
    const strengthSlider = screen.getByRole('slider', { name: 'Strength' })
    strengthSlider.focus()
    await user.keyboard('{ArrowLeft}')
    await waitFor(() => expect(screen.queryByText(/Matched \(0\.\d+ stops\)/)).not.toBeInTheDocument())

    await user.click(await screen.findByRole('button', { name: /Match set|Matched/ }))
    expect(await screen.findByText(/Matched \(0\.\d+ stops\)/)).toBeInTheDocument()
    const expSlider = screen.getByRole('slider', { name: 'Exposure match' })
    expSlider.focus()
    await user.keyboard('{ArrowLeft}')
    await waitFor(() => expect(screen.queryByText(/Matched \(0\.\d+ stops\)/)).not.toBeInTheDocument())

    await user.click(await screen.findByRole('button', { name: /Match set|Matched/ }))
    expect(await screen.findByText(/Matched \(0\.\d+ stops\)/)).toBeInTheDocument()
    const colSlider = screen.getByRole('slider', { name: 'Colour match (optional)' })
    colSlider.focus()
    await user.keyboard('{ArrowRight}')
    await waitFor(() => expect(screen.queryByText(/Matched \(0\.\d+ stops\)/)).not.toBeInTheDocument())
  })

  it('applies project-wide look and colour-fix toggle from the unified Colour tab', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    await screen.findByRole('list', { name: 'Sources' })

    const applyProject = screen.getByRole('button', { name: 'Apply to project' })
    expect(applyProject).toBeDisabled()
    await user.click(screen.getByRole('switch', { name: /Fix each shot's colour first/ }))
    expect(applyProject).toBeEnabled()
    await user.click(applyProject)
    await waitFor(() => expect(mock.projects[0]?.neutralise).toBe(false))
    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    await user.click(screen.getByRole('button', { name: /Apply to project|Applied/ }))
    await waitFor(() => expect(mock.projects[0]?.look).toBe('builtin:warm-slide'))
  })

  it('opens a full-size strata-react Compare dialog when clicking any source picture', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    await screen.findByRole('list', { name: 'Sources' })

    const asShotImgs = await screen.findAllByRole('img', { name: /as shot/ })
    await user.click(asShotImgs[0]!)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('button', { name: 'As shot vs Colour fixed' })).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'As shot vs Colour fixed' }))
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    const fixedImgs = await screen.findAllByRole('img', { name: /colour fixed/ })
    await user.click(fixedImgs[0]!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    const lookImgs = await screen.findAllByRole('img', { name: /with the look/ })
    await user.click(lookImgs[0]!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('generates and plays a preview video of a clip with or without a look', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    await screen.findByRole('list', { name: 'Sources' })

    const previewBtns = screen.getAllByRole('button', { name: 'Preview video' })
    await user.click(previewBtns[0]!)
    const videoDialog = await screen.findByRole('dialog')
    const video = videoDialog.querySelector('video')
    expect(video).not.toBeNull()
    expect(video?.getAttribute('src')).toContain('/api/looks/video-previews/')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    await user.click(screen.getAllByRole('button', { name: /Preview video|Ready/ })[0]!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('ignores a stale match-set response when draft settings change mid-flight', async () => {
    let release!: () => void
    server.use(
      http.post('*/api/projects/1/colour-studio/match-set', async () => {
        await new Promise<void>(r => {
          release = r
        })
        return HttpResponse.json({
          members: [{ source_id: 1, look_id: 'ref:aaaaaaaaaaaaaaaa', stops: 0.2, shift: { L: 0, a: 0, b: 0 }, scale: 1, distance: 3.1 }],
          exposure: 0.7,
          match: 0,
          target_luma: 0.18,
          spread: null,
        })
      }),
    )
    const { user } = openApp('/projects/1?tab=colour')
    await screen.findByRole('list', { name: 'Sources' })
    await user.click(await screen.findByRole('button', { name: 'Match set' }))
    await waitFor(() => expect(release).toBeDefined())
    await user.click(screen.getByRole('switch', { name: /Fix each shot's colour first/ }))
    release()
    await waitFor(() => expect(screen.getByRole('button', { name: /Match set|Matched/ })).toBeEnabled())
    expect(screen.queryByText(/Matched \(0\.\d+ stops\)/)).not.toBeInTheDocument()
  })
})
