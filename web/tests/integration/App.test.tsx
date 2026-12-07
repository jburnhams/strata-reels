import { describe, expect, it } from 'vitest'
import { openApp, screen, within } from '../utils/render'

describe('the app frame', () => {
  it('marks the current screen in the menu and moves between screens by link', async () => {
    const { user, router } = openApp('/')
    const menu = screen.getByRole('navigation', { name: 'Main' })
    expect(within(menu).getByRole('link', { name: 'Projects' })).toHaveAttribute('aria-current', 'page')
    expect(await screen.findByRole('heading', { level: 1, name: 'Projects' })).toBeInTheDocument()
    expect(router.state.location.pathname).toBe('/projects')

    await user.click(within(menu).getByRole('link', { name: 'Settings' }))
    expect(await screen.findByRole('heading', { level: 1, name: 'Settings' })).toBeInTheDocument()
    expect(router.state.location.pathname).toBe('/settings')
    expect(within(menu).getByRole('link', { name: 'Settings' })).toHaveAttribute('aria-current', 'page')
  })

  it('sends the older list links to the projects list', async () => {
    for (const path of ['/sources?sort=length.desc', '/reels']) {
      const { router, unmount } = openApp(path)
      expect(await screen.findByRole('heading', { level: 1, name: 'Projects' })).toBeInTheDocument()
      expect(router.state.location.pathname).toBe('/projects')
      unmount()
    }
  })

  it('says when a path has no screen, with the way back', async () => {
    const { user, router } = openApp('/old/bookmark')
    expect(screen.getByRole('heading', { level: 1, name: 'No such page' })).toBeInTheDocument()
    expect(screen.getByText('There is nothing at /old/bookmark')).toBeInTheDocument()
    await user.click(screen.getByRole('link', { name: 'Go to projects' }))
    expect(router.state.location.pathname).toBe('/projects')
  })

  it('renders in the dark scheme', async () => {
    openApp('/system', { colorScheme: 'dark' })
    expect(await screen.findByRole('heading', { level: 1, name: 'System' })).toBeInTheDocument()
    expect(document.documentElement).toHaveClass('dark')
  })
})
