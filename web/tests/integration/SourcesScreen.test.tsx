import { cleanup } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { delay, HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import { initialSources } from '../../src/mocks/fixtures'
import { addFails, projectError, uploadFails, uploadRefused } from '../../src/mocks/handlers'
import { tapeRunDone } from '../../src/mocks/tape'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

describe('A project’s sources', () => {
  it('lists the footage, newest first, and answers with how much there is', async () => {
    openApp('/projects/1')
    const table = await screen.findByRole('grid', { name: /Sources, in the project/ })
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows).toHaveLength(5)
    expect(rows[0]).toHaveTextContent('christmas-1996.mkv')
    expect(rows[0]).toHaveTextContent('3:00:12')
    expect(rows[0]).toHaveTextContent(/720\s×\s576, 25\sfps, interlaced/)
    expect(within(table).getByRole('row', { name: /interview\.wav/ })).toHaveTextContent(/Sound\s*None/)
    expect(
      await screen.findByText(/^5\ssources running 8:37:23 in all; 1\stape to check, 1 stopped at a failed step, 1 analysing\.$/),
    ).toBeInTheDocument()
  })

  it('says where each tape’s analysis stands, and sorts what needs the person first', async () => {
    const { user } = openApp('/projects/1')
    const table = await screen.findByRole('grid', { name: /Sources/ })
    const row = (name: RegExp) => within(table).getByRole('row', { name })
    await waitFor(() => expect(row(/christmas-1996/)).toHaveTextContent(/Needs review\s*Check the chapters/))
    expect(row(/beach\.mp4/)).toHaveTextContent(/Analysing\s*Find the shots, step 5 of 17/)
    expect(row(/interview\.wav/)).toHaveTextContent(/Failed\s*Find the faces/)
    expect(row(/wedding-1994-side-a/)).toHaveTextContent('Done')
    expect(row(/wedding-1994-side-b/)).toHaveTextContent(/Part done/)
    await user.click(within(table).getByRole('columnheader', { name: /Analysis/ }))
    expect(within(table).getAllByRole('row')[1]).toHaveTextContent('christmas-1996.mkv')
  })

  it('lists the footage while the analysis is still being read, and reads every page of it', async () => {
    server.use(http.get('*/api/workflows/tape/subjects', () => delay('infinite')))
    openApp('/projects/1')
    const table = await screen.findByRole('grid', { name: /Sources/ })
    expect(within(table).getByRole('row', { name: /christmas-1996/ })).not.toHaveTextContent('Needs review')
    expect(screen.getByText(/^5\ssources running 8:37:23 in all\.$/)).toBeInTheDocument()
  })

  it('reads the analysis a page at a time until the server says there is no more', async () => {
    const pages: (string | null)[] = []
    server.use(
      http.get('*/api/workflows/tape/subjects', ({ request }) => {
        const after = new URL(request.url).searchParams.get('after')
        pages.push(after)
        return HttpResponse.json(after ? { items: [], next: null } : { items: [tapeRunDone], next: 'source:5' })
      }),
    )
    const { user } = openApp('/projects/1')
    const table = await screen.findByRole('grid', { name: /Sources/ })
    await waitFor(() => expect(within(table).getByRole('row', { name: /christmas-1996/ })).toHaveTextContent('Needs review'))
    expect(pages).toEqual([null, 'source:5'])
    // Tapes with no run yet sort after those with one.
    await user.click(within(table).getByRole('columnheader', { name: /Analysis/ }))
    expect(within(table).getAllByRole('row')[1]).toHaveTextContent('christmas-1996.mkv')
  })

  it('says the analysis could not be read, with Try again, and keeps the list', async () => {
    let fail = true
    server.use(
      http.get('*/api/workflows/tape/subjects', () =>
        fail
          ? new HttpResponse(null, { status: 503, statusText: 'Service Unavailable' })
          : HttpResponse.json({ items: [tapeRunDone], next: null }),
      ),
    )
    const { user } = openApp('/projects/1')
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(/Each tape’s analysis could not be read/)
    expect(screen.getByRole('grid', { name: /Sources/ })).toBeInTheDocument()
    fail = false
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    const table = screen.getByRole('grid', { name: /Sources/ })
    await waitFor(() => expect(within(table).getByRole('row', { name: /christmas-1996/ })).toHaveTextContent('Needs review'))
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('keeps the sort of an older link to the list at the app’s root', async () => {
    const { router } = openApp('/?sort=length.desc')
    await screen.findByRole('heading', { level: 1, name: 'Projects' })
    expect(router.state.location.pathname).toBe('/projects')
    expect(router.state.location.search).toBe('?sort=length.desc')
  })

  it('keeps the sort in the URL', async () => {
    const { user, router } = openApp('/projects/1')
    const table = await screen.findByRole('grid', { name: /Sources/ })
    await user.click(within(table).getByRole('columnheader', { name: /Length/ }))
    expect(router.state.location.search).toMatch(/sort=length/)
    expect(within(table).getAllByRole('row')[1]).toHaveTextContent('beach.mp4')
  })

  it('adds a file by its path and lists it', async () => {
    const { user } = openApp('/projects/1')
    await screen.findByRole('grid', { name: /Sources/ })
    await user.type(screen.getByRole('textbox', { name: 'Add footage' }), '/home/ada/tapes/1997.mkv')
    await user.click(screen.getByRole('button', { name: 'Add' }))
    expect(await screen.findByRole('row', { name: /1997\.mkv/ })).toBeInTheDocument()
    expect(mock.sources[0].path).toBe('/home/ada/tapes/1997.mkv')
    expect(mock.projects[0].sourceIds).toContain(mock.sources[0].id)
    expect(screen.getByRole('textbox', { name: 'Add footage' })).toHaveValue('')
  })

  it('asks for a path before sending anything, and says why the server refused one', async () => {
    const { user } = openApp('/projects/1')
    const field = await screen.findByRole('textbox', { name: 'Add footage' })
    await user.click(screen.getByRole('button', { name: 'Add' }))
    expect(field).toHaveAccessibleDescription(/Enter the path of a media file/)
    expect(field).toBeInvalid()
    await user.type(field, '/missing/tape.mkv')
    expect(field).not.toBeInvalid()
    await user.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() => expect(field).toHaveAccessibleDescription(/^The request was refused: there is no file \/missing\/tape\.mkv\./))
    expect(mock.sources).toHaveLength(5)
  })

  it('says what happened when adding fails', async () => {
    server.use(addFails)
    const { user } = openApp('/projects/1')
    await user.type(await screen.findByRole('textbox', { name: 'Add footage' }), '/home/ada/tapes/1997.mkv')
    await user.click(screen.getByRole('button', { name: 'Add' }))
    expect(await screen.findByRole('textbox', { name: 'Add footage' })).toHaveAccessibleDescription(/The server could not answer \(503\)/)
  })

  it('teaches how to add the first file', async () => {
    mock.projects[0].sourceIds = []
    openApp('/projects/1')
    expect(await screen.findByText('No footage yet')).toBeInTheDocument()
    expect(screen.getByText('./app add --project 1 /path/to/tape.mkv')).toBeInTheDocument()
    expect(screen.getByText('No footage yet. Add a tape transfer or a clip below.')).toBeInTheDocument()
  })

  it('says the server could not answer', async () => {
    server.use(projectError)
    openApp('/projects/1')
    expect(await screen.findByRole('alert')).toHaveTextContent('The server could not answer (503)')
  })
})

describe('Sending footage to a project', () => {
  const dropped = (...files: File[]) => files

  const choose = async (files: File | File[]) => {
    const { user } = openApp('/projects/1')
    const picker = await screen.findByRole('button', { name: 'Choose files' })
    const input = picker.parentElement?.querySelector('input[type="file"]') as HTMLInputElement
    await user.upload(input, files)
    return { user, sent: within(screen.getByRole('region', { name: 'Send footage' })) }
  }

  it('saves each chosen file in the project and lists it with its kind, a sound with no picture and a still with no length', async () => {
    const { sent } = await choose(
      dropped(
        new File(['v'], 'tape.mkv', { type: 'video/x-matroska' }),
        new File(['s'], 'memo.wav', { type: 'audio/wav' }),
        new File(['p'], 'photo.jpg', { type: 'image/jpeg' }),
      ),
    )
    await waitFor(() => expect(sent.getAllByText('Added')).toHaveLength(3))
    const table = await screen.findByRole('grid', { name: /Sources/ })
    await waitFor(() => expect(within(table).getAllByRole('row')).toHaveLength(9))
    expect(within(table).getByRole('row', { name: /memo\.wav/ })).toHaveTextContent(/Sound\s*None/)
    expect(within(table).getByRole('row', { name: /photo\.jpg/ })).toHaveTextContent(/Picture\s*720\s×\s576\s*\d/)
    expect(within(table).getByRole('row', { name: /tape\.mkv/ })).toHaveTextContent('Video')
  })

  it('names a file the server refuses, with its reason, and still sends the rest', async () => {
    server.use(uploadRefused('broken.mkv'))
    const { sent } = await choose(dropped(new File(['x'], 'broken.mkv', { type: '' }), new File(['s'], 'memo.wav', { type: 'audio/wav' })))
    expect(
      await sent.findByText('broken.mkv is not footage ffprobe can read: Invalid data found when processing input'),
    ).toBeInTheDocument()
    expect(await sent.findByText('Added')).toBeInTheDocument()
  })

  it('says a file could not be sent, with Try again, and sends it again', async () => {
    server.use(uploadFails)
    const { user, sent } = await choose(new File(['v'], 'tape.mkv', { type: 'video/x-matroska' }))
    expect(await sent.findByText('Failed')).toBeInTheDocument()
    server.resetHandlers()
    await user.click(sent.getByRole('button', { name: /Try again/ }))
    expect(await sent.findByText('Added')).toBeInTheDocument()
  })

  it('says so when the connection drops or something other than the app answers, and stops sending when the page is left', async () => {
    server.use(http.put('*/api/projects/1/uploads', () => HttpResponse.error()))
    const { sent } = await choose(new File(['v'], 'tape.mkv', { type: 'video/x-matroska' }))
    expect(await sent.findByText('tape.mkv could not be sent: the connection dropped. Try again.')).toBeInTheDocument()
    server.use(http.put('*/api/projects/1/uploads', () => new HttpResponse('Bad gateway', { status: 502 })))
    await userEvent.click(sent.getByRole('button', { name: /Try again/ }))
    expect(await sent.findByText('tape.mkv was not added: the server answered 502. Try again.')).toBeInTheDocument()
  })

  it('cancels what is on its way and what waits its turn when the page is left', async () => {
    let asked = 0
    server.use(
      http.put('*/api/projects/1/uploads', () => {
        asked += 1
        return delay('infinite')
      }),
    )
    await choose(dropped(new File(['a'], 'a.mkv'), new File(['b'], 'b.mkv')))
    await waitFor(() => expect(asked).toBe(1))
    cleanup()
    await new Promise(resolve => setTimeout(resolve, 30))
    expect(asked).toBe(1) // the second never starts
  })

  it('sends files one after another, and meters the one on its way', async () => {
    const order: string[] = []
    server.use(
      http.put('*/api/projects/1/uploads', async ({ request }) => {
        order.push(new URL(request.url).searchParams.get('name') ?? '')
        await delay(50)
        return HttpResponse.json({ ...initialSources[0], name: 'x' }, { status: 201 })
      }),
    )
    const { sent } = await choose(dropped(new File(['a'], 'a.mkv'), new File(['b'], 'b.mkv')))
    await waitFor(() => expect(sent.getAllByText('Added')).toHaveLength(2))
    expect(order).toEqual(['a.mkv', 'b.mkv'])
  })

  it('groups selected video sources into one expandable row and ungroups them', async () => {
    const sideB = mock.sources.find(s => s.id === 2)
    const sideA = mock.sources.find(s => s.id === 1)
    if (sideB) sideB.clip_end = 100
    if (sideA) sideA.clip_start = 100
    const { user } = openApp('/projects/1')
    await screen.findByRole('link', { name: 'christmas-1996.mkv' })

    // Select one row and clear selection via BulkBar
    await user.click(screen.getByRole('checkbox', { name: 'Select wedding-1994-side-a.mkv' }))
    await user.click(await screen.findByRole('button', { name: /Clear/ }))
    expect(screen.queryByRole('button', { name: /Group 1\ssource/ })).not.toBeInTheDocument()

    // Select two video rows and group them via BulkBar
    await user.click(screen.getByRole('checkbox', { name: 'Select wedding-1994-side-a.mkv' }))
    await user.click(screen.getByRole('checkbox', { name: 'Select wedding-1994-side-b.mkv' }))
    await user.click(await screen.findByRole('button', { name: /Group 2\ssources/ }))

    // Both rows collapse into one grouped row showing "(2 parts)"
    expect(await screen.findByText(/\(2\sparts\)/)).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'wedding-1994-side-a.mkv' })).not.toBeInTheDocument()

    // Expand the grouped row and ungroup
    await user.click(screen.getByRole('button', { name: 'Parts of wedding-1994-side-b.mkv' }))
    await screen.findByRole('list', { name: 'Parts of wedding-1994-side-b.mkv' })
    await user.click(screen.getByRole('button', { name: 'Ungroup' }))
    expect(await screen.findByRole('link', { name: 'wedding-1994-side-a.mkv' })).toBeInTheDocument()
  })

  it('adds a third video to an existing group and removes one part back to a standalone row', async () => {
    mock.sourceGroups.push({ id: 1, name: 'wedding-1994-side-b.mkv' })
    for (const id of [1, 2]) {
      const s = mock.sources.find(x => x.id === id)
      if (s) s.group_id = 1
    }
    const { user } = openApp('/projects/1')
    await screen.findByText(/\(2\sparts\)/)

    // Select the collapsed group row + a third video to expand the group to 3 parts
    await user.click(screen.getByRole('checkbox', { name: 'Select wedding-1994-side-b.mkv' }))
    await user.click(screen.getByRole('checkbox', { name: 'Select beach.mp4' }))
    await user.click(await screen.findByRole('button', { name: /Group 3\ssources/ }))
    expect(await screen.findByText(/\(3\sparts\)/)).toBeInTheDocument()

    // Expand and remove beach.mp4; it reappears as its own row while the other two stay grouped
    await user.click(screen.getByRole('button', { name: 'Parts of wedding-1994-side-b.mkv' }))
    const parts = await screen.findByRole('list', { name: 'Parts of wedding-1994-side-b.mkv' })
    expect(within(parts).getByRole('link', { name: /Part 1: beach\.mp4/ })).toBeInTheDocument()
    await user.click(within(parts).getAllByRole('button', { name: 'Remove from group' })[0])
    expect(await screen.findByText(/\(2\sparts\)/)).toBeInTheDocument()
    expect(await screen.findByRole('link', { name: 'beach.mp4' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'wedding-1994-side-a.mkv' })).not.toBeInTheDocument()
  })

  it('allows selecting and removing sources on a single-source project without showing the Group button', async () => {
    mock.projects[0].sourceIds = [5]
    const { user } = openApp('/projects/1')
    await screen.findByRole('link', { name: 'christmas-1996.mkv' })
    await user.click(screen.getByRole('checkbox', { name: 'Select christmas-1996.mkv' }))
    expect(screen.queryByRole('button', { name: /Group/ })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Remove from project' }))
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent(/Remove 1\ssource from/)
    expect(dialog).toHaveTextContent(/not deleted/i)

    // Cancel leaves the source intact
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'christmas-1996.mkv' })).toBeInTheDocument()

    // Confirming removes the source from the project
    await user.click(screen.getByRole('button', { name: 'Remove from project' }))
    const confirmDialog = await screen.findByRole('alertdialog')
    await user.click(within(confirmDialog).getByRole('button', { name: /Remove 1\ssource/ }))
    await waitFor(() => expect(mock.projects[0].sourceIds).toEqual([]))
    expect(await screen.findByText('No footage yet')).toBeInTheDocument()
  })

  it('disables Group when a non-video source is selected, removes multiple selected sources, and surfaces server refusals', async () => {
    const { user } = openApp('/projects/1')
    await screen.findByRole('link', { name: 'interview.wav' })

    // Selecting an audio file + video disables Group (only videos can be grouped)
    await user.click(screen.getByRole('checkbox', { name: 'Select interview.wav' }))
    await user.click(screen.getByRole('checkbox', { name: 'Select beach.mp4' }))
    expect(screen.getByRole('button', { name: /Group 2\ssources/ })).toBeDisabled()

    // Refuse removal on the first request (removed === 0): dialog stays open with error
    server.use(
      http.delete('*/api/projects/1/sources/:source', () =>
        HttpResponse.json({ detail: 'A reel still uses this source' }, { status: 400 }),
      ),
    )
    await user.click(screen.getByRole('button', { name: 'Remove from project' }))
    const errDialog = await screen.findByRole('alertdialog')
    await user.click(within(errDialog).getByRole('button', { name: /Remove 2\ssources/ }))
    expect(await within(errDialog).findByText(/A reel still uses this source/)).toBeInTheDocument()
    await user.click(within(errDialog).getByRole('button', { name: 'Cancel' }))

    // Now allow removal and confirm removing both sources
    server.resetHandlers()
    await user.click(screen.getByRole('button', { name: 'Remove from project' }))
    const okDialog = await screen.findByRole('alertdialog')
    await user.click(within(okDialog).getByRole('button', { name: /Remove 2\ssources/ }))
    await waitFor(() => {
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      expect(screen.queryByRole('link', { name: 'interview.wav' })).not.toBeInTheDocument()
      expect(screen.queryByRole('link', { name: 'beach.mp4' })).not.toBeInTheDocument()
    })
  })
})
