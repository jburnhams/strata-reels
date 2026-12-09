import { HttpResponse, http } from 'msw'
import { renderWithStrata } from 'strata-react/testing'
import { describe, expect, it } from 'vitest'
import type { DocFilter } from '../../src/screens/filterDoc'
import { usePictureUnder } from '../../src/screens/pictureUnder'
import type { DocShot } from '../../src/screens/timelineDoc'
import { screen, waitFor } from '../utils/render'
import { server } from '../utils/server'

const shot: DocShot = { id: 's1', source_id: 5, start: '0', end: '5', at: '0', gain_db: 0, stems: [] }
const filter: DocFilter = {
  id: 'f1',
  kind: 'camera',
  domain: 'picture',
  lane: 0,
  at: '1',
  length: '2',
  params: {},
  seed: 0,
  label: '',
  attach: null,
  link: [],
}

function Probe({ shots, enabled = true }: { shots: DocShot[]; enabled?: boolean }) {
  const picture = usePictureUnder(filter, shots, enabled)
  return <p>{picture ? `${picture.width}x${picture.height} ${picture.src}` : 'none'}</p>
}

describe('The picture under a filter', () => {
  it('is a keyframe of the shot with the tape size, read once the shot is known', async () => {
    renderWithStrata(<Probe shots={[shot]} />)
    await waitFor(() => expect(screen.getByText(/^\d+x\d+ .*thumbnails/)).toBeInTheDocument())
  })

  it('is none when nothing is under the filter or the editor does not ask', () => {
    renderWithStrata(
      <>
        <Probe shots={[]} />
        <Probe shots={[shot]} enabled={false} />
      </>,
    )
    expect(screen.getAllByText('none')).toHaveLength(2)
  })
})

describe('The picture under a filter, when the tape cannot give one', () => {
  const answer = (video: unknown, frame: unknown) =>
    server.use(
      http.get('*/api/sources/5/scenes', () => HttpResponse.json({ source: { video }, scenes: [{ cuts: [{ start: 0, end: 5, frame }] }] })),
    )
  const settled = async () => {
    // the read has been made once the query leaves loading; none stays none, so give it a moment, then look
    await new Promise(r => setTimeout(r, 150))
    expect(screen.getByText('none')).toBeInTheDocument()
  }

  it('is none for a tape with no picture size', async () => {
    answer(null, { time: 1, url: '/x' })
    renderWithStrata(<Probe shots={[shot]} />)
    await settled()
  })

  it('is none for a tape with no height, or a shot with no keyframe', async () => {
    answer({ width: 640, height: null }, { time: 1, url: '/x' })
    const first = renderWithStrata(<Probe shots={[shot]} />)
    await settled()
    first.unmount()
    answer({ width: 640, height: 480 }, null)
    renderWithStrata(<Probe shots={[shot]} />)
    await settled()
  })
})
