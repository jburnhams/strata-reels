/** Pure geometry and interpolation for per-source 1-5 moment rating graphs.
 *
 * Within each cut (shot) `[cutStart, cutEnd]`:
 * - If no rating points fall in the cut, the cut has no line (ratings from other cuts never bleed across a cut).
 * - Before the first point in the cut: flat at the first point's rating.
 * - Between consecutive points in the cut: linear interpolation (distance-weighted average between nearest two points).
 * - After the last point in the cut: flat at the last point's rating.
 */

export type CutRange = { start: number; end: number }
export type RatingPoint = { id: number; at: number; rating: number }
export type RatingSegment = {
  cutStart: number
  cutEnd: number
  points: Array<{ at: number; rating: number }>
}

/** Extract sorted cut ranges from a tape's scenes, tiling `[0, duration]` contiguously (including black-shot gaps). */
export function cutsOf(
  scenes: readonly { cuts: readonly { start: number; end: number }[] }[],
  duration: number | null | undefined,
): CutRange[] {
  const dur = duration && duration > 0 ? duration : 0
  const raw: CutRange[] = []
  for (const scene of scenes) {
    for (const c of scene.cuts) {
      if (c.end > c.start) raw.push({ start: c.start, end: c.end })
    }
  }
  raw.sort((a, b) => a.start - b.start)
  if (raw.length === 0) return dur > 0 ? [{ start: 0, end: dur }] : []
  const tiled: CutRange[] = []
  let cursor = 0
  for (const c of raw) {
    if (c.start > cursor) tiled.push({ start: cursor, end: c.start })
    const start = Math.max(c.start, cursor)
    if (c.end > start) {
      tiled.push({ start, end: c.end })
      cursor = c.end
    }
  }
  if (dur > cursor) tiled.push({ start: cursor, end: dur })
  return tiled
}

function inCutRange(t: number, cut: CutRange, isLast: boolean): boolean {
  return t >= cut.start && (isLast ? t <= cut.end : t < cut.end)
}

/** Build one polyline segment per cut that contains at least one rating point. */
export function buildRatingSegments(points: readonly RatingPoint[], cuts: readonly CutRange[]): RatingSegment[] {
  const sorted = [...points].sort((a, b) => a.at - b.at || a.id - b.id)
  const segments: RatingSegment[] = []
  for (let i = 0; i < cuts.length; i++) {
    const cut = cuts[i]!
    const isLast = i === cuts.length - 1
    const inside = sorted.filter(p => inCutRange(p.at, cut, isLast))
    if (inside.length === 0) continue
    const first = inside[0]!
    const last = inside[inside.length - 1]!
    const line: Array<{ at: number; rating: number }> = []
    if (first.at > cut.start) line.push({ at: cut.start, rating: first.rating })
    for (const p of inside) line.push({ at: p.at, rating: p.rating })
    if (last.at < cut.end) line.push({ at: cut.end, rating: last.rating })
    segments.push({ cutStart: cut.start, cutEnd: cut.end, points: line })
  }
  return segments
}

/** Evaluate the rating at `time` strictly within the cut containing `time`, or `null` when that cut has no ratings. */
export function ratingAt(time: number, points: readonly RatingPoint[], cuts: readonly CutRange[]): number | null {
  const idx = cuts.findIndex((c, i) => inCutRange(time, c, i === cuts.length - 1))
  if (idx < 0) return null
  const cut = cuts[idx]!
  const isLast = idx === cuts.length - 1
  const inside = points.filter(p => inCutRange(p.at, cut, isLast)).sort((a, b) => a.at - b.at || a.id - b.id)
  if (inside.length === 0) return null
  const first = inside[0]!
  if (time <= first.at) return first.rating
  const last = inside[inside.length - 1]!
  if (time >= last.at) return last.rating
  for (let i = 0; i < inside.length - 1; i++) {
    const a = inside[i]!
    const b = inside[i + 1]!
    if (time >= a.at && time <= b.at) {
      return a.rating + ((b.rating - a.rating) * (time - a.at)) / (b.at - a.at)
    }
  }
  /* v8 ignore next */
  return last.rating
}
