import { fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { renderWithStrata } from 'strata-react/testing'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CameraEditor } from '../../src/screens/CameraEditor'
import type { DocFilter } from '../../src/screens/filterDoc'
import { screen, waitFor, within } from '../utils/render'

// jsdom has no layout: the picture's overlay is given a 500 x 250 box for a 1000 x 500 picture, so one pixel is two units.
beforeEach(() => {
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const box =
      this.getAttribute('role') === 'group' && this.getAttribute('aria-label') === 'Camera path'
        ? { width: 500, height: 250 }
        : { width: 0, height: 0 }
    return { ...box, left: 0, top: 0, right: box.width, bottom: box.height, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
  })
})
afterEach(() => vi.restoreAllMocks())

const filter: DocFilter = {
  id: 'f1',
  kind: 'camera',
  domain: 'picture',
  lane: 0,
  at: '0',
  length: '4',
  params: {},
  seed: 0,
  label: '',
  attach: null,
  link: [],
}
/** The waypoints the editor last reported. */
const latest = (seen: ReturnType<typeof vi.fn>): { t: number; cx: number; zoom: number; ease: string }[] =>
  (seen.mock.calls.at(-1) ?? [[]])[0]

const PUSH = [
  { t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' },
  { t: 1, cx: 0.5, cy: 0.5, zoom: 2, ease: 'inout' },
]

/** The editor with its own state, as the panel keeps it: a change of `waypoints` comes back in `values`. */
function Editor({
  start,
  picture = null,
  seen,
}: {
  start: unknown
  picture?: { src: string; width: number; height: number } | null
  seen: (w: unknown) => void
}) {
  const [waypoints, setWaypoints] = useState(start)
  return (
    <CameraEditor
      filter={filter}
      settings={[]}
      values={{ waypoints }}
      picture={picture}
      onChange={p => {
        setWaypoints(p.waypoints)
        seen(p.waypoints)
      }}
    />
  )
}

describe('The camera path editor', () => {
  it('draws a window for each waypoint on the picture, and a plain frame when there is no picture', () => {
    renderWithStrata(<Editor start={PUSH} seen={() => undefined} />)
    expect(screen.getByText('No picture of this shot yet')).toBeInTheDocument()
    expect(screen.getByRole('group', { name: /^Start: 1,920 wide/ })).toBeInTheDocument()
    expect(screen.getByRole('group', { name: /^End: 960 wide/ })).toBeInTheDocument()
  })

  it('shows the shot when it has a keyframe', () => {
    renderWithStrata(<Editor start={PUSH} picture={{ src: '/k.jpg', width: 1000, height: 500 }} seen={() => undefined} />)
    expect(screen.getByRole('img', { name: 'What the camera moves over' })).toHaveAttribute('src', '/k.jpg')
  })

  it('moves a window with the keys, and the waypoint follows', async () => {
    const seen = vi.fn()
    const user = userEvent.setup()
    renderWithStrata(<Editor start={PUSH} picture={{ src: '/k.jpg', width: 1000, height: 500 }} seen={seen} />)
    screen.getByRole('group', { name: /^End: 444 wide/ }).focus()
    await user.keyboard('{ArrowRight}{ArrowRight}{Enter}')
    await waitFor(() => expect(seen).toHaveBeenCalled())
    const last = latest(seen)
    expect(last[1]?.cx).toBeGreaterThan(0.5)
    expect(last[1]?.zoom).toBeCloseTo(2)
    expect(last[0]).toEqual(PUSH[0])
  })

  it('adds a waypoint when a window is drawn on the empty picture, halfway through what is left', async () => {
    const seen = vi.fn()
    renderWithStrata(<Editor start={[PUSH[0]]} picture={{ src: '/k.jpg', width: 1000, height: 500 }} seen={seen} />)
    const overlay = screen.getByRole('group', { name: 'Camera path' })
    fireEvent.pointerDown(overlay, { pointerId: 1, clientX: 10, clientY: 10, button: 0 })
    fireEvent.pointerMove(overlay, { pointerId: 1, clientX: 100, clientY: 60 })
    fireEvent.pointerUp(overlay, { pointerId: 1 })
    await waitFor(() => expect(seen).toHaveBeenCalled())
    const path = latest(seen)
    expect(path.map(w => w.t)).toEqual([0, 0.5])
    expect(path[1]?.zoom).toBeGreaterThan(1)
  })

  it('sets the time of a waypoint as a percentage, keeping them in order, and its ease', async () => {
    const seen = vi.fn()
    const user = userEvent.setup()
    renderWithStrata(<Editor start={PUSH} seen={seen} />)
    const list = screen.getByRole('list', { name: 'Waypoints' })
    const start = within(list).getByRole('textbox', { name: 'Time of Start (% of the item)' })
    await user.clear(start)
    await user.type(start, '60{Enter}')
    await waitFor(() => expect(latest(seen).map(w => w.t)).toEqual([0.6, 1]))
    await user.selectOptions(within(list).getByRole('combobox', { name: 'Ease into End' }), 'hold')
    await waitFor(() => expect(latest(seen)[1]?.ease).toBe('hold'))
  })

  it('names a middle point and keeps the path when the time is cleared', async () => {
    const seen = vi.fn()
    const user = userEvent.setup()
    renderWithStrata(<Editor start={[PUSH[0], { t: 0.5, cx: 0.4, cy: 0.5, zoom: 1.5, ease: 'out' }, PUSH[1]]} seen={seen} />)
    const list = screen.getByRole('list', { name: 'Waypoints' })
    expect(within(list).getByRole('textbox', { name: 'Time of Point 2 (% of the item)' })).toHaveValue('50')
    await user.clear(within(list).getByRole('textbox', { name: 'Time of Point 2 (% of the item)' }))
    await user.tab()
    expect(seen).not.toHaveBeenCalled()
  })

  it('will not remove the only waypoint, and the first has no ease to set', () => {
    renderWithStrata(<Editor start={[PUSH[0]]} seen={() => undefined} />)
    expect(screen.getByRole('button', { name: 'Remove Start' })).toBeDisabled()
    expect(screen.getByRole('combobox', { name: 'Ease into Start' })).toBeDisabled()
  })

  it('watches a 3-point path at the output aspect and stops cleanly', async () => {
    const user = userEvent.setup()
    const three = [PUSH[0]!, { t: 0.5, cx: 0.4, cy: 0.5, zoom: 1.5, ease: 'out' }, PUSH[1]!]
    const { rerender } = renderWithStrata(
      <CameraEditor
        filter={filter}
        settings={[]}
        values={{ waypoints: three, interpolation: 'smooth' }}
        onChange={() => undefined}
        picture={{ src: '/k.jpg', width: 1000, height: 500 }}
        outputAspect={4 / 3}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'Watch' }))
    const preview = screen.getByLabelText('Camera path preview')
    expect(preview).toBeInTheDocument()
    const img = within(preview).getByRole('img', { name: 'Camera move preview' })
    // 1000x500 source at 4:3 output aspect: zoom-1 window is 666.67x500 -> scaleX = 1.5, scaleY = 1
    expect(img.style.transform).toContain('scale(1.5, 1)')
    await user.click(screen.getByRole('button', { name: 'Stop' }))
    expect(screen.queryByLabelText('Camera path preview')).not.toBeInTheDocument()

    // Also covers watch without a picture
    rerender(<CameraEditor filter={filter} settings={[]} values={{ waypoints: three }} onChange={() => undefined} picture={null} />)
    await user.click(screen.getByRole('button', { name: 'Watch' }))
    expect(screen.getByLabelText('Camera path preview')).toHaveTextContent('%')
  })

  it('picks a measured clip motion source, clears when switching to an unmeasured tape, and measures it', async () => {
    const user = userEvent.setup()
    const patches: Record<string, unknown>[] = []
    function MotionHarness() {
      const [motion, setMotion] = useState<unknown>({ rate: 25, dx: [0, 0.01], dy: [0, -0.01], zoom: [0, 0], roll: [0, 0.2] })
      return (
        <CameraEditor
          filter={filter}
          settings={[]}
          values={{ waypoints: PUSH, motion }}
          onChange={p => {
            patches.push(p)
            if ('motion' in p) setMotion(p.motion)
          }}
          projectId={1}
        />
      )
    }
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const { unmount } = renderWithStrata(
      <QueryClientProvider client={qc}>
        <MotionHarness />
      </QueryClientProvider>,
    )
    const select = (await screen.findByRole('combobox', { name: 'Motion of a clip' })) as HTMLSelectElement
    await waitFor(() => expect(within(select).getAllByRole('option').length).toBeGreaterThan(2))
    const options = within(select).getAllByRole('option') as HTMLOptionElement[]
    // Inferred initial selection matches the already-active track
    expect(select.value).toBe(options[1]!.value)

    // Switching directly to an unmeasured tape clears the previous clip's motion track
    await user.selectOptions(select, options[2]!.value)
    expect(patches.at(-1)).toEqual({ motion: null })

    // Measure the unmeasured tape; mock stores it so refetched project motion marks it measured
    await user.click(await screen.findByRole('button', { name: 'Measure motion' }))
    expect(await screen.findByText(/Clip motion active: 2\sframes at 25 fps/)).toBeInTheDocument()

    // Select the first measured tape again, then clear back to None
    await user.selectOptions(select, options[1]!.value)
    expect(await screen.findByText(/Clip motion active: 2\sframes at 25 fps/)).toBeInTheDocument()
    await user.selectOptions(select, '')
    expect(patches.at(-1)).toEqual({ motion: null })

    // Re-mounting with an unmatched motion track shows Current clip motion rather than None
    unmount()
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const r2 = renderWithStrata(
      <QueryClientProvider client={qc2}>
        <CameraEditor
          filter={filter}
          settings={[]}
          values={{ waypoints: PUSH, motion: { rate: 30, dx: [0, 0.05] } }}
          onChange={() => undefined}
          projectId={1}
        />
      </QueryClientProvider>,
    )
    const fresh = (await screen.findByRole('combobox', { name: 'Motion of a clip' })) as HTMLSelectElement
    expect(fresh.value).toBe('__custom__')
    r2.unmount()

    // Re-mounting with no active motion opens on None
    const qc3 = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderWithStrata(
      <QueryClientProvider client={qc3}>
        <CameraEditor filter={filter} settings={[]} values={{ waypoints: PUSH }} onChange={() => undefined} projectId={1} />
      </QueryClientProvider>,
    )
    const emptySel = (await screen.findByRole('combobox', { name: 'Motion of a clip' })) as HTMLSelectElement
    expect(emptySel.value).toBe('')
  })
})
