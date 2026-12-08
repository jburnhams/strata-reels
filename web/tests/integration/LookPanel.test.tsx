import { describe, expect, it } from 'vitest'
import { openApp, screen, waitFor } from '../utils/render'
import { mock } from '../utils/server'

describe('Look tab', () => {
  it('shows the footage with no look, then with the look chosen, and keeps nothing until it is applied', async () => {
    const { user, router } = openApp('/projects/1?tab=look')
    const none = await screen.findByRole('radio', { name: /No look/ })
    expect(none).toBeChecked()
    expect((await screen.findAllByRole('img', { name: /as shot/ })).length).toBe(3)
    expect(screen.getByRole('button', { name: 'Apply look' })).toBeDisabled()

    await user.click(await screen.findByRole('radio', { name: /Warm slide/ }))
    const pictures = await screen.findAllByRole('img', { name: /with the look/ })
    expect(pictures[0]?.getAttribute('src')).toContain('look=builtin%3Awarm_slide')
    expect(mock.projects[0]?.look ?? null).toBeNull()
    expect(router.state.location.search).toBe('?tab=look')

    await user.click(screen.getByRole('button', { name: 'Apply look' }))
    await waitFor(() => expect(mock.projects[0]?.look).toBe('builtin:warm_slide'))
    expect(await screen.findByRole('button', { name: 'Applied' })).toBeInTheDocument()
  })

  it('can take the look off again', async () => {
    mock.projects[0]!.look = 'builtin:cool_day'
    const { user } = openApp('/projects/1?tab=look')
    expect(await screen.findByRole('radio', { name: /Cool day/ })).toBeChecked()
    await user.click(screen.getByRole('radio', { name: /No look/ }))
    await user.click(screen.getByRole('button', { name: 'Apply look' }))
    await waitFor(() => expect(mock.projects[0]?.look).toBeNull())
  })
})
