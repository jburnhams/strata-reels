import { describe, expect, it } from 'vitest'
import { parseAspectRatio } from '../../src/components/ProjectAspectSelect'
import { openApp, screen, waitFor } from '../utils/render'
import { mock } from '../utils/server'

describe('ProjectAspectSelect', () => {
  it('parses valid and invalid aspect ratios', () => {
    expect(parseAspectRatio(null)).toBeUndefined()
    expect(parseAspectRatio(undefined)).toBeUndefined()
    expect(parseAspectRatio('16')).toBeUndefined()
    expect(parseAspectRatio('0:9')).toBeUndefined()
    expect(parseAspectRatio('16:9')).toBeCloseTo(16 / 9, 4)
    expect(parseAspectRatio('9:16')).toBeCloseTo(9 / 16, 4)
  })

  it('switches between preset, custom, and match-source aspect ratios and shows validation errors', async () => {
    const { user } = openApp('/projects/1')
    const select = await screen.findByLabelText('Project aspect ratio')
    expect(select).toHaveValue('')

    // Pick a preset (9:16)
    await user.selectOptions(select, '9:16')
    await waitFor(() => expect(mock.projects[0]?.aspect_ratio).toBe('9:16'))

    // Pick Custom… -> enter valid custom ratio 5:4 -> Apply
    await user.selectOptions(select, 'custom')
    const customInput = await screen.findByLabelText('Custom aspect ratio')
    await user.clear(customInput)
    await user.type(customInput, '5:4')
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    await waitFor(() => expect(mock.projects[0]?.aspect_ratio).toBe('5:4'))

    // Enter invalid custom ratio -> shows server validation error
    await user.clear(customInput)
    await user.type(customInput, 'bad')
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(await screen.findByText(/aspect_ratio must be/)).toBeInTheDocument()

    // Empty custom input disables Apply (does not silently clear saved aspect ratio)
    await user.clear(customInput)
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
    expect(mock.projects[0]?.aspect_ratio).toBe('5:4')

    // Pick Match source from dropdown directly -> transitions from '5:4' to null
    await user.selectOptions(select, '')
    await waitFor(() => expect(mock.projects[0]?.aspect_ratio).toBeNull())
  })

  it('mounts with a saved custom aspect ratio and wires pan-and-scan into TimelinePanel', async () => {
    if (mock.projects[0]) mock.projects[0].aspect_ratio = '2.39:1'
    mock.timelines[1] = [
      {
        id: 1,
        label: 'seed',
        created: '2026-12-12T00:00:00Z',
        doc: {
          version: 1,
          seq: 2,
          shots: [{ id: 's1', source_id: 1, domain: 'video', lane: 0, at: '0', start: '0', end: '10', gain_db: 0, stems: [] }],
          groups: [],
          filters: [],
        },
      },
    ]
    openApp('/projects/1?tab=timeline')
    expect(await screen.findByLabelText('Project aspect ratio')).toHaveValue('custom')
    expect(screen.getByLabelText('Custom aspect ratio')).toHaveValue('2.39:1')
    // TimelinePanel requests the pan-and-scan plan and renders the target-aspect preview tile
    expect(await screen.findByTestId('vm-tile-s1')).toBeInTheDocument()
  })
})
