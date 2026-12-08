import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { projectsEmpty, projectsError } from '../../src/mocks/handlers'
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
