import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { openApp, screen, waitFor } from '../utils/render'
import { mock, server } from '../utils/server'

describe('Look tab', () => {
  it('shows the footage with no look, then with the look chosen, and keeps nothing until it is applied', async () => {
    const { user, router } = openApp('/projects/1?tab=look')
    const none = await screen.findByRole('radio', { name: /No look/ })
    expect(none).toBeChecked()
    expect((await screen.findAllByRole('img', { name: /colour fixed/ })).length).toBe(3)
    expect(screen.getByRole('button', { name: 'Apply look' })).toBeDisabled()

    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    const pictures = await screen.findAllByRole('img', { name: /with the look/ })
    expect(pictures[0]?.getAttribute('src')).toContain('fix=true')
    expect(pictures[0]?.getAttribute('src')).toContain('look=builtin%3Awarm-slide')
    expect(mock.projects[0]?.look ?? null).toBeNull()
    expect(router.state.location.search).toBe('?tab=look')

    await user.click(screen.getByRole('button', { name: 'Apply look' }))
    await waitFor(() => expect(mock.projects[0]?.look).toBe('builtin:warm-slide'))
    expect(await screen.findByRole('button', { name: 'Applied' })).toBeInTheDocument()
  })

  it('can take the look off again', async () => {
    mock.projects[0]!.look = 'builtin:cool-day'
    const { user } = openApp('/projects/1?tab=look')
    expect(await screen.findByRole('radio', { name: /Cool day/ })).toBeChecked()
    await user.click(screen.getByRole('radio', { name: /No look/ }))
    await user.click(screen.getByRole('button', { name: 'Apply look' }))
    await waitFor(() => expect(mock.projects[0]?.look).toBeNull())
  })

  it('asks the server for the footage as shot when no look is chosen', async () => {
    openApp('/projects/1?tab=look')
    const pictures = await screen.findAllByRole('img', { name: /colour fixed/ })
    expect(pictures[0]?.getAttribute('src')).not.toContain('look=')
  })

  it('shows the empty state for a project with no footage', async () => {
    mock.projects[0]!.sourceIds = []
    openApp('/projects/1?tab=look')
    expect(await screen.findByText('Nothing to show it on')).toBeInTheDocument()
  })

  it('says why the server refused a look, and keeps the choice to try again', async () => {
    server.use(
      http.put('*/api/projects/1/look', () => HttpResponse.json({ detail: 'there is no look builtin:warm-slide' }, { status: 400 })),
    )
    const { user } = openApp('/projects/1?tab=look')
    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    await user.click(screen.getByRole('button', { name: 'Apply look' }))
    expect(await screen.findByText(/there is no look/)).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /Warm slide/ })).toBeChecked()
  })

  it('fixes each shot by default, shows the footage as shot with the switch off, and keeps the choice when applied', async () => {
    const { user } = openApp('/projects/1?tab=look')
    const fix = await screen.findByRole('switch', { name: /Fix each shot/ })
    expect(fix).toBeChecked()
    await user.click(fix)
    const shot = await screen.findAllByRole('img', { name: /as shot/ })
    expect(shot[0]?.getAttribute('src')).toContain('fix=false')
    await user.click(screen.getByRole('button', { name: 'Apply look' }))
    await waitFor(() => expect(mock.projects[0]?.neutralise).toBe(false))
  })
})
