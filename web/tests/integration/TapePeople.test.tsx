import { HttpResponse, http } from 'msw'
import { expectOneFilledButton } from 'strata-react/testing'
import { describe, expect, it } from 'vitest'
import { peopleNaming, runError, runPartWay, startNaming } from '../../src/mocks/handlers'
import { peopleWaiting, tapePeople } from '../../src/mocks/tape'
import { openApp, screen, waitFor, within } from '../utils/render'
import { mock, server } from '../utils/server'

// The tape page's People tab over the mock server's christmas-1996.mkv: Tom, Ella and Grandma Rose named, or (after
// `startNaming`) three groups of faces left to answer before the scenes are described.

// By its heading's text, not its role: a role query walks the whole tape page and can outlast findBy's second.
const group = async () => (await screen.findByText('Who is this?', { selector: 'h3' })).closest('section')!

describe('the people on a tape', () => {
  it('lists the people named on the tape, longest on screen first, and says what was set aside', async () => {
    openApp('/sources/5?view=people')
    expect(await screen.findByText(/^3\speople named; 4\stracks skipped; 1\strack not faces; 9\stracks too small/)).toBeInTheDocument()
    const named = screen.getByRole('region', { name: 'Named on this tape' })
    expect(
      within(named)
        .getAllByRole('listitem')
        .map(li => li.querySelector('p')?.textContent),
    ).toEqual(['Tom', 'Ella', 'Grandma Rose'])
    expect(screen.getByText('Everyone is answered')).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Who is this?' })).toBeNull()
  })

  it('shows who is in each scene and what they do', async () => {
    const { user } = openApp('/sources/5')
    const list = await screen.findByRole('list', { name: 'Chapters' })
    const first = within(list).getByRole('listitem', { name: 'Scene 1' })
    expect(first).toHaveTextContent('Tom, Ella and Grandma Rose')
    await user.click(within(first).getByRole('button', { name: 'What scene 1 shows, and why' }))
    expect(within(first).getByText('Who does what')).toBeInTheDocument()
    expect(within(first).getByText('Tom waves at the camera')).toBeInTheDocument()
  })

  it('asks for one group at a time, the suggestion the one filled button, and answers it with Undo in reach', async () => {
    startNaming()
    const { user } = openApp('/sources/5?view=people')
    let asked = await group()
    expect(within(asked).getByText('3 groups left')).toBeInTheDocument()
    // every face of the group, each one a choice, all chosen to start with: the answer is for the whole group
    const faces = within(asked).getAllByRole('checkbox', { name: /Face \d, on screen for / })
    expect(faces).toHaveLength(8)
    expect(faces.every(f => (f as HTMLInputElement).checked)).toBe(true)
    expect(within(asked).getByText(/^Every face is chosen, so your answer is for the whole group\./)).toBeInTheDocument()
    expectOneFilledButton()
    await user.click(within(asked).getByRole('button', { name: 'This is Uncle Pete' }))
    asked = await group()
    expect(within(asked).getByText('2 groups left')).toBeInTheDocument()
    expect(screen.getByText('Named Uncle Pete.')).toBeInTheDocument()
    // nothing has gone to the server yet: Undo brings the group back
    expect(mock.people[5].groups).toHaveLength(3)
    await user.click(screen.getByRole('button', { name: 'Undo' }))
    expect(within(await group()).getByText('3 groups left')).toBeInTheDocument()
    // answering the next commits the one before
    await user.click(within(await group()).getByRole('button', { name: 'This is Uncle Pete' }))
    asked = await group()
    expectOneFilledButton() // no suggestion: the name's own button is the filled one
    await user.click(within(asked).getByRole('button', { name: 'Create person' }))
    expect(within(asked).getByText('Type a name or choose someone from the list.')).toBeInTheDocument()
    await user.type(within(asked).getByRole('combobox', { name: 'Their name' }), 'Auntie Jean')
    await user.click(within(asked).getByRole('button', { name: 'Create person' }))
    await waitFor(() => expect(mock.people[5].people.map(p => p.name)).toContain('Uncle Pete'))
    expect(await screen.findByRole('region', { name: 'Named on this tape' })).toHaveTextContent('Uncle Pete')
    // an answer still in its window is sent when the page goes, which would land in the next test's mock: take it back
    await user.click(screen.getByRole('button', { name: 'Undo' }))
  })

  it('adds a group to someone named before via the combobox, skips one, or says it is not faces', async () => {
    startNaming()
    const { user } = openApp('/sources/5?view=people')
    let asked = await group()
    const combo = await within(asked).findByRole('combobox', { name: 'Someone else' })
    expect(within(asked).getByRole('button', { name: 'Create person' })).toBeInTheDocument()
    await user.click(combo)
    await user.type(combo, 'To')
    const listbox = await within(asked).findByRole('listbox', { name: 'People named before' })
    await user.click(within(listbox).getByRole('option', { name: /Tom/ }))
    await user.click(within(asked).getByRole('button', { name: 'Add to' }))
    asked = await group()
    await user.click(within(asked).getByRole('button', { name: 'Skip' }))
    asked = await group()
    expect(within(asked).getByText('The last group')).toBeInTheDocument()
    expect(within(asked).getByText('No picture')).toBeInTheDocument()
    expect(within(asked).getByText('One face in this group.')).toBeInTheDocument()
    // the group's first sight plays in the player beside: the contents mark the chapter it is in
    await user.click(within(asked).getByRole('button', { name: 'Play from 1:28:22' }))
    const contents = screen.getByRole('list', { name: 'Chapters of the tape' })
    expect(
      within(contents)
        .getAllByRole('listitem')
        .map(i => i.getAttribute('aria-current')),
    ).toEqual([null, 'time', null])
    await user.click(within(asked).getByRole('button', { name: 'Not faces' }))
    expect(await screen.findByText('Every group is answered')).toBeInTheDocument()
    await waitFor(() => expect(mock.people[5].skipped).toBe(2))
    expect(mock.people[5].people.find(p => p.name === 'Tom')?.tracks).toBe(46)
    await user.click(screen.getByRole('button', { name: 'Undo' }))
  })

  it('splits a group that is two people: the answer is for the faces chosen, the rest stay to be answered', async () => {
    startNaming()
    const { user } = openApp('/sources/5?view=people')
    let asked = await group()
    // nothing chosen, nothing can be answered
    await user.click(within(asked).getByRole('button', { name: 'Choose none' }))
    expect(within(asked).getByText('No face is chosen: choose the faces your answer is for.')).toBeInTheDocument()
    expect(within(asked).getByRole('button', { name: 'This is Uncle Pete' })).toBeDisabled()
    expect(within(asked).getByRole('button', { name: 'Skip' })).toBeDisabled()
    expect(within(asked).getByRole('button', { name: 'Not faces' })).toBeDisabled()
    await user.type(within(asked).getByRole('combobox', { name: 'Someone else' }), 'Cousin Amy')
    await user.click(within(asked).getByRole('button', { name: 'Create person' }))
    expect(within(asked).getByText('Choose the faces that are them first.')).toBeInTheDocument()
    await user.clear(within(asked).getByRole('combobox', { name: 'Someone else' }))
    await user.click(within(asked).getByRole('checkbox', { name: /^Select Face 2,/ }))
    await user.click(within(asked).getByRole('checkbox', { name: /^Select Face 4,/ }))
    expect(within(asked).getByText(/^Your answer is for the 2\schosen faces; the other 6\sfaces stay in the group\.$/)).toBeInTheDocument()
    expectOneFilledButton()
    await user.type(within(asked).getByRole('combobox', { name: 'Someone else' }), 'Cousin Amy')
    await user.click(within(asked).getByRole('button', { name: 'Create person' }))
    // the rest of the group is asked about next, still with its suggestion, every face chosen again
    asked = await group()
    expect(within(asked).getByText('3 groups left')).toBeInTheDocument()
    const rest = within(asked).getAllByRole('checkbox', { name: /Face \d, on screen for / })
    expect(rest).toHaveLength(6)
    expect(rest.every(f => (f as HTMLInputElement).checked)).toBe(true)
    expect(screen.getByText('Named Cousin Amy.')).toBeInTheDocument()
    await user.click(within(asked).getByRole('button', { name: 'Choose none' }))
    await user.click(within(asked).getByRole('checkbox', { name: /^Select Face 6,/ }))
    expect(within(asked).getByRole('button', { name: 'This one is Uncle Pete' })).toBeInTheDocument()
    await user.click(within(asked).getByRole('button', { name: /^Skip 1\sface$/ }))
    // the first answer went when the second was given: only its two tracks, the rest of the group still open
    await waitFor(() => expect(mock.people[5].people.find(p => p.name === 'Cousin Amy')?.tracks).toBe(2))
    expect(mock.people[5].groups[0].tracks).toEqual(['t3', 't14', 't25', 't27', 't31', 't33'])
    expect(within(await group()).getAllByRole('checkbox', { name: /Face \d, on screen for / })).toHaveLength(5)
    await user.click(screen.getByRole('button', { name: 'Undo' }))
  })

  it('sends an answer still in its Undo window when the page goes away', async () => {
    startNaming()
    const { user } = openApp('/sources/5?view=people')
    await user.click(within(await group()).getByRole('button', { name: 'This is Uncle Pete' }))
    expect(mock.people[5].groups).toHaveLength(3) // waiting out its window
    window.dispatchEvent(new Event('pagehide'))
    await waitFor(() => expect(mock.people[5].people.map(p => p.name)).toContain('Uncle Pete'))
  })

  it('says so when the answer sent as the page goes fails, and the group is back', async () => {
    startNaming()
    server.use(http.post('*/api/sources/:id/people', () => new HttpResponse(null, { status: 503 })))
    const { user } = openApp('/sources/5?view=people')
    await user.click(within(await group()).getByRole('button', { name: 'This is Uncle Pete' }))
    window.dispatchEvent(new Event('pagehide'))
    expect(await screen.findByText(/^The group is back: the answer did not go through\./)).toBeInTheDocument()
    expect(within(await group()).getByText('3 groups left')).toBeInTheDocument()
  })

  it('skips the rest, which lets the scenes be described', async () => {
    startNaming()
    const { user } = openApp('/sources/5?view=people')
    await group()
    expect(screen.getByText(/The scenes are described once the people are named/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Skip the rest' }))
    await waitFor(() => expect(mock.runs[5].stages.find(s => s.name === 'name_people')?.state).toBe('done'))
    expect(mock.people[5].done).toBe(true)
  })

  it('points the scenes to the People tab while the descriptions wait for names', async () => {
    server.use(...peopleNaming)
    openApp('/sources/5')
    expect(
      await screen.findByText(/; not described yet; 2 starts to check; people to name in the People tab first; chapters still to come\.$/),
    ).toBeInTheDocument()
  })

  it('says what the faces wait for while the tape’s job runs', async () => {
    server.use(
      runPartWay,
      http.get('*/api/sources/:id/people', () => HttpResponse.json(peopleWaiting())),
    )
    openApp('/sources/5?view=people')
    expect(await screen.findByText('Faces are followed once the shots are found.')).toBeInTheDocument()
    expect(screen.queryByText(/answered$/)).toBeNull()
  })

  it('says a tape has no faces at all', async () => {
    server.use(http.get('*/api/sources/:id/people', () => HttpResponse.json({ ...peopleWaiting(), waiting: null })))
    openApp('/sources/5?view=people')
    expect(await screen.findByText('No faces on this tape')).toBeInTheDocument()
  })

  it('lists someone added without a name or a face to show, seen once', async () => {
    const people = { ...tapePeople, people: [{ id: 9, name: null, tracks: 1, seconds: 4, face: null, crop: null }] }
    server.use(http.get('*/api/sources/:id/people', () => HttpResponse.json(people)))
    openApp('/sources/5?view=people')
    const named = await screen.findByRole('region', { name: 'Named on this tape' })
    expect(named).toHaveTextContent('Person 9')
    expect(named).toHaveTextContent('0:04 on screen, seen once')
    expect(within(named).getByText('No picture')).toBeInTheDocument()
  })

  it('still asks about the faces when the steps cannot be read, without offering to skip them', async () => {
    startNaming()
    server.use(runError)
    openApp('/sources/5?view=people')
    await group()
    expect(screen.queryByRole('button', { name: 'Skip the rest' })).toBeNull()
  })

  it('says when the people named before cannot be read and offers retry, or when nobody else is named', async () => {
    startNaming()
    let fail = true
    server.use(
      http.get('*/api/people', () =>
        fail ? new HttpResponse(null, { status: 503 }) : HttpResponse.json([{ id: 4, name: 'Uncle Pete', faces: 12 }]),
      ),
    )
    const { user } = openApp('/sources/5?view=people')
    const asked = await group()
    expect(await within(asked).findByText('Could not load people named before.')).toBeInTheDocument()
    fail = false
    await user.click(within(asked).getByRole('button', { name: 'Try again' }))
    expect(await within(asked).findByText('Nobody else is named on any tape yet.')).toBeInTheDocument()
  })

  it('supports keyboard navigation in the person combobox, exposes aria-activedescendant, and selects the arrowed option', async () => {
    startNaming()
    const { user } = openApp('/sources/5?view=people')
    const asked = await group()
    const combo = await within(asked).findByRole('combobox', { name: 'Someone else' })
    await user.click(combo)
    const listbox = await within(asked).findByRole('listbox', { name: 'People named before' })
    const opts = within(listbox).getAllByRole('option')
    expect(combo).toHaveAttribute('aria-activedescendant', opts[0]!.id)
    await user.keyboard('{ArrowDown}')
    expect(combo).toHaveAttribute('aria-activedescendant', opts[1]!.id)
    expect(opts[1]).toHaveAttribute('aria-selected', 'true')
    await user.keyboard('{ArrowUp}')
    expect(combo).toHaveAttribute('aria-activedescendant', opts[0]!.id)
    await user.keyboard('{Escape}')
    expect(within(asked).queryByRole('listbox')).toBeNull()
    await user.clear(combo)
    await user.type(combo, 'a')
    await user.clear(combo)
    await user.keyboard('{ArrowDown}{Enter}')
    expect(combo).toHaveValue('Tom')
    expect(within(asked).getByRole('button', { name: 'Add to' })).toBeInTheDocument()
  })

  it('shows skipped face groups in a disclosure and lets the person re-answer them', async () => {
    const { user } = openApp('/sources/5?view=people')
    await user.click(await screen.findByRole('button', { name: /Skipped \(1\sgroup\)/ }))
    const list = await screen.findByRole('list', { name: 'Skipped face groups' })
    await user.click(within(list).getByRole('button', { name: 'Re-answer' }))
    const reanswer = await screen.findByRole('region', { name: 'Re-answer skipped group' })
    expect(within(reanswer).queryByRole('button', { name: 'Skip' })).toBeNull()
    await user.click(within(list).getByRole('button', { name: 'Hide' }))
    expect(screen.queryByRole('region', { name: 'Re-answer skipped group' })).toBeNull()
    await user.click(within(list).getByRole('button', { name: 'Re-answer' }))
    const again = await screen.findByRole('region', { name: 'Re-answer skipped group' })
    await user.type(within(again).getByRole('combobox', { name: 'Their name' }), 'Cousin Sam')
    await user.click(within(again).getByRole('button', { name: 'Create person' }))
    window.dispatchEvent(new Event('pagehide'))
    await waitFor(() => expect(mock.people[5].people.map(p => p.name)).toContain('Cousin Sam'))
    expect(mock.people[5].skipped_groups).toHaveLength(0)
  })

  it('saves a tape capture date and expands restoration references for named cast members', async () => {
    server.use(
      http.get('*/api/sources/:id/cast-references', () =>
        HttpResponse.json({
          capture_date: { date: '1989-12-25', precision: 'day', source: 'human' },
          people: [
            {
              identity_id: 1,
              name: 'Grandma Rose',
              allowed: true,
              reason: null,
              references: [{ face_id: 42, image_id: 7, crop: '/api/files/sig/face-crops/5/42', weight: 1 }],
            },
            { identity_id: 2, name: null, allowed: false, reason: null, references: [] },
            { identity_id: 3, name: 'Tom', allowed: false, reason: 'allow_compose is false', references: [] },
          ],
        }),
      ),
    )
    const { user } = openApp('/sources/5?view=people')
    const input = await screen.findByLabelText('Capture date')
    await user.type(input, '19891225')
    await user.click(screen.getByRole('button', { name: 'Save date' }))
    expect(await screen.findByText(/Recorded 1989-12-25/)).toBeInTheDocument()

    // Clearing the date sends null and clears the recorded note
    await user.clear(input)
    await user.click(screen.getByRole('button', { name: 'Save date' }))
    expect(await screen.findByText(/e\.g\. 1989-12-25/)).toBeInTheDocument()

    await user.click(screen.getByText('Restoration references'))
    expect(await screen.findByText('1 reference')).toBeInTheDocument()
    expect(screen.getByText('Person 2')).toBeInTheDocument()
    expect(screen.getByText('Not allowed')).toBeInTheDocument()
    expect(screen.getByText('allow_compose is false')).toBeInTheDocument()
  })

  it('shows computed ages and flags cast members without a birth date', async () => {
    server.use(
      http.get('*/api/sources/:id/cast-ages', () =>
        HttpResponse.json({
          missing_dob: [{ id: 2, name: 'Ella' }],
          people: [
            { id: 1, name: 'Tom', birth_date: '1983-12-25', missing_dob: false, min_age_years: 6, max_age_years: 8, age_band: '6-12' },
            { id: 2, name: 'Ella', birth_date: null, missing_dob: true, min_age_years: null, max_age_years: null, age_band: null },
            {
              id: 3,
              name: 'Grandma Rose',
              birth_date: '1925-04-01',
              missing_dob: false,
              min_age_years: 64,
              max_age_years: 64,
              age_band: '60+',
            },
          ],
          by_chapter: {},
          by_scene: {},
        }),
      ),
    )
    openApp('/sources/5?view=people')
    expect(await screen.findByText('Missing birth date: Ella')).toBeInTheDocument()
    expect(screen.getByText('Ages 6–8')).toBeInTheDocument()
    expect(screen.getByText('No DOB')).toBeInTheDocument()
    expect(screen.getByText('Age 64')).toBeInTheDocument()
  })

  it('shows target-age multi-pose reference packs and triggers generation and slot regeneration', async () => {
    const posted: unknown[] = []
    const regenerated: string[] = []
    server.use(
      http.get('*/api/sources/:id/cast-reference-packs', () =>
        HttpResponse.json({
          running: true,
          people: [
            {
              identity_id: 1,
              name: 'Tom',
              missing_dob: false,
              target_ages: [6, 8],
              missing_ages: [8],
              packs: [
                {
                  id: 'pack_1',
                  identity_id: 1,
                  target_age: 6,
                  gender: null,
                  pinned: false,
                  slots: [
                    {
                      pose: 'front',
                      target_yaw: 0,
                      status: 'done',
                      image_url: '/api/people/1/reference-packs/pack_1/images/front',
                      detected_yaw: 0,
                      error: null,
                    },
                    { pose: 'left_30', target_yaw: -30, status: 'queued', image_url: null, detected_yaw: null, error: null },
                    { pose: 'custom_pose', target_yaw: 15, status: 'failed', image_url: null, detected_yaw: null, error: 'oops' },
                  ],
                },
              ],
            },
            { identity_id: 2, name: null, missing_dob: true, target_ages: [], missing_ages: [], packs: [] },
            { identity_id: 3, name: 'Grandma Rose', missing_dob: false, target_ages: [], missing_ages: [], packs: [] },
          ],
        }),
      ),
      http.post('*/api/sources/:id/cast-reference-packs', async ({ request }) => {
        posted.push(await request.json())
        return HttpResponse.json({ running: true, people: [] })
      }),
      http.post('*/api/people/:identityId/reference-packs/:packId/regenerate', async ({ request }) => {
        const body = (await request.json()) as { pose: string }
        regenerated.push(body.pose)
        if (body.pose === 'custom_pose') return HttpResponse.json({ detail: 'regen failed' }, { status: 500 })
        return HttpResponse.json({ id: 'pack_1', identity_id: 1, target_age: 6, gender: null, pinned: false, slots: [] })
      }),
    )
    const { user } = openApp('/sources/5?view=people')
    expect(await screen.findByText('Target-age reference photos')).toBeInTheDocument()
    expect(screen.getByAltText('Tom age 6 Front')).toBeInTheDocument()
    expect(screen.getByText('Failed')).toBeInTheDocument()
    expect(screen.getByText('custom_pose')).toBeInTheDocument()
    expect(screen.getByText('No DOB — add birth date in strata-models')).toBeInTheDocument()
    expect(screen.getByText('Set a capture date to compute target age')).toBeInTheDocument()
    expect(screen.getByText('Person 2')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Regenerate Tom Front' }))
    expect(regenerated).toEqual(['front'])
    await user.click(screen.getByRole('button', { name: 'Regenerate Tom custom_pose' }))
    expect(await screen.findByText(/regen failed|failed/i)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Generate age 8 (5 poses)' }))
    expect(posted[0]).toEqual({ identity_id: 1, target_age: 8 })
  })

  it('triggers generate all missing reference packs', async () => {
    const posted: unknown[] = []
    server.use(
      http.get('*/api/sources/:id/cast-reference-packs', () =>
        HttpResponse.json({
          running: false,
          people: [{ identity_id: 1, name: 'Tom', missing_dob: false, target_ages: [6], missing_ages: [6], packs: [] }],
        }),
      ),
      http.post('*/api/sources/:id/cast-reference-packs', async ({ request }) => {
        posted.push(await request.json())
        return HttpResponse.json({ running: true, people: [] })
      }),
    )
    const { user } = openApp('/sources/5?view=people')
    await user.click(await screen.findByRole('button', { name: 'Generate all missing (1)' }))
    expect(posted).toEqual([{}])
  })
})
