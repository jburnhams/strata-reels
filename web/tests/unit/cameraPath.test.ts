import { describe, expect, it } from 'vitest'
import {
  boxOf,
  easeValue,
  newTime,
  OUTPUT_ASPECT,
  readWaypoints,
  retime,
  sampleBox,
  slowPush,
  waypointOf,
} from '../../src/screens/cameraPath'

const SRC = [4000, 3000] as const // a 4:3 photo: the 16:9 window at zoom 1 is as wide as the photo

describe('camera path geometry', () => {
  it('zoom 1 is the largest window of the output shape that fits', () => {
    const b = boxOf({ t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' }, SRC)
    expect(b.w).toBeCloseTo(4000)
    expect(b.h).toBeCloseTo(4000 / OUTPUT_ASPECT)
    expect(b.x).toBeCloseTo(0)
    expect(b.y).toBeCloseTo((3000 - b.h) / 2)
  })
  it('zoom 2 is half the width, and a window never leaves the frame', () => {
    const b = boxOf({ t: 0, cx: 1, cy: 0, zoom: 2, ease: 'inout' }, SRC)
    expect(b.w).toBeCloseTo(2000)
    expect(b.x + b.w).toBeCloseTo(4000)
    expect(b.y).toBeCloseTo(0)
  })
  it('a picture wider than the output is limited by its height', () => {
    const b = boxOf({ t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' }, [4000, 1000])
    expect(b.h).toBeCloseTo(1000)
    expect(b.w).toBeCloseTo(1000 * OUTPUT_ASPECT)
  })
  it('a window drawn on the picture reads back as the waypoint it came from', () => {
    const w = { t: 0.4, cx: 0.3, cy: 0.6, zoom: 3, ease: 'out' }
    const back = waypointOf(boxOf(w, SRC), w, SRC)
    expect(back.cx).toBeCloseTo(0.3)
    expect(back.cy).toBeCloseTo(0.6)
    expect(back.zoom).toBeCloseTo(3)
    expect(back.t).toBe(0.4)
    expect(back.ease).toBe('out')
  })
  it('zoom is held to what the server allows', () => {
    expect(waypointOf({ x: 0, y: 0, w: 10, h: 5 }, { t: 0, ease: 'inout' }, SRC).zoom).toBe(8)
    expect(waypointOf({ x: 0, y: 0, w: 9000, h: 5000 }, { t: 0, ease: 'inout' }, SRC).zoom).toBe(1)
  })
})

describe('camera path list', () => {
  it('reads params leniently and in time order', () => {
    const p = readWaypoints([{ t: 2, zoom: 99, ease: 'wobble' }, { t: 0.5 }, 'x', null])
    expect(p.map(w => w.t)).toEqual([0.5, 1])
    expect(p[1]).toMatchObject({ zoom: 8, ease: 'inout', cx: 0.5 })
    expect(readWaypoints(undefined)).toEqual([])
  })
  it('puts a new waypoint where there is room', () => {
    expect(newTime([])).toBe(0)
    expect(newTime([{ t: 0, cx: 0, cy: 0, zoom: 1, ease: 'inout' }])).toBe(0.5)
    expect(newTime(slowPush())).toBe(0.5)
    expect(newTime([{ t: 1, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' }])).toBe(0.5)
  })
  it('retiming keeps the order', () => {
    const p = retime(slowPush(), 0, 0.8)
    expect(p.map(w => w.t)).toEqual([0.8, 1])
  })
  it('retiming never lands on a neighbour', () => {
    const p = retime(slowPush(), 0, 1)
    expect(new Set(p.map(w => w.t)).size).toBe(2)
    const q = retime(slowPush(), 1, 0)
    const crowded = Array.from({ length: 251 }, (_, n) => ({ t: n * 0.004, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' as const }))
    const r = retime(crowded, 125, 1)
    expect(Math.min(...r.map(w => w.t))).toBeGreaterThanOrEqual(0)
    expect(Math.max(...r.map(w => w.t))).toBeLessThanOrEqual(1)
    expect(new Set(q.map(w => w.t)).size).toBe(2)
  })
  it('puts a new waypoint in the widest gap, never on a duplicate pair', () => {
    const at = (t: number) => ({ t, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' as const })
    expect(newTime([at(0), at(0.2), at(1)])).toBe(0.6)
    expect(newTime([at(0), at(1), at(1)])).toBe(0.5)
  })
  it('evaluates eases and samples paths of 1, 2 or more waypoints at a chosen output aspect', () => {
    expect(easeValue(0.5, 'linear')).toBe(0.5)
    expect(easeValue(0.5, 'in')).toBe(0.25)
    expect(easeValue(0.5, 'out')).toBe(0.75)
    expect(easeValue(0.5, 'hold')).toBe(0)
    expect(easeValue(1, 'hold')).toBe(1)
    expect(easeValue(0.5, 'inout')).toBe(0.5)
    expect(easeValue(0.25, 'inout')).toBeCloseTo(0.15625) // smoothstep matching strata-python 0.7.1

    const three = [
      { t: 0, cx: 0.2, cy: 0.5, zoom: 1, ease: 'linear' },
      { t: 0.5, cx: 0.5, cy: 0.5, zoom: 2, ease: 'linear' },
      { t: 1, cx: 0.8, cy: 0.5, zoom: 4, ease: 'linear' },
    ]
    const b0 = sampleBox(three, 0, [1000, 1000], 4 / 3)
    const bMid = sampleBox(three, 0.5, [1000, 1000], 4 / 3)
    const b34 = sampleBox(three, 0.75, [1000, 1000], 4 / 3)
    const b1 = sampleBox(three, 1, [1000, 1000], 4 / 3)
    expect(b0.w / b0.h).toBeCloseTo(4 / 3)
    expect(bMid.w).toBeCloseTo(b0.w / 2)
    // Log-space zoom midpoint between 2 and 4 is sqrt(8) ~= 2.8284, not linear 3.0
    expect(b34.w).toBeCloseTo(b0.w / Math.sqrt(8))
    expect(b1.w).toBeCloseTo(b0.w / 4)
    expect(sampleBox([three[0]!], 0.5, [1000, 1000], 4 / 3)).toEqual(b0)

    // Smooth (monotone PCHIP) interpolation for 2-point and 3-point paths (including non-monotone interior)
    const two = [
      { t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' },
      { t: 1, cx: 0.5, cy: 0.5, zoom: 4, ease: 'inout' },
    ]
    const s2 = sampleBox(two, 0.25, [1000, 1000], 4 / 3, 'smooth')
    expect(s2.w).toBeCloseTo(b0.w / Math.sqrt(2)) // smooth 2-point is log-linear: 4^0.25 = sqrt(2)
    const nonMono = [
      { t: 0, cx: 0.2, cy: 0.3, zoom: 1, ease: 'inout' },
      { t: 0.5, cx: 0.8, cy: 0.7, zoom: 3, ease: 'inout' },
      { t: 1, cx: 0.3, cy: 0.4, zoom: 1.5, ease: 'inout' },
    ]
    const s3 = sampleBox(nonMono, 0.25, [1000, 1000], 4 / 3, 'smooth')
    expect(s3.w / s3.h).toBeCloseTo(4 / 3)
    const s3b = sampleBox(three, 0.25, [1000, 1000], 4 / 3, 'smooth')
    expect(s3b.w).toBeLessThan(b0.w)
    expect(s3b.w).toBeGreaterThan(bMid.w)
    // Steep end slopes trigger both PCHIP monotonicity clamps (sign flip and 3*d0 cap)
    const steep = [
      { t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' },
      { t: 0.5, cx: 0.52, cy: 0.5, zoom: 1.05, ease: 'inout' },
      { t: 1, cx: 0.95, cy: 0.5, zoom: 8, ease: 'inout' },
    ]
    const sSteep = sampleBox(steep, 0.25, [1000, 1000], 4 / 3, 'smooth')
    expect(sSteep.w).toBeLessThanOrEqual(b0.w)
    const revSteep = [
      { t: 0, cx: 0.5, cy: 0.5, zoom: 1.2, ease: 'inout' },
      { t: 0.5, cx: 0.4, cy: 0.5, zoom: 1, ease: 'inout' },
      { t: 1, cx: 0.9, cy: 0.5, zoom: 7, ease: 'inout' },
    ]
    expect(sampleBox(revSteep, 0.25, [1000, 1000], 4 / 3, 'smooth').w).toBeGreaterThan(0)
  })
})
