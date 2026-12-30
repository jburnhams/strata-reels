import { fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { HttpResponse, http } from 'msw'
import { useState } from 'react'
import { renderWithStrata } from 'strata-react/testing'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { DocFilter } from '../../src/screens/filterDoc'
import { GreenScreenEditor } from '../../src/screens/GreenScreenEditor'
import { screen, waitFor } from '../utils/render'
import { server } from '../utils/server'

beforeEach(() => {
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const box =
      this.getAttribute('role') === 'group' && this.getAttribute('aria-label') === 'Green screen crop'
        ? { width: 640, height: 360 }
        : { width: 0, height: 0 }
    return { ...box, left: 0, top: 0, right: box.width, bottom: box.height, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
  })
})
afterEach(() => vi.restoreAllMocks())

const filter: DocFilter = {
  id: 'gs1',
  kind: 'greenscreen',
  domain: 'picture',
  lane: 0,
  at: '1',
  length: '4',
  params: {},
  seed: 0,
  label: '',
  attach: null,
  link: [],
}

function Editor({
  initial = {},
  picture = null,
  projectId,
  seen,
}: {
  initial?: Record<string, unknown>
  picture?: { src: string; width: number; height: number } | null
  projectId?: number
  seen: (patch: Record<string, unknown>) => void
}) {
  const [vals, setVals] = useState<Record<string, unknown>>(initial)
  return (
    <GreenScreenEditor
      filter={filter}
      settings={[]}
      values={vals}
      picture={picture}
      projectId={projectId}
      onChange={patch => {
        setVals(prev => ({ ...prev, ...patch }))
        seen(patch)
      }}
    />
  )
}

describe('GreenScreenEditor', () => {
  it('shows the no-picture placeholder and omits server controls when projectId is absent', () => {
    renderWithStrata(<Editor seen={() => undefined} />)
    expect(screen.getByText('No picture of this shot yet')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Detect green screen' })).not.toBeInTheDocument()
    expect(screen.queryByAltText('Keyed green screen preview')).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Export masked clip' })).not.toBeInTheDocument()
  })

  it('auto-detects bounds, exposes tight pure-green crop and reset crop, and renders diagnostics', async () => {
    const seen = vi.fn()
    const user = userEvent.setup()
    renderWithStrata(<Editor projectId={1} picture={{ src: '/frame.jpg', width: 1280, height: 720 }} seen={seen} />)
    expect(screen.getByRole('img', { name: 'Source frame for green screen crop' })).toHaveAttribute('src', '/frame.jpg')

    await user.click(screen.getByRole('button', { name: 'Detect green screen' }))
    await screen.findByText(/#125e33 · hue 73 · 1\.7 stops spread · 37% green/)
    expect(seen).toHaveBeenCalledWith({
      crop_x: 0.04,
      crop_y: 0,
      crop_w: 0.92,
      crop_h: 1,
      screen_hue: 73,
      use_contour_matte: true,
    })

    await user.click(screen.getByRole('button', { name: 'Tight pure-green crop' }))
    expect(seen).toHaveBeenLastCalledWith({
      crop_x: 0.24,
      crop_y: 0,
      crop_w: 0.58,
      crop_h: 1,
      crop_to_box: true,
    })

    await user.click(screen.getByRole('button', { name: 'Reset crop' }))
    expect(seen).toHaveBeenLastCalledWith({
      crop_x: 0,
      crop_y: 0,
      crop_w: 1,
      crop_h: 1,
      crop_to_box: false,
    })
  })

  it('shows an alert when detect fails', async () => {
    server.use(
      http.post('*/api/projects/:id/timeline/greenscreen/detect', () =>
        HttpResponse.json({ detail: 'No video shot under this filter' }, { status: 400 }),
      ),
    )
    const user = userEvent.setup()
    renderWithStrata(<Editor projectId={1} seen={() => undefined} />)
    await user.click(screen.getByRole('button', { name: 'Detect green screen' }))
    expect(await screen.findByText(/No video shot under this filter/)).toBeInTheDocument()
  })

  it('updates crop via keyboard on the region editor and clamps invalid fallback numbers', async () => {
    const seen = vi.fn()
    const user = userEvent.setup()
    renderWithStrata(
      <Editor
        projectId={1}
        initial={{ crop_x: Number.NaN, crop_y: 0.1, crop_w: 0.5, crop_h: 0.6 }}
        picture={{ src: '/frame.jpg', width: 1000, height: 500 }}
        seen={seen}
      />,
    )
    const box = screen.getByRole('group', { name: /^Green screen:/ })
    box.focus()
    await user.keyboard('{ArrowRight}{Enter}')
    await waitFor(() => expect(seen).toHaveBeenCalled())
    const last = seen.mock.calls.at(-1)?.[0] as Record<string, number>
    expect(last.crop_x).toBeGreaterThan(0)
    expect(last.crop_w).toBeCloseTo(0.5, 2)
  })

  it('switches preview view, scrubs preview frame, and selects a project background source', async () => {
    const seen = vi.fn()
    const user = userEvent.setup()
    renderWithStrata(<Editor projectId={1} seen={seen} />)

    const preview = screen.getByRole('img', { name: 'Keyed green screen preview' })
    expect(preview.getAttribute('src')).toContain('view=composite')
    expect(preview.getAttribute('src')).toContain('at=3.000')

    await user.click(screen.getByRole('radio', { name: 'Alpha matte' }))
    expect(preview.getAttribute('src')).toContain('view=alpha')

    const slider = screen.getByRole('slider', { name: 'Preview frame' })
    fireEvent.change(slider, { target: { value: '100' } })
    await waitFor(() => expect(preview.getAttribute('src')).toContain('at=5.000'))

    const select = await screen.findByRole('combobox', { name: 'Background source' })
    await waitFor(() => expect(select.querySelectorAll('option').length).toBeGreaterThan(1))
    const firstOpt = select.querySelectorAll('option')[1] as HTMLOptionElement
    await user.selectOptions(select, firstOpt.value)
    expect(seen).toHaveBeenLastCalledWith({ background_source_id: Number(firstOpt.value) })

    const exportLink = screen.getByRole('link', { name: 'Export masked clip' })
    expect(exportLink.getAttribute('href')).toContain('/api/projects/1/timeline/greenscreen/export?')
    expect(exportLink.getAttribute('href')).toContain('fmt=rgba_mov')
    const fmtSelect = screen.getByRole('combobox', { name: 'Masked clip export' })
    await user.selectOptions(fmtSelect, 'matte_mp4')
    expect(exportLink.getAttribute('href')).toContain('fmt=matte_mp4')
    await user.selectOptions(fmtSelect, 'fg_mp4')
    expect(exportLink.getAttribute('href')).toContain('fmt=fg_mp4')
  })
})
