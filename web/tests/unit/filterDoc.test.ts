import { describe, expect, it } from 'vitest'
import { freeLane } from '../../src/screens/FilterPanel'
import {
  changedParams,
  type DocFilter,
  filterEditOfChange,
  filterItems,
  filterOfItem,
  isFilterItem,
  lanesWithFilters,
  readFilters,
  type Setting,
  validateFilterChange,
  valuesOf,
} from '../../src/screens/filterDoc'

const f = (id: string, over: Partial<DocFilter> = {}): DocFilter => ({
  id,
  kind: 'vhs',
  domain: 'picture',
  lane: 0,
  at: '2',
  length: '4',
  params: {},
  seed: 0,
  label: '',
  attach: null,
  link: [],
  ...over,
})
const setting = (name: string, def: unknown): Setting => ({
  name,
  label: name,
  kind: 'float',
  default: def,
  min: 0,
  max: 1,
  step: null,
  unit: '',
  choices: [],
  help: '',
  group: '',
})

describe('filter items on the Timeline', () => {
  it('names a filter bar so it is never read as a stem of a shot', () => {
    const [item] = filterItems([f('f3')])
    expect(item?.id).toBe('fx:f3')
    expect(isFilterItem('fx:f3') && !isFilterItem('s1:speech')).toBe(true)
    expect(filterOfItem('fx:f3')).toBe('f3')
  })

  it('draws only the lanes that hold a filter: picture above the video, last applied on top, sound below', () => {
    const base = [{ id: 'video', label: 'Video' }]
    const lanes = lanesWithFilters(base, [f('a', { lane: 0 }), f('b', { lane: 2 }), f('c', { domain: 'audio', lane: 1 })])
    expect(lanes.map(l => l.id)).toEqual(['fx-p:2', 'fx-p:0', 'video', 'fx-a:1'])
    expect(lanesWithFilters(base, [])).toEqual(base)
  })

  it('says how many items a filter is linked to', () => {
    expect(filterItems([f('a', { link: ['b', 'c'] })])[0]?.label).toBe('vhs (+2 linked)')
    expect(filterItems([f('a', { label: 'Glitch' })])[0]?.label).toBe('Glitch')
  })

  it('fills out a filter saved before links, domains and settings existed, as the server does', () => {
    const [old, old2] = readFilters({
      filters: [
        { id: 'a', kind: 'vhs', at: '1', length: '2' },
        { id: 'b', kind: 'hiss', at: '3', length: '1' },
      ],
    })
    expect(old).toMatchObject({ domain: 'picture', lane: 0, params: {}, seed: 0, label: '', attach: null, link: [] })
    expect(old2?.domain).toBe('audio')
    expect(filterItems([old as DocFilter])[0]?.label).toBe('vhs')
  })

  it('reads filters in time order and tolerates a document with none', () => {
    expect(readFilters({})).toEqual([])
    expect(readFilters({ filters: [f('b', { at: '5' }), f('a', { at: '1' })] }).map(x => x.id)).toEqual(['a', 'b'])
  })
})

describe('a drag of a filter bar', () => {
  it('is a move when the length is kept, with the lane only when it changed', () => {
    expect(filterEditOfChange(f('a'), { start: 5, length: 4, lane: 'fx-p:0' })).toEqual({ op: 'filter_move', filter: 'a', at: '5' })
    expect(filterEditOfChange(f('a'), { start: 2, length: 4, lane: 'fx-p:3' })).toEqual({
      op: 'filter_move',
      filter: 'a',
      at: '2',
      lane: 3,
    })
  })

  it('is a tail trim when the start is kept and a head trim otherwise', () => {
    expect(filterEditOfChange(f('a'), { start: 2, length: 6, lane: 'fx-p:0' })).toEqual({ op: 'filter_trim', filter: 'a', length: '6' })
    expect(filterEditOfChange(f('a'), { start: 1, length: 5, lane: 'fx-p:0' })).toEqual({ op: 'filter_trim', filter: 'a', at: '1' })
  })

  it('may not cross from the picture filters to the sound ones', () => {
    expect(validateFilterChange(f('a'), { start: 1, length: 1, lane: 'fx-p:1' })).toBeNull()
    expect(validateFilterChange(f('a'), { start: 1, length: 1, lane: 'fx-a:0' })).toMatch(/picture filter stays/)
    expect(validateFilterChange(f('a', { domain: 'audio' }), { start: 1, length: 1, lane: 'video' })).toMatch(/sound filter stays/)
  })
})

describe('settings', () => {
  const settings = [setting('wear', 0.5), setting('judder', 0)]
  it('shows the defaults under what was set', () => {
    expect(valuesOf(settings, { wear: 0.8 })).toEqual({ wear: 0.8, judder: 0 })
  })
  it('keeps only what differs from a default, so a new default reaches a filter never changed', () => {
    expect(changedParams(settings, { wear: 0.5, judder: 0.3 })).toEqual({ judder: 0.3 })
  })
})

describe('where a new filter goes', () => {
  it('takes the lowest lane of its domain that is free over its stretch', () => {
    const busy = [f('a', { lane: 0 }), f('b', { lane: 1 }), f('c', { lane: 2, at: '20' }), f('d', { domain: 'audio', lane: 0 })]
    expect(freeLane(busy, 'picture', 3, 2)).toBe(2)
    expect(freeLane(busy, 'picture', 10, 2)).toBe(0)
    expect(freeLane(busy, 'audio', 3, 2)).toBe(1)
    // a preset's sound takes consecutive lanes: lane 0 is free but lane 1 is not, so the run starts above
    const hiss = [f('h', { domain: 'audio', lane: 1 })]
    expect(freeLane(hiss, 'audio', 3, 2)).toBe(0)
    expect(freeLane(hiss, 'audio', 3, 2, 2)).toBe(2)
  })
})
