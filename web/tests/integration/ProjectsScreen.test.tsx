import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { projectsEmpty, projectsError } from '../../src/mocks/handlers'
import { tapePeople } from '../../src/mocks/tape'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

describe('Projects', () => {
  it('lists the projects with how much each holds', async () => {
    openApp('/projects')
    const table = await screen.findByRole('grid', { name: /Projects/ })
    const row = within(table).getByRole('row', { name: /Library/ })
    expect(row).toHaveTextContent(/Library\s*5\s*2/)
    expect(await screen.findByText(/^1\sproject holding 5\ssources and 2\sreels\.$/)).toBeInTheDocument()
  })

  it('opens a project on its sources, and on its reels by the tab', async () => {
    const { user, router } = openApp('/projects')
    await user.click(await screen.findByRole('link', { name: 'Library' }))
    expect(router.state.location.pathname).toBe('/projects/1')
    expect(await screen.findByRole('grid', { name: /Sources/ })).toBeInTheDocument()
    await user.click(screen.getByRole('tab', { name: 'Reels' }))
    expect(router.state.location.search).toBe('?tab=reels')
    expect(await screen.findByRole('grid', { name: /Reels/ })).toBeInTheDocument()
  })

  it('adds up who is named across the tapes, and says which tapes are not counted', async () => {
    mock.people[4] = {
      ...structuredClone(tapePeople),
      people: [...structuredClone(tapePeople.people.slice(0, 1)), { id: 9, name: null, tracks: 1, seconds: 4, face: null, crop: null }],
    } // Tom is on a second tape, and someone with no picture
    const { user } = openApp('/projects/1?tab=people')
    const list = await screen.findByRole('list', { name: 'People in this project' })
    expect(await screen.findByText(/^4\speople named; 3\stapes not counted yet/)).toBeInTheDocument()
    const tapes = within(list).getByRole('list', { name: 'Tapes with Tom' })
    expect(within(tapes).getAllByRole('link')).toHaveLength(2)
    expect(within(list).getByText(/seen 76 times/)).toBeInTheDocument()
    await user.click(within(tapes).getAllByRole('link')[0] as HTMLElement)
    expect(await screen.findByRole('tab', { name: 'People', selected: true })).toBeInTheDocument()
  })

  it('lists each song once with every tape and stretch it plays, and names the tapes it did not ask', async () => {
    const asked = { has_music: true, ready: true, identifying: false, model: 'shazamio', queried: 2, music_s: 40, named_music_s: 30 }
    mock.songs[5] = {
      ...asked,
      songs: [{ start: 20, end: 42, title: 'Happy New Year', artist: 'ABBA', url: 'https://example.com/song', backend: 'shazamio' }],
    }
    mock.songs[4] = {
      ...asked,
      songs: [
        { start: 100, end: 130, title: 'happy new year', artist: 'Abba', url: null, backend: null },
        { start: 5, end: 15, title: 'Carol', artist: 'Choir', url: null, backend: null },
      ],
    }
    mock.songs[3] = { ...asked, ready: false, songs: [] } // split, never asked
    const { user, router } = openApp('/projects/1?tab=songs')
    const list = await screen.findByRole('list', { name: 'Songs in this project' })
    expect(within(list).getAllByRole('link', { name: 'Happy New Year' })).toHaveLength(1)
    expect(within(list).getByRole('list', { name: 'Where Happy New Year plays' }).querySelectorAll('li')).toHaveLength(2)
    expect(within(list).getByText(/0:52 in all/)).toBeInTheDocument()
    expect(await screen.findByText(/^2\ssongs; 1\stape not asked yet \(.*\), 2\stapes with no music split out/)).toBeInTheDocument()
    await user.click(within(within(list).getByRole('list', { name: 'Where Carol plays' })).getByRole('link'))
    expect(router.state.location.search).toBe('?view=tracks')
  })

  it('teaches how songs get found when there are none', async () => {
    openApp('/projects/1?tab=songs')
    expect(await screen.findByText('No songs found yet')).toBeInTheDocument()
    expect(await screen.findByText(/^No songs found; 5\stapes with no music split out/)).toBeInTheDocument()
  })

  it('teaches where names come from when nobody is named', async () => {
    mock.projects[0]?.sourceIds.splice(0, mock.projects[0].sourceIds.length, 1)
    openApp('/projects/1?tab=people')
    expect(await screen.findByText('Nobody is named yet', { selector: 'h2, h3, p' })).toBeInTheDocument()
  })

  it('makes a project and opens it empty', async () => {
    const { user, router } = openApp('/projects')
    await user.type(await screen.findByRole('textbox', { name: 'Make a project' }), 'Weddings')
    await user.click(screen.getByRole('button', { name: 'Make project' }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/projects/2'))
    expect(await screen.findByRole('heading', { level: 1, name: 'Weddings' })).toBeInTheDocument()
    expect(await screen.findByText('No footage yet')).toBeInTheDocument()
    expect(mock.projects.map(p => p.name)).toEqual(['Library', 'Weddings'])
  })

  it('asks for a name, and says why the server refused one', async () => {
    const { user } = openApp('/projects')
    const field = await screen.findByRole('textbox', { name: 'Make a project' })
    await user.click(screen.getByRole('button', { name: 'Make project' }))
    expect(field).toHaveAccessibleDescription(/Enter a name/)
    await user.type(field, 'Library')
    await user.click(screen.getByRole('button', { name: 'Make project' }))
    await waitFor(() => expect(field).toHaveAccessibleDescription(/there is already a project called Library/))
    expect(mock.projects).toHaveLength(1)
  })

  it('teaches where footage goes when there is no project', async () => {
    server.use(projectsEmpty)
    openApp('/projects')
    expect(await screen.findByText('No projects yet')).toBeInTheDocument()
  })

  it('says the server could not answer, and when a project does not exist', async () => {
    server.use(projectsError)
    openApp('/projects')
    expect(await screen.findByRole('alert')).toHaveTextContent('The server could not answer (503)')
  })

  it('says when there is no such project', async () => {
    server.use(http.get('*/api/projects/9', () => HttpResponse.json({ detail: 'there is no project 9' }, { status: 404 })))
    openApp('/projects/9')
    expect(await screen.findByRole('alert')).toHaveTextContent('there is no project 9')
  })
})
