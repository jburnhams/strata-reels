// The one question: "Which collections of footage are there to work on?" A project (src/app/projects.py) gathers
// sources worked on together, such as the several tapes of one family archive; its reels, and later its people and songs,
// are made across them. The finding counts the projects; then making one (the one filled button, a one-field form) and
// the list.
//
// - the read is useLoad -> DataView with a table skeleton, and an empty state that says where footage goes;
// - the make is useAsyncAction -> AsyncButton in `Field action=`; the server's refusal (a name already taken) reaches the
//   field as its reason, and a made project opens on its own page;
// - the sort is in the URL, as on every list here.
import { useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { useNavigate } from 'react-router'
import {
  AsyncButton,
  type Column,
  DataTable,
  DataView,
  EmptyState,
  Field,
  format,
  Input,
  PageHeader,
  TableSkeleton,
  TextLink,
  useAsyncAction,
  useLoad,
} from 'strata-react'
import { api, keys, type Project } from '../api'

/** The page's finding: how many projects and sources they hold in all. */
export function describeProjects(projects: readonly Pick<Project, 'sources' | 'reels'>[]): string {
  if (!projects.length) return 'No projects yet. Make one below, or add footage from the command line to start the Library.'
  const sources = projects.reduce((n, p) => n + p.sources, 0)
  const reels = projects.reduce((n, p) => n + p.reels, 0)
  return `${format.count(projects.length, 'project')} holding ${format.count(sources, 'source')} and ${format.count(reels, 'reel')}.`
}

const columns: Column<Project>[] = [
  { key: 'name', header: 'Name', value: p => p.name, cell: p => <TextLink to={`/projects/${p.id}`}>{p.name}</TextLink>, truncate: true },
  { key: 'sources', header: 'Sources', numeric: true, value: p => p.sources },
  { key: 'reels', header: 'Reels', numeric: true, value: p => p.reels },
  { key: 'created', header: 'Made', value: p => new Date(p.created), cell: p => format.date(p.created), className: 'whitespace-nowrap' },
]

export function ProjectsScreen() {
  const load = useLoad({ queryKey: keys.projects, queryFn: () => api.get('/api/projects') })
  return (
    <>
      <PageHeader
        title="Projects"
        scope="Collections of footage worked on together, each with its own reels"
        finding={load.status === 'ready' ? { text: describeProjects(load.data) } : undefined}
      />
      <MakeProject />
      <section aria-labelledby="all-projects" className="grid gap-3">
        <h2 id="all-projects" className="type-heading">
          All projects
        </h2>
        <DataView
          state={load}
          isEmpty={rows => rows.length === 0}
          skeleton={<TableSkeleton rows={3} columns={4} />}
          empty={
            <EmptyState title="No projects yet">
              Name one above and add footage to it, or from the command line run{' '}
              <code className="font-mono">./app add /path/to/tape.mkv</code>, which keeps it in the Library.
            </EmptyState>
          }
        >
          {rows => <DataTable caption="Projects, oldest first" columns={columns} rows={rows} rowKey={p => String(p.id)} sortParam="sort" />}
        </DataView>
      </section>
    </>
  )
}

/** A name: a new, empty project, opened on its page. Its own component so typing does not re-render the table. */
export function MakeProject() {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const [name, setName] = useState('')
  const make = useAsyncAction(
    async () => {
      const project = await api.post('/api/projects', { json: { name: name.trim() } })
      setName('')
      await queryClient.invalidateQueries({ queryKey: keys.projects })
      await navigate(`/projects/${project.id}`)
    },
    { validate: () => ({ name: name.trim() ? undefined : 'Enter a name, such as Family tapes 1990s.' }) },
  )
  const onSubmit = (e: FormEvent) => {
    e.preventDefault()
    void make.run()
  }
  return (
    <form onSubmit={onSubmit} noValidate className="grid max-w-2xl gap-2">
      <Field
        label="Make a project"
        hint="Footage is added to it on its page. A tape can be in several projects and is analysed once."
        error={make.fieldErrors.name ?? (make.phase === 'error' ? make.error : undefined)}
        action={
          <AsyncButton
            type="submit"
            variant="default"
            phase={make.phase}
            error={make.error}
            labels={{ idle: 'Make project', pending: 'Making…', done: 'Made' }}
          />
        }
      >
        <Input
          value={name}
          onChange={e => {
            setName(e.target.value)
            make.clearFieldError('name')
          }}
          autoComplete="off"
        />
      </Field>
    </form>
  )
}
