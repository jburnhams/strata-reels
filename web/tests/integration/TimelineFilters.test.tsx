import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { HttpResponse, http } from 'msw'
import { renderWithStrata } from 'strata-react/testing'
import { afterEach, describe, expect, it } from 'vitest'
import { filterKinds } from '../../src/mocks/filters'
import { FilterPanel } from '../../src/screens/FilterPanel'
import { type FilterEditorProps, registerFilterEditor, unregisterFilterEditor } from '../../src/screens/filterEditors'
import { ParamForm } from '../../src/screens/ParamForm'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

const TAPE = 'christmas-1996.mkv'

/** A timeline with one scene on it, opened on the Timeline tab. */
async function withScene() {
  const app = openApp('/projects/1?tab=timeline')
  await screen.findByRole('region', { name: 'Add from a tape' })
  await app.user.selectOptions(screen.getByRole('combobox', { name: 'Tape' }), TAPE)
  const table = await screen.findByRole('grid', { name: 'Scenes of the tape' })
  await app.user.click(within(table).getByRole('button', { name: 'Add scene Scene 1' }))
  await waitFor(() => expect(mock.timelines[1]?.length).toBe(1))
  return app
}

const doc = () =>
  mock.timelines[1]?.at(-1)?.doc as unknown as {
    filters: {
      id: string
      kind: string
      lane: number
      at: string
      link: string[]
      params: Record<string, unknown>
      label: string
      attach: unknown
    }[]
  }
const addFilter = async (user: ReturnType<typeof openApp>['user']) => {
  await user.click(await screen.findByRole('button', { name: 'Add filter' }))
  await waitFor(() => expect(doc().filters.length).toBeGreaterThan(0))
}

afterEach(() => {
  cleanup()
  unregisterFilterEditor('blur')
})

describe('Filters on the timeline', { timeout: 20_000 }, () => {
  it('offers the kinds and presets the server lists', async () => {
    await withScene()
    const menu = await screen.findByRole('combobox', { name: 'Filter to add' })
    const names = within(menu)
      .getAllByRole('option')
      .map(o => o.textContent)
    expect(names).toEqual(['Paused VHS', 'vhs', 'blur', 'pause', 'focus', 'camera', 'greenscreen', 'gain', 'hiss'])
  })

  it('adds the Paused VHS preset as a picture filter with its sound, linked, on lanes of their own', async () => {
    const { user } = await withScene()
    await addFilter(user)
    const items = doc().filters
    expect(items.map(f => f.kind)).toEqual(['pause', 'gain', 'hiss'])
    expect(items[0]?.link).toEqual([items[1]?.id, items[2]?.id])
    expect(items.map(f => f.lane)).toEqual([0, 0, 1])
    expect(await screen.findByRole('button', { name: /Paused VHS \(\+2 linked\)/ })).toBeInTheDocument()
  })

  it('adds one kind on its own, and attaches it to the chosen shot', async () => {
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'vhs')
    // A lone shot (a scene is a group, which chooses all of its shots): add shot 1, then choose it.
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const shots = await screen.findByRole('grid', { name: 'Shots of the tape' })
    await user.click(within(shots).getAllByRole('button', { name: /^Add shot/ })[0] as HTMLElement)
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(2))
    const bars = await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })
    await user.click(bars.at(-1) as HTMLElement)
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    expect(doc().filters[0]).toMatchObject({ kind: 'vhs', lane: 0 })
    const shotsOnTimeline = (mock.timelines[1]?.at(-1)?.doc.shots ?? []) as { id: string; at: string }[]
    const lone = shotsOnTimeline.at(-1)
    expect(doc().filters[0]?.attach).toEqual({ shot: lone?.id, offset: String(Number(doc().filters[0]?.at) - Number(lone?.at)) })
    // the filter goes when its shot does
    await user.click((await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })).at(-1) as HTMLElement)
    await user.click(screen.getByRole('button', { name: 'Delete selection' }))
    await waitFor(() => expect(doc().filters).toHaveLength(0))
  })

  it('draws the settings of a chosen filter from the server, and saves a change as one edit that keeps only what differs', async () => {
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'vhs')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await user.click(await screen.findByRole('button', { name: /^vhs/ }))
    const form = await screen.findByRole('region', { name: 'Settings of vhs' })
    expect(within(form).getByRole('group', { name: 'Roll' })).toBeInTheDocument()
    await user.click(within(form).getByRole('switch', { name: /Static in black and white/ }))
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ static_mono: false }))
  })

  it('draws the camera path editor: starts a slow push, saves an ease, and removes a point', async () => {
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'camera')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await user.click(await screen.findByRole('button', { name: /^camera/ }))
    const form = await screen.findByRole('region', { name: 'Settings of camera' })
    expect(within(form).getByText('The camera is holding still')).toBeInTheDocument()
    await user.click(within(form).getByRole('button', { name: 'Start a slow push in' }))
    await waitFor(() => expect(doc().filters[0]?.params.waypoints).toHaveLength(2))
    expect(doc().filters[0]?.params.waypoints).toEqual([
      { t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' },
      { t: 1, cx: 0.5, cy: 0.5, zoom: 1.33, ease: 'inout' },
    ])
    const list = await within(form).findByRole('list', { name: 'Waypoints' })
    await user.selectOptions(within(list).getByRole('combobox', { name: 'Ease into End' }), 'linear')
    await waitFor(() => expect(((doc().filters[0]?.params.waypoints ?? []) as { ease: string }[])[1]?.ease).toBe('linear'))
    await user.click(within(list).getByRole('button', { name: 'Remove End' }))
    await waitFor(() => expect(doc().filters[0]?.params.waypoints).toHaveLength(1))
  })

  it('unlinks the items of a pair, so each moves alone', async () => {
    const { user } = await withScene()
    await addFilter(user)
    await user.click(await screen.findByRole('button', { name: /Paused VHS \(\+2 linked\)/ }))
    await user.click(await screen.findByRole('button', { name: 'Unlink from these' }))
    await waitFor(() => expect(doc().filters.map(f => f.link)).toEqual([[], [], []]))
  })

  it('deletes a chosen filter and leaves the links of the others clean', async () => {
    const { user } = await withScene()
    await addFilter(user)
    await user.click(await screen.findByRole('button', { name: /Paused VHS \(\+2 linked\)/ }))
    await user.click(await screen.findByRole('button', { name: 'Delete filter' }))
    await waitFor(() => expect(doc().filters.map(f => f.kind)).toEqual(['gain', 'hiss']))
    expect(doc().filters.map(f => f.link)).toEqual([[], []])
  })

  it('draws a kind-specific editor registered for a kind, and keeps the params its form does not describe', async () => {
    registerFilterEditor('blur', {
      Editor: ({ onChange }: FilterEditorProps) => (
        <button type="button" onClick={() => onChange({ path: [1, 2] })}>
          Draw the path
        </button>
      ),
    })
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'blur')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await user.click(await screen.findByRole('button', { name: /^blur/ }))
    await user.click(await screen.findByRole('button', { name: 'Draw the path' }))
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ path: [1, 2] }))
    const form = await screen.findByRole('region', { name: 'Settings of blur' })
    const passes = within(form).getByRole('textbox', { name: 'Passes' })
    await user.clear(passes)
    await user.type(passes, '3')
    await user.tab()
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ path: [1, 2], passes: 3 }))
  })

  it('says in words that a setting no generic form can draw belongs to the kind’s own editor', async () => {
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'camera')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await user.click(await screen.findByRole('button', { name: /^camera/ }))
    expect(await screen.findByText(/Waypoints: set in this filter's own editor/)).toBeInTheDocument()
  })

  it('moves and trims a chosen filter from the keyboard, a move carrying what is linked to it', async () => {
    const { user } = await withScene()
    await addFilter(user)
    const head = async () => screen.findByRole('button', { name: /Paused VHS \(\+2 linked\)/ })
    const f = () => doc().filters as unknown as { at: string; length: string; lane: number }[]
    ;(await head()).focus()
    await user.keyboard('{Control>}{ArrowRight}{/Control}')
    await waitFor(() => expect(f().map(x => x.at)).toEqual(['0.5', '0.5', '0.5']))
    ;(await head()).focus()
    await user.keyboard('{Alt>}{ArrowRight}{/Alt}')
    await waitFor(() => expect(f()[0]?.length).toBe('3.5'))
    ;(await head()).focus()
    await user.keyboard('{Alt>}{Shift>}{ArrowRight}{/Shift}{/Alt}')
    await waitFor(() => expect(Number(f()[0]?.at)).toBeGreaterThan(0.5))
  }, 30_000)

  it('refuses a drag of a sound filter onto the picture filters, in words', async () => {
    const { user } = await withScene()
    await addFilter(user)
    const sound = await screen.findByRole('button', { name: /Mute under the pause/ })
    sound.focus()
    await user.keyboard('{Control>}{ArrowUp}{/Control}')
    expect(await screen.findByText(/A sound filter stays among the sound filters/)).toBeInTheDocument()
  })

  it('keeps a shot on the video lane when it is dragged onto a filter lane, saying so', async () => {
    const { user } = await withScene()
    await addFilter(user)
    const shot = (await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ }))[0] as HTMLElement
    shot.focus()
    await user.keyboard('{Control>}{ArrowUp}{/Control}')
    expect(await screen.findByText(/A shot stays on the video lane/)).toBeInTheDocument()
  })

  it('deletes the chosen filter bar with the selection, and links two filters, choosing a linked one from the list', async () => {
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'vhs')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await user.selectOptions(screen.getByRole('combobox', { name: 'Filter to add' }), 'gain')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }, { timeout: 5000 }))
    await waitFor(() => expect(doc().filters).toHaveLength(2))
    await user.click(await screen.findByRole('button', { name: /^vhs/ }))
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Link to' }), 'gain')
    await user.click(screen.getByRole('button', { name: 'Link' }))
    await waitFor(() => expect(doc().filters.map(x => x.link.length)).toEqual([1, 1]))
    await user.click(await screen.findByRole('button', { name: 'gain' }))
    expect(await screen.findByRole('region', { name: /Settings of gain/ })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Delete selection' }))
    await waitFor(() => expect(doc().filters.map(x => x.kind)).toEqual(['vhs']))
  })

  it('names a filter, takes another random draw and detaches it from its shot', async () => {
    const { user } = await withScene()
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    const shots = await screen.findByRole('grid', { name: 'Shots of the tape' })
    await user.click(within(shots).getAllByRole('button', { name: /^Add shot/ })[0] as HTMLElement)
    await waitFor(() => expect(mock.timelines[1]?.length).toBe(2))
    await user.click((await screen.findAllByRole('button', { name: /christmas-1996\.mkv from/ })).at(-1) as HTMLElement)
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'vhs')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await user.click(await screen.findByRole('button', { name: /^vhs/ }))
    const name = await screen.findByRole('textbox', { name: 'Name' })
    await user.type(name, 'Glitchy')
    await user.tab()
    await waitFor(() => expect(doc().filters[0]?.label).toBe('Glitchy'))
    await user.click(screen.getByRole('button', { name: 'Another random draw' }))
    await waitFor(() => expect((doc().filters[0] as unknown as { seed: number }).seed).toBe(1))
    await user.click(screen.getByRole('button', { name: 'Detach from its shot' }))
    await waitFor(() => expect(doc().filters[0]?.attach).toBeNull())
  }, 30_000)
})

describe('The settings form', { timeout: 20_000 }, () => {
  const open = async (kind: string) => {
    const app = await withScene()
    await app.user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), kind)
    await app.user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    await app.user.click(await screen.findByRole('button', { name: new RegExp(`^${kind}`) }))
    return { ...app, form: await screen.findByRole('region', { name: `Settings of ${kind}` }) }
  }

  it('saves a slider once it has rested, as one edit, and rounds a whole-number setting', async () => {
    const { user, form } = await open('vhs')
    const slider = within(form).getByRole('slider', { name: 'Roll wraps' })
    slider.focus()
    await user.keyboard('{ArrowRight}{ArrowRight}')
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ roll_wraps: 3 }), { timeout: 3000 })
    expect(mock.timelines[1]?.length).toBe(3) // the scene, the filter, one setting: not a revision per step
  })

  it('saves a slider that is still moving when the form goes away', async () => {
    const { user, form } = await open('vhs')
    within(form).getByRole('slider', { name: 'Roll wraps' }).focus()
    await user.keyboard('{ArrowRight}')
    await user.selectOptions(screen.getByRole('combobox', { name: 'Filter to add' }), 'gain')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }, { timeout: 5000 }))
    await user.click(await screen.findByRole('button', { name: /^gain/ }))
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ roll_wraps: 2 }))
  })

  it('sends nothing for a filter after it is deleted, even with a slider still moving, and drops it from the selection', async () => {
    const { user, form } = await open('vhs')
    within(form).getByRole('slider', { name: 'Roll wraps' }).focus()
    await user.keyboard('{ArrowRight}')
    fireEvent.click(screen.getByRole('button', { name: 'Delete selection' })) // not the panel's own button
    await waitFor(() => expect(doc().filters).toHaveLength(0))
    const revisions = mock.timelines[1]?.length
    await new Promise(r => setTimeout(r, 800)) // past the slider's rest
    expect(mock.timelines[1]?.length).toBe(revisions) // no filter_set for the dead id
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('draws a number field where a setting has no ends, and a choice as a select', async () => {
    const { user, form } = await open('blur')
    const sigma = within(form).getByRole('textbox', { name: 'Blur (px)' })
    await user.clear(sigma)
    await user.type(sigma, '4.5')
    await user.tab()
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ sigma: 4.5 }))
    const passes = within(form).getByRole('textbox', { name: 'Passes' })
    await user.clear(passes)
    await user.type(passes, '3')
    await user.tab()
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ sigma: 4.5, passes: 3 }))
  })

  it('draws a choice as a select and saves the change', async () => {
    const { user, form } = await open('pause')
    await user.selectOptions(within(form).getByRole('combobox', { name: 'Sign' }), 'bars')
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ sign_style: 'bars' }))
  })

  it('draws a word with no list to choose from as a text field, saved when it is left', async () => {
    const { user, form } = await open('pause')
    const word = within(form).getByRole('textbox', { name: 'Sign word' })
    await user.click(word)
    await user.tab() // left unchanged: nothing is saved
    expect(doc().filters[0]?.params).toEqual({})
    await user.clear(word)
    await user.type(word, 'STOP')
    await user.tab()
    await waitFor(() => expect(doc().filters[0]?.params).toEqual({ sign_text: 'STOP' }))
  })
})

describe('Edge cases of the filter panel', { timeout: 20_000 }, () => {
  it('starts on the first kind when the server has no presets', async () => {
    server.use(http.get('*/api/filter-kinds', () => HttpResponse.json({ ...filterKinds, presets: [] })))
    const { user } = await withScene()
    const menu = await screen.findByRole('combobox', { name: 'Filter to add' })
    expect(menu).toHaveValue('vhs')
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters.map(f => f.kind)).toEqual(['vhs']))
  })

  it('adds a filter of three seconds when the length is cleared', async () => {
    const { user } = await withScene()
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Filter to add' }), 'gain')
    await user.clear(await screen.findByRole('textbox', { name: 'Lasts' }))
    await user.click(await screen.findByRole('button', { name: 'Add filter' }))
    await waitFor(() => expect(doc().filters).toHaveLength(1))
    expect((doc().filters[0] as unknown as { length: string }).length).toBe('3')
  })

  it('shows a filter saved before links, domains and settings existed, of a kind the server no longer knows, with no settings', async () => {
    const { user } = await withScene()
    const last = mock.timelines[1]?.at(-1)
    // The server accepts this shape (`check` and `_links` fill in what is missing), so the editor must too.
    const ghost = { id: 'f9', kind: 'ghost', lane: 0, at: '1', length: '2' }
    ;(last?.doc as unknown as { filters: unknown[] }).filters = [ghost]
    await user.click(await screen.findByRole('radio', { name: 'Shots' }))
    await user.click((await screen.findAllByRole('button', { name: /^Add shot/ }))[0] as HTMLElement)
    await user.click(await screen.findByRole('button', { name: /^ghost/ }))
    expect(await screen.findByRole('region', { name: 'Settings of ghost' })).toBeInTheDocument()
  })

  it('sends a number setting back to its default when its field is cleared', async () => {
    const changes: [string, unknown][] = []
    const blur = filterKinds.kinds.find(k => k.kind === 'blur')
    const user = userEvent.setup()
    renderWithStrata(
      <ParamForm settings={(blur?.settings ?? []) as never} values={{ sigma: 4, passes: 1 }} onChange={(n, v) => changes.push([n, v])} />,
    )
    await user.clear(screen.getByRole('textbox', { name: 'Blur (px)' }))
    await user.tab()
    expect(changes).toEqual([['sigma', 2]])
  })

  it('reports a slider that is still moving when its form goes away, so the change is not lost', async () => {
    const changes: [string, unknown][] = []
    const vhs = filterKinds.kinds.find(k => k.kind === 'vhs')
    const wanted = ['intensity', 'static_mono', 'roll_wraps', 'ease']
    const settings = (vhs?.settings ?? []).filter(x => wanted.includes(String(x.name))) as never
    const user = userEvent.setup()
    const { unmount } = renderWithStrata(
      <ParamForm
        settings={settings}
        values={{ intensity: 0.5, static_mono: true, roll_wraps: 1, ease: 2.4 }}
        onChange={(n, v) => changes.push([n, v])}
      />,
    )
    screen.getByRole('slider', { name: 'Roll wraps' }).focus()
    await user.keyboard('{ArrowRight}')
    unmount()
    expect(changes).toEqual([['roll_wraps', 2]])
  })

  it('drops a flushing slider edit when the chosen filter is removed from the panel', async () => {
    const edits: unknown[] = []
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const filter = {
      id: 'f-dead',
      kind: 'vhs',
      domain: 'picture' as const,
      lane: 0,
      at: '0',
      length: '3',
      attach: null,
      params: {},
      seed: 0,
      label: '',
      link: [],
    }
    const ui = (filters: readonly (typeof filter)[]) => (
      <QueryClientProvider client={qc}>
        <FilterPanel
          filters={filters}
          shots={[]}
          chosen={filters[0]?.id}
          shot={undefined}
          position={0}
          phase="idle"
          onEdit={e => edits.push(e)}
          onChoose={() => {}}
        />
      </QueryClientProvider>
    )
    const user = userEvent.setup()
    const { rerender } = renderWithStrata(ui([filter]))
    const slider = await screen.findByRole('slider', { name: 'Roll wraps' })
    slider.focus()
    await user.keyboard('{ArrowRight}')
    rerender(ui([]))
    expect(edits).toEqual([])
  })
})
