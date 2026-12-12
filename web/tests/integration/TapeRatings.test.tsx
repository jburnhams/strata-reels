import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { describe, expect, it, vi } from 'vitest'
import { isEditableTarget, TapeRatings } from '../../src/screens/TapeRatings'
import { mock, server } from '../utils/server'

function renderRatings(props?: Partial<React.ComponentProps<typeof TapeRatings>>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const onSeek = vi.fn()
  const view = render(
    <QueryClientProvider client={qc}>
      <TapeRatings
        sourceId={5}
        duration={60}
        time={10}
        getPlayheadTime={() => 10}
        cuts={[
          { start: 0, end: 30 },
          { start: 30, end: 60 },
        ]}
        onSeek={onSeek}
        {...props}
      />
    </QueryClientProvider>,
  )
  return { ...view, onSeek }
}

describe('TapeRatings', () => {
  it('detects editable targets for keyboard shortcut guarding', () => {
    expect(isEditableTarget(null)).toBe(false)
    expect(isEditableTarget(document.createElement('div'))).toBe(false)
    expect(isEditableTarget(document.createElement('input'))).toBe(true)
    expect(isEditableTarget(document.createElement('textarea'))).toBe(true)
    expect(isEditableTarget(document.createElement('select'))).toBe(true)
    const editable = document.createElement('div')
    Object.defineProperty(editable, 'isContentEditable', { value: true })
    expect(isEditableTarget(editable)).toBe(true)
  })

  it('records ratings via buttons and 1-5 keys, edits selected dot, deletes via X and Delete/Backspace, and seeks on graph click', async () => {
    const { onSeek } = renderRatings()

    // Click button 4 to record a rating at playhead 10s
    fireEvent.click(screen.getByRole('button', { name: 'Rate 4' }))
    const dot1 = await screen.findByRole('button', { name: 'Rating 4 at 0:10' })
    expect(dot1).toBeInTheDocument()
    expect(screen.getByText(/Now: 4\.0 \/ 5/)).toBeInTheDocument()

    // Press key '2' to record a second rating (ignored when repeat, modifier held, or inside input)
    fireEvent.keyDown(window, { key: '2', repeat: true })
    fireEvent.keyDown(window, { key: '2', ctrlKey: true })
    const input = document.createElement('input')
    document.body.appendChild(input)
    fireEvent.keyDown(input, { key: '2' })
    input.remove()
    expect(mock.ratings[5]).toHaveLength(1)

    // Press key '5' to record a second rating
    fireEvent.keyDown(window, { key: '5' })
    await waitFor(() => expect(mock.ratings[5]).toHaveLength(2))

    // Select the first dot by clicking it -> seeks to 10s, shows Delete button, allows changing via key & button
    fireEvent.click(dot1)
    expect(onSeek).toHaveBeenCalledWith(10)
    expect(screen.getByRole('button', { name: 'Delete rating' })).toBeInTheDocument()

    // Change selected dot from 4 -> 3 via keyboard '3'
    fireEvent.keyDown(window, { key: '3' })
    await waitFor(() => expect(screen.getByRole('button', { name: 'Rating 3 at 0:10' })).toHaveAttribute('aria-pressed', 'true'))

    // Change selected dot from 3 -> 1 via button click
    fireEvent.click(screen.getByRole('button', { name: 'Change rating to 1 (worst)' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Rating 1 at 0:10' })).toHaveAttribute('aria-pressed', 'true'))

    // Press Escape to deselect; unrelated keys / Delete while unselected are no-ops
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(screen.queryByRole('button', { name: 'Delete rating' })).toBeNull()
    fireEvent.keyDown(window, { key: 'x' })
    fireEvent.keyDown(window, { key: 'Delete' })

    // Select the dot by clicking it, press an unrelated key, then delete via Backspace key
    const dotAfter = screen.getByRole('button', { name: 'Rating 1 at 0:10' })
    fireEvent.click(dotAfter)
    expect(dotAfter).toHaveAttribute('aria-pressed', 'true')
    fireEvent.keyDown(window, { key: 'a' })
    fireEvent.keyDown(window, { key: 'Backspace' })
    await waitFor(() => expect(mock.ratings[5]).toHaveLength(1))

    // Also verify Delete key works on a selected dot by adding one and deleting with Delete
    fireEvent.keyDown(window, { key: '2' })
    const dot2 = await screen.findByRole('button', { name: 'Rating 2 at 0:10' })
    fireEvent.click(dot2)
    fireEvent.keyDown(window, { key: 'Delete' })
    await waitFor(() => expect(mock.ratings[5]).toHaveLength(1))

    // Select the remaining dot, toggle off by clicking it again, reselect, and delete via X button
    const remainingDot = screen.getByRole('button', { name: 'Rating 5 at 0:10' })
    fireEvent.click(remainingDot)
    expect(remainingDot).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(remainingDot)
    expect(remainingDot).toHaveAttribute('aria-pressed', 'false')
    fireEvent.click(remainingDot)
    fireEvent.click(screen.getByRole('button', { name: 'Delete rating' }))
    await waitFor(() => expect(mock.ratings[5]).toHaveLength(0))

    // Clicking the graph background seeks to the clicked position (and handles 0-width bounding box gracefully)
    const graphBtn = screen.getByRole('button', { name: 'Moment ratings over video timeline' })
    const rectSpy = vi
      .spyOn(graphBtn.parentElement!, 'getBoundingClientRect')
      .mockReturnValueOnce({ left: 0, top: 0, width: 0, height: 96, right: 0, bottom: 96, x: 0, y: 0, toJSON: () => ({}) })
      .mockReturnValueOnce({ left: 0, top: 0, width: 600, height: 96, right: 600, bottom: 96, x: 0, y: 0, toJSON: () => ({}) })
    fireEvent.click(graphBtn, { clientX: 300 }) // zero-width rect -> no-op
    fireEvent.click(graphBtn, { clientX: 307 }) // midpoint of [22, 592] -> 30s
    expect(rectSpy).toHaveBeenCalledTimes(2)
    expect(onSeek).toHaveBeenLastCalledWith(30)
  })

  it('surfaces load and write failures instead of failing silently', async () => {
    server.use(
      http.get('*/api/sources/:id/ratings', () => HttpResponse.json({ detail: 'db offline' }, { status: 503 })),
      http.post('*/api/sources/:id/ratings', () => HttpResponse.json({ detail: 'save refused' }, { status: 500 })),
    )
    renderRatings()
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load ratings.')

    fireEvent.click(screen.getByRole('button', { name: 'Rate 3' }))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/The server could not answer \(500\)/))
  })
})
