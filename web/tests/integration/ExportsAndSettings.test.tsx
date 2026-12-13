import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { openApp, screen, waitFor } from '../utils/render'
import { mock, server } from '../utils/server'

describe('Project resolution, film grain, and full-pipeline exports', () => {
  it('switches project output resolution between preset, custom, and match-source', async () => {
    const { user } = openApp('/projects/1')
    const select = await screen.findByLabelText('Project output resolution')
    expect(select).toHaveValue('')

    await user.selectOptions(select, '1080')
    await waitFor(() => expect(mock.projects[0]?.output_height).toBe(1080))

    await user.selectOptions(select, 'custom')
    const input = await screen.findByLabelText('Custom vertical lines')
    await user.clear(input)
    await user.type(input, '900')
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    await waitFor(() => expect(mock.projects[0]?.output_height).toBe(900))

    await user.clear(input)
    await user.type(input, '901')
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(await screen.findByText(/output_height must be/)).toBeInTheDocument()

    await user.selectOptions(select, '')
    await waitFor(() => expect(mock.projects[0]?.output_height).toBeNull())
  })

  it('mounts with a saved custom resolution', async () => {
    if (mock.projects[0]) mock.projects[0].output_height = 960
    openApp('/projects/1')
    expect(await screen.findByLabelText('Project output resolution')).toHaveValue('custom')
    expect(screen.getByLabelText('Custom vertical lines')).toHaveValue(960)
  })

  it('configures and saves project-level film grain in ColourStudio', async () => {
    const { user } = openApp('/projects/1?tab=colour')
    const grainSelect = await screen.findByLabelText('Project film grain')
    expect(grainSelect).toHaveValue('')

    await user.selectOptions(grainSelect, 'shaped')
    const applyBtn = screen.getByRole('button', { name: 'Apply grain to project' })
    expect(applyBtn).toBeEnabled()
    await user.click(applyBtn)
    await waitFor(() => expect(mock.projects[0]?.grain_method).toBe('shaped'))

    // Turn grain back off (NONE -> null)
    await user.selectOptions(grainSelect, '')
    await user.click(screen.getByRole('button', { name: /Apply grain to project|Applied/ }))
    await waitFor(() => expect(mock.projects[0]?.grain_method).toBeNull())
  })

  it('shows Export buttons at source, chapter, scene, and shot levels and renders queued, running, done, and failed states', async () => {
    server.use(
      http.get('/api/sources/5/exports', () =>
        HttpResponse.json({
          project_id: 1,
          output_height: 1080,
          grain_method: 'shaped',
          items: {
            'chapter:0': {
              id: 10,
              project_id: 1,
              source_id: 5,
              kind: 'chapter',
              item_index: 0,
              target: 'chapter:0',
              job_id: 10,
              state: 'done',
              error: null,
              progress: 1,
              progress_text: 'Done',
              cached: true,
              url: '/api/exports/10/file',
              filename: 'chapter-1-export.mp4',
              width: 1440,
              height: 1080,
              bytes: 1024,
              duration_seconds: 10,
              created: '2026-12-13T07:00:00Z',
              finished: '2026-12-13T07:01:00Z',
            },
            'scene:0': {
              id: 11,
              project_id: 1,
              source_id: 5,
              kind: 'scene',
              item_index: 0,
              target: 'scene:0',
              job_id: 11,
              state: 'running',
              error: null,
              progress: 0.4,
              progress_text: 'Enhancing & upscaling',
              cached: false,
              url: null,
              filename: 'scene-1-export.mp4',
              width: 1440,
              height: 1080,
              bytes: null,
              duration_seconds: null,
              created: '2026-12-13T07:00:00Z',
              finished: null,
            },
            'shot:0': {
              id: 12,
              project_id: 1,
              source_id: 5,
              kind: 'shot',
              item_index: 0,
              target: 'shot:0',
              job_id: 12,
              state: 'failed',
              error: 'strata-models unavailable',
              progress: null,
              progress_text: null,
              cached: false,
              url: null,
              filename: 'shot-1-export.mp4',
              width: 1440,
              height: 1080,
              bytes: null,
              duration_seconds: null,
              created: '2026-12-13T07:00:00Z',
              finished: null,
            },
          },
        }),
      ),
    )

    const { user } = openApp('/projects/1/sources/5')

    // Source video Export button starts idle -> clicking replaces it with Export queued…
    const exportVideo = await screen.findByRole('button', { name: 'Export video' })
    await user.click(exportVideo)
    expect(await screen.findByText('Export queued…')).toBeInTheDocument()

    // Cached chapter export shows instant download link
    const chapterLink = screen.getByRole('link', { name: /Exported chapter 1/ })
    expect(chapterLink).toHaveAttribute('href', '/api/exports/10/file')

    // Running scene export replaces button with live stage & percentage
    expect(screen.getByText('Enhancing & upscaling (40%)')).toBeInTheDocument()

    // Expand shots disclosure to verify failed shot retry button & error
    const shotsToggle = screen.getAllByRole('button', { name: /shots/i })[0]
    if (shotsToggle) await user.click(shotsToggle)
    expect(await screen.findByRole('button', { name: 'Retry export shot 1' })).toBeInTheDocument()
    expect(screen.getByText('strata-models unavailable')).toBeInTheDocument()
  })

  it('handles running export without progress metadata, exports load errors, and start errors without a project route', async () => {
    server.use(http.get('/api/sources/5/exports', () => HttpResponse.json({ detail: 'Exports temporarily offline' }, { status: 400 })))

    const { user } = openApp('/sources/5')
    // Exports load failure is surfaced next to the Export video button
    expect(await screen.findByText(/Exports temporarily offline/)).toBeInTheDocument()

    // Clicking Export video while prev query cache is empty (undefined) still updates optimistically
    const exportVideo = screen.getByRole('button', { name: 'Export video' })
    await user.click(exportVideo)
    expect(await screen.findByText('Export queued…')).toBeInTheDocument()
  })

  it('shows default Exporting label when progress and progress_text are null, and surfaces start errors', async () => {
    server.use(
      http.get('/api/sources/5/exports', () =>
        HttpResponse.json({
          project_id: 1,
          output_height: null,
          grain_method: null,
          items: {
            'scene:0': {
              id: 20,
              project_id: 1,
              source_id: 5,
              kind: 'scene',
              item_index: 0,
              target: 'scene:0',
              job_id: 20,
              state: 'running',
              error: null,
              progress: null,
              progress_text: null,
              cached: false,
              url: null,
              filename: 'scene-1-export.mp4',
              width: null,
              height: null,
              bytes: null,
              duration_seconds: null,
              created: '2026-12-13T07:00:00Z',
              finished: null,
            },
          },
        }),
      ),
      http.post('/api/sources/5/exports', () => HttpResponse.json({ detail: 'Queue full' }, { status: 400 })),
    )

    const { user } = openApp('/sources/5')
    expect(await screen.findByText('Exporting')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Export video' }))
    expect(await screen.findByText(/Queue full/)).toBeInTheDocument()
  })
})
