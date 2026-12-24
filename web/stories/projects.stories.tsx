import type { Meta, StoryObj } from '@storybook/react-vite'
import { projectsEmpty, projectsError, projectsLoading } from '../src/mocks/handlers'
import { AppAt } from './app-at'

// The projects list: the Library, where footage goes when no project is named.

const meta = {
  title: 'Screens/Projects',
  render: () => <AppAt route="/projects" />,
  tags: ['visual-wide'],
} satisfies Meta
export default meta
type Story = StoryObj<typeof meta>

export const Ready: Story = {}
export const Loading: Story = { beforeEach: ({ msw }) => msw.use(projectsLoading) }
export const Empty: Story = { beforeEach: ({ msw }) => msw.use(projectsEmpty) }
export const ServerError: Story = { beforeEach: ({ msw }) => msw.use(projectsError) }
export const Phone: Story = { tags: ['visual-phone'] }
