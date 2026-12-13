// The one question: "What is in this project, and what has been made from it?" A project (src/app/projects.py) holds
// sources in the order it plays them, and the reels cut from them. The finding is the sources' (how many, how long in
// all, which need the person); the tabs are the sources (adding footage here puts it in this project) and the reels.
// The tab is in the URL (?tab=reels), so a project's reels can be linked and reloaded. People (who is named across the
// tapes) is a tab of its own, and the Look tab sets the colour treatment every render of the project gets; so is Songs (what the tapes' music stems were recognised as); the Colour tab is the studio that tags one look onto several sources (src/app/colourstudio.py).
import { useParams } from 'react-router'
import { DataView, EmptyState, PageHeader, Tabs, TextLink, useLoad } from 'strata-react'
import { api, keys } from '../api'
import { ProjectAspectSelect } from '../components/ProjectAspectSelect'
import { ProjectResolutionSelect } from '../components/ProjectResolutionSelect'
import { ColourStudio } from './ColourStudio'
import { ProjectPeople } from './ProjectPeople'
import { ProjectSongs } from './ProjectSongs'
import { ReelsPanel } from './ReelsScreen'
import { describeSources, SourcesPanel, useRuns } from './SourcesScreen'
import { TimelinePanel } from './TimelinePanel'

export function ProjectScreen() {
  const id = Number(useParams().projectId)
  const load = useLoad({ queryKey: keys.project(id), queryFn: () => api.get('/api/projects/{project_id}', { path: { project_id: id } }) })
  const runs = useRuns()
  return (
    <>
      <PageHeader
        title={load.status === 'ready' ? load.data.name : 'Project'}
        scope="Footage worked on together, and the reels cut from it"
        finding={
          load.status === 'ready'
            ? { text: describeSources(load.data.members, runs.status === 'ready' ? runs.data : undefined) }
            : undefined
        }
        actions={
          load.status === 'ready' ? (
            <div className="flex flex-wrap items-center gap-4">
              <ProjectAspectSelect key={`aspect-${load.data.id}`} project={load.data} />
              <ProjectResolutionSelect key={`res-${load.data.id}`} project={load.data} />
            </div>
          ) : undefined
        }
      />
      <DataView
        state={load}
        isEmpty={() => false}
        skeleton={<div aria-busy="true" className="h-40" />}
        empty={<EmptyState title="No such project">There is no project here.</EmptyState>}
      >
        {project => (
          <Tabs
            param="tab"
            label="Sources, people, songs, timeline, reels or colour"
            items={[
              { value: 'sources', label: 'Sources' },
              { value: 'people', label: 'People' },
              { value: 'songs', label: 'Songs' },
              { value: 'timeline', label: 'Timeline' },
              { value: 'reels', label: 'Reels' },
              { value: 'colour', label: 'Colour' },
            ]}
          >
            {tab =>
              tab === 'timeline' ? (
                <TimelinePanel project={project} />
              ) : tab === 'reels' ? (
                <ReelsPanel project={project} />
              ) : tab === 'people' ? (
                <ProjectPeople project={project} />
              ) : tab === 'songs' ? (
                <ProjectSongs project={project} />
              ) : tab === 'colour' ? (
                <ColourStudio key={project.id} project={project} />
              ) : (
                <SourcesPanel project={project} />
              )
            }
          </Tabs>
        )}
      </DataView>
      <p>
        <TextLink to="/projects">All projects</TextLink>
      </p>
    </>
  )
}
