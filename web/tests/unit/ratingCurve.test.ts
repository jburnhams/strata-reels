import { describe, expect, it } from 'vitest'
import { buildRatingSegments, cutsOf, ratingAt } from '../../src/screens/ratingCurve'

describe('ratingCurve', () => {
  it('extracts sorted cuts from scenes and falls back to full duration when none exist', () => {
    expect(
      cutsOf(
        [
          {
            cuts: [
              { start: 30, end: 60 },
              { start: 0, end: 0 }, // zero-length ignored
            ],
          },
          { cuts: [{ start: 0, end: 30 }] },
        ],
        60,
      ),
    ).toEqual([
      { start: 0, end: 30 },
      { start: 30, end: 60 },
    ])
    expect(cutsOf([], 45)).toEqual([{ start: 0, end: 45 }])
    expect(cutsOf([], 0)).toEqual([])
    expect(cutsOf([], null)).toEqual([])

    // Discontiguous cuts (black-shot gaps before, between, and after scenes) are tiled into their own cut ranges
    const gapped = cutsOf(
      [
        {
          cuts: [
            { start: 5, end: 30 },
            { start: 10, end: 25 }, // contained overlap ignored
          ],
        },
        { cuts: [{ start: 40, end: 70 }] },
      ],
      80,
    )
    expect(gapped).toEqual([
      { start: 0, end: 5 },
      { start: 5, end: 30 },
      { start: 30, end: 40 },
      { start: 40, end: 70 },
      { start: 70, end: 80 },
    ])
    // A rating recorded inside a black-shot gap [30, 40) renders in that gap cut without bleeding into [5, 30) or [40, 70)
    const gapPts = [
      { id: 1, at: 15, rating: 2 },
      { id: 2, at: 35, rating: 5 },
    ]
    expect(ratingAt(30, gapPts, gapped)).toBe(5)
    expect(ratingAt(35, gapPts, gapped)).toBe(5)
    expect(ratingAt(29.9, gapPts, gapped)).toBe(2)
    expect(ratingAt(45, gapPts, gapped)).toBeNull()
  })

  it('builds flat-and-interpolated segments strictly within cuts without bleeding across cuts', () => {
    const cuts = [
      { start: 0, end: 30 },
      { start: 30, end: 50 }, // unrated cut -> omitted
      { start: 50, end: 80 },
    ]
    const points = [
      { id: 2, at: 20, rating: 4 },
      { id: 1, at: 10, rating: 2 },
      { id: 3, at: 50, rating: 5 }, // right on cut start
      { id: 4, at: 80, rating: 1 }, // right on final cut end
    ]
    const segments = buildRatingSegments(points, cuts)
    expect(segments).toEqual([
      {
        cutStart: 0,
        cutEnd: 30,
        points: [
          { at: 0, rating: 2 },
          { at: 10, rating: 2 },
          { at: 20, rating: 4 },
          { at: 30, rating: 4 },
        ],
      },
      {
        cutStart: 50,
        cutEnd: 80,
        points: [
          { at: 50, rating: 5 },
          { at: 80, rating: 1 },
        ],
      },
    ])
  })

  it('evaluates ratingAt with flat ends, linear interpolation between nearest two points, and null in unrated cuts', () => {
    const cuts = [
      { start: 0, end: 30 },
      { start: 30, end: 50 },
      { start: 50, end: 80 },
    ]
    const points = [
      { id: 1, at: 10, rating: 2 },
      { id: 2, at: 20, rating: 4 },
      { id: 3, at: 60, rating: 3 },
      { id: 4, at: 60, rating: 5 }, // duplicate timestamp in cut 3
      { id: 5, at: 70, rating: 1 },
    ]

    // Out of bounds
    expect(ratingAt(-5, points, cuts)).toBeNull()
    expect(ratingAt(99, points, cuts)).toBeNull()

    // Cut 1: flat before first, interpolated between 10..20, flat after last up to cut boundary
    expect(ratingAt(0, points, cuts)).toBe(2)
    expect(ratingAt(15, points, cuts)).toBe(3)
    expect(ratingAt(25, points, cuts)).toBe(4)

    // Cut 2: unrated -> null (no bleed from cut 1 or cut 3)
    expect(ratingAt(30, points, cuts)).toBeNull()
    expect(ratingAt(40, points, cuts)).toBeNull()

    // Cut 3: duplicate timestamps & inclusive final cut end
    expect(ratingAt(55, points, cuts)).toBe(3)
    expect(ratingAt(60, points, cuts)).toBe(3)
    expect(ratingAt(65, points, cuts)).toBe(3) // midpoint between (60,5) and (70,1)
    expect(ratingAt(80, points, cuts)).toBe(1)

    // Duplicate timestamp interior tie-break
    const dup = [
      { id: 1, at: 5, rating: 1 },
      { id: 2, at: 10, rating: 2 },
      { id: 3, at: 10, rating: 4 },
      { id: 4, at: 20, rating: 5 },
    ]
    expect(ratingAt(10, dup, [{ start: 0, end: 30 }])).toBe(2)
  })
})
