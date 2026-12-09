import type { Meta, StoryObj } from '@storybook/react-vite'
import { addFails, mock, projectEmpty, projectError, projectLoading } from '../src/mocks/handlers'
import { tapeId } from '../src/mocks/tape'
import { editTo, exampleTimeline, timelineRenderOf } from '../src/mocks/timeline'
import { AppAt } from './app-at'

// A project's Sources tab: the Library, which holds the fixtures' five tapes.

const meta = {
  title: 'Screens/Project',
  render: () => <AppAt route="/projects/1" />,
  tags: ['visual-wide'],
} satisfies Meta
export default meta
type Story = StoryObj<typeof meta>

export const Ready: Story = {}
/** Sorted longest first, from the URL (?sort=length.desc). */
export const SortedByLength: Story = { render: () => <AppAt route="/projects/1?sort=length.desc" /> }
/** The People tab: who is named across the project's tapes (here only the tape that is all named). */
export const People: Story = { render: () => <AppAt route="/projects/1?tab=people" /> }
/** The Songs tab with nothing asked yet: every tape is named as having no music split out. */
export const Songs: Story = { render: () => <AppAt route="/projects/1?tab=songs" /> }
export const Loading: Story = { beforeEach: ({ msw }) => msw.use(projectLoading) }
export const Empty: Story = { beforeEach: ({ msw }) => msw.use(projectEmpty) }
export const ServerError: Story = { beforeEach: ({ msw }) => msw.use(projectError) }
/** Adding fails; enter a path and press Add to see it. */
export const AddingFails: Story = { beforeEach: ({ msw }) => msw.use(addFails), tags: ['no-visual'] }
export const Phone: Story = { tags: ['visual-phone'] }
/** The Look tab: the project's footage with no look, to choose one on. */
export const LookTab: Story = { render: () => <AppAt route="/projects/1?tab=look" /> }
/** The Colour tab: the project's sources three ways, to choose a look and tag the ticked ones. */
export const ColourTab: Story = { render: () => <AppAt route="/projects/1?tab=colour" /> }
/** The Timeline tab with nothing on it yet: the tapes to add from, an empty preview and timeline, no history. */
export const TimelineTab: Story = { render: () => <AppAt route="/projects/1?tab=timeline" /> }
/** The Timeline tab with a lone shot with its speech and music as sub-lanes, a scene (a group) and another scene on it, and the history of adding them. */
export const TimelineEdited: Story = {
  render: () => <AppAt route="/projects/1?tab=timeline" />,
  beforeEach: () => {
    mock.timelines[1] = exampleTimeline(tapeId)
  },
}
/** The same timeline with a preview made (the colour fix and the look left out, in words) and a full render still running. */
export const TimelineRendered: Story = {
  render: () => <AppAt route="/projects/1?tab=timeline" />,
  beforeEach: () => {
    const steps = exampleTimeline(tapeId)
    mock.timelines[1] = steps
    const revision = steps.at(-1)?.id ?? 1
    mock.timelineRenders[1] = [
      timelineRenderOf(2, 1, revision, { profile: 'full' }, 'running'),
      timelineRenderOf(1, 1, revision, { profile: 'preview' }, 'done'),
    ]
  },
}
/** The same timeline with a Paused VHS item (picture and its mute and hiss, linked) over the first shot and a lone vhs filter over the second scene: filter lanes above and below the video, and the add menu drawn from the server's kinds. */
export const TimelineFilters: Story = {
  render: () => <AppAt route="/projects/1?tab=timeline" />,
  beforeEach: () => {
    let steps = exampleTimeline(tapeId)
    for (const edit of [
      { op: 'filter_preset', preset: 'pause', at: '20', length: '90', lane: 0, audio_lane: 0, shots: [] },
      { op: 'filter_add', kind: 'vhs', at: '150', length: '120', lane: 1, shots: [], label: 'Worn tape' },
    ]) {
      const made = editTo(steps, { base: steps.at(-1)?.id ?? null, ...edit })
      if ('detail' in made) throw new Error(made.detail)
      steps = made
    }
    mock.timelines[1] = steps
  },
}
