import { describe, expect, it } from 'vitest'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock } from '../utils/server'

describe('Colour tab', () => {
  it('shows each source three ways and how far apart they are, and keeps no look until it is tagged', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    const sources = await screen.findByRole('list', { name: 'Sources' })
    expect(within(sources).getAllByRole('listitem').length).toBeGreaterThan(1) // the sound is left out
    expect((await screen.findAllByRole('img', { name: /as shot/ })).length).toBeGreaterThan(1)
    expect(screen.getAllByRole('img', { name: /colour fixed/ }).length).toBeGreaterThan(1)
    const header = await screen.findByText(/lower is closer/)
    const [, fixed0, look0] = /colour fixed ([\d.]+), with the look ([\d.]+)/.exec(header.textContent ?? '') ?? []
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
    expect(boxes.every(b => (b as HTMLInputElement).checked)).toBe(true) // all, until one is unticked
    await user.click(boxes[0] as HTMLElement)
    await user.click(boxes[1] as HTMLElement)
    await user.click(boxes[1] as HTMLElement) // ticked again
    await user.click(await screen.findByRole('radio', { name: /Cool day/ }))
    const tag = await screen.findByRole('button', { name: new RegExp(`Tag ${boxes.length - 1}\\ssources`) })
    await user.click(tag)
    await waitFor(() => expect(Object.keys(mock.projects[0]?.sourceLooks ?? {}).length).toBe(boxes.length - 1))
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
    expect((await screen.findAllByText(/warm light, about 3200 K, normal/)).length).toBeGreaterThan(0)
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

  it('says so when the project has nothing with a picture', async () => {
    mock.projects[0]!.sourceIds = []
    openApp('/projects/1?tab=colour')
    expect(await screen.findByText('Nothing to match')).toBeInTheDocument()
  })
})
