// The app's route tree, in its own module so the app (main.tsx), the jsdom tests (renderRoutes from
// strata-react/testing) and the stories build their routers from the same objects: a test that
// hand-copied the tree would keep passing after the app's routes changed.
//
// Routes are real paths (/system, /settings), not #hashes: the server answers every
// page path with the app (src/app/server/app.py), so a reload or a shared link opens that screen,
// and anything a person would link to (sort, tab, page) lives in the URL's search. The projects list is
// /projects, a project /projects/<id> (its tabs in ?tab=), and a tape or a reel is /projects/<id>/sources/<id> or
// /projects/<id>/reels/<id> under it, so the menu marks Projects on their pages too; the app's root sends the person
// to the list, with its search, so an older link such as /?sort=length.desc keeps its sort. Before projects a tape was
// /sources/<id> and a reel /reels/<id>: those still open the same pages.
import { Navigate, type RouteObject, useLocation } from 'react-router'
import { JobsScreen } from './screens/JobsScreen'
import { Layout } from './screens/Layout'
import { NotFoundScreen } from './screens/NotFoundScreen'
import { ProjectScreen } from './screens/ProjectScreen'
import { ProjectsScreen } from './screens/ProjectsScreen'
import { ReelScreen } from './screens/ReelScreen'
import { SettingsScreen } from './screens/SettingsScreen'
import { SystemScreen } from './screens/SystemScreen'
import { TapeScreen } from './screens/TapeScreen'

function ToProjects() {
  const { search } = useLocation()
  return <Navigate to={{ pathname: '/projects', search }} replace />
}

export const routes: RouteObject[] = [
  {
    element: <Layout />,
    children: [
      { index: true, element: <ToProjects /> },
      { path: 'projects', element: <ProjectsScreen /> },
      { path: 'projects/:projectId', element: <ProjectScreen />, handle: { wide: true } },
      { path: 'projects/:projectId/sources/:id', element: <TapeScreen />, handle: { wide: true } },
      { path: 'projects/:projectId/reels/:id', element: <ReelScreen />, handle: { wide: true } },
      // Older links, from before projects: the tape and the reel are the same pages, without a project to go back to.
      { path: 'sources', element: <ToProjects /> },
      { path: 'reels', element: <ToProjects /> },
      { path: 'sources/:id', element: <TapeScreen />, handle: { wide: true } },
      { path: 'reels/:id', element: <ReelScreen />, handle: { wide: true } },
      { path: 'jobs', element: <JobsScreen /> },
      { path: 'system', element: <SystemScreen /> },
      { path: 'settings', element: <SettingsScreen /> },
      { path: '*', element: <NotFoundScreen /> },
    ],
  },
]
