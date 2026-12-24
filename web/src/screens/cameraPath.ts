// The camera's path as the editor draws it: waypoints (strata-python `effects.camera.Waypoint`: `t` a share of the item, `cx`, `cy` the window's
// centre as fractions of the source, `zoom` 1 for the largest window of the output's shape, `ease` into it from the one before) turned into the
// rectangles a person drags on the picture, and back. The rule for the window is the server's (`camera.windows`): the biggest window of the
// output's shape that fits the source is zoom 1, a window of zoom z is 1/z of its width, and a window never leaves the frame. Doing the same
// arithmetic here is what makes a rectangle drawn on the picture the window that is rendered.

export type Waypoint = { t: number; cx: number; cy: number; zoom: number; ease: string }
export type Box = { x: number; y: number; w: number; h: number }

/** The output's shape when none is known: the render's own (16:9). */
export const OUTPUT_ASPECT = 16 / 9
export const EASES = ['inout', 'in', 'out', 'linear', 'hold'] as const
/** The zoom the server allows (`camera.MAX_ZOOM`). */
export const MAX_ZOOM = 8

const clamp = (v: number, lo: number, hi: number): number => Math.min(Math.max(v, lo), hi)

/** The waypoints in a filter's params, read leniently (a value the server would refuse is mended here, never thrown at). */
export function readWaypoints(value: unknown): Waypoint[] {
  if (!Array.isArray(value)) return []
  const num = (v: unknown, d: number): number => (typeof v === 'number' && Number.isFinite(v) ? v : d)
  return value
    .filter((w): w is Record<string, unknown> => typeof w === 'object' && w !== null)
    .map(w => ({
      t: clamp(num(w.t, 0), 0, 1),
      cx: clamp(num(w.cx, 0.5), 0, 1),
      cy: clamp(num(w.cy, 0.5), 0, 1),
      zoom: clamp(num(w.zoom, 1), 1, MAX_ZOOM),
      ease: typeof w.ease === 'string' && (EASES as readonly string[]).includes(w.ease) ? w.ease : 'inout',
    }))
    .sort((a, b) => a.t - b.t)
}

/** The width of the zoom-1 window of the output's shape, in the source's pixels. */
const baseWidth = (src: readonly [number, number], aspect: number): number => Math.min(src[0], src[1] * aspect)

/** The window a waypoint is, in source pixels, kept inside the frame as the server keeps it. */
export function boxOf(w: Waypoint, src: readonly [number, number], aspect = OUTPUT_ASPECT): Box {
  const [sw, sh] = src
  // zoom 1 is the largest window that fits, so a window of zoom 1 or more always does (a zoom below 1 is held at 1, as the server does).
  const bw = baseWidth(src, aspect) / Math.max(w.zoom, 1)
  const bh = bw / aspect
  return { x: clamp(w.cx * sw - bw / 2, 0, sw - bw), y: clamp(w.cy * sh - bh / 2, 0, sh - bh), w: bw, h: bh }
}

/** The waypoint a window drawn on the picture stands for (its centre, and how much of the frame it is). */
export function waypointOf(box: Box, base: Pick<Waypoint, 't' | 'ease'>, src: readonly [number, number], aspect = OUTPUT_ASPECT): Waypoint {
  const [sw, sh] = src
  return {
    t: base.t,
    ease: base.ease,
    cx: clamp((box.x + box.w / 2) / sw, 0, 1),
    cy: clamp((box.y + box.h / 2) / sh, 0, 1),
    zoom: clamp(baseWidth(src, aspect) / Math.max(box.w, 1e-6), 1, MAX_ZOOM),
  }
}

/** Where a waypoint added by drawing goes in time: halfway through the widest gap between the existing times (and the ends 0 and 1),
 *  so it lands on top of another only when there is no room at all. */
export function newTime(path: readonly Waypoint[]): number {
  if (path.length === 0) return 0
  const ts = [0, ...path.map(w => w.t), 1].sort((x, y) => x - y)
  let best = 0
  for (let i = 1; i < ts.length; i++) if (ts[i] - ts[i - 1] > ts[best + 1] - ts[best]) best = i - 1
  return (ts[best] + ts[best + 1]) / 2
}

/** The path with one waypoint's time changed, kept in order and kept off its neighbours' times (so no two points share a time). */
export const retime = (path: readonly Waypoint[], i: number, t: number): Waypoint[] => {
  const others = path.filter((_, k) => k !== i).map(w => w.t)
  const free = (v: number) => v >= 0 && v <= 1 && !others.some(o => Math.abs(o - v) < 0.0025)
  const want = clamp(t, 0, 1)
  // the nearest free time to the one asked for, searched outward both ways so it never leaves [0, 1]
  let at = want
  for (let k = 0; k <= 200 && !free(at); k++) at = [want + k * 0.005, want - k * 0.005].find(free) ?? at
  return path.map((w, k) => (k === i ? { ...w, t: at } : w)).sort((x, y) => x.t - y.t)
}

/** A slow push in: the whole frame, then a window a quarter smaller on its centre. Where someone starts who has drawn nothing yet. */
export const slowPush = (): Waypoint[] => [
  { t: 0, cx: 0.5, cy: 0.5, zoom: 1, ease: 'inout' },
  { t: 1, cx: 0.5, cy: 0.5, zoom: 1.33, ease: 'inout' },
]

/** Easing curve matching strata-python's camera effect (`inout` smoothstep, `in`, `out`, `linear`, `hold`). */
export function easeValue(u: number, ease: string): number {
  const x = clamp(u, 0, 1)
  if (ease === 'linear') return x
  if (ease === 'in') return x * x
  if (ease === 'out') return 1 - (1 - x) * (1 - x)
  if (ease === 'hold') return x < 1 ? 0 : 1
  return x * x * (3 - 2 * x) // inout: smoothstep, matching strata-python effects/camera.py
}

/** Fritsch-Carlson monotone cubic (PCHIP) evaluation, matching strata-python's `effects.camera._pchip`. */
function pchip(ts: readonly number[], ys: readonly number[], at: number, seg: number): number {
  const n = ts.length
  const h = (i: number) => Math.max((ts[i + 1] as number) - (ts[i] as number), 1e-6)
  const d = Array.from({ length: n - 1 }, (_, i) => ((ys[i + 1] as number) - (ys[i] as number)) / h(i))
  const m = new Array<number>(n).fill(0)
  if (n === 2) {
    m[0] = d[0] as number
    m[1] = d[0] as number
  } else {
    const endSlope = (h0: number, h1: number, d0: number, d1: number): number => {
      const s = ((2 * h0 + h1) * d0 - h0 * d1) / (h0 + h1)
      if (Math.sign(s) !== Math.sign(d0)) return 0
      return Math.sign(d0) !== Math.sign(d1) && Math.abs(s) > Math.abs(3 * d0) ? 3 * d0 : s
    }
    m[0] = endSlope(h(0), h(1), d[0] as number, d[1] as number)
    m[n - 1] = endSlope(h(n - 2), h(n - 3), d[n - 2] as number, d[n - 3] as number)
    for (let i = 1; i < n - 1; i += 1) {
      const d0 = d[i - 1] as number
      const d1 = d[i] as number
      if (d0 * d1 > 0) {
        const w1 = 2 * h(i) + h(i - 1)
        const w2 = h(i) + 2 * h(i - 1)
        m[i] = (w1 + w2) / (w1 / d0 + w2 / d1)
      }
    }
  }
  const hi = h(seg)
  const u = clamp((at - (ts[seg] as number)) / hi, 0, 1)
  const u2 = u * u
  const u3 = u2 * u
  return (
    (2 * u3 - 3 * u2 + 1) * (ys[seg] as number) +
    (u3 - 2 * u2 + u) * hi * (m[seg] as number) +
    (-2 * u3 + 3 * u2) * (ys[seg + 1] as number) +
    (u3 - u2) * hi * (m[seg + 1] as number)
  )
}

/** Sample the camera window at normalized time `t` (0..1) along a path of any length (>= 1), with log-space zoom interpolation. */
export function sampleBox(
  path: readonly Waypoint[],
  t: number,
  src: readonly [number, number],
  aspect = OUTPUT_ASPECT,
  interpolation = 'eased',
): Box {
  const at = clamp(t, 0, 1)
  const first = path[0] as Waypoint
  const last = path[path.length - 1] as Waypoint
  if (path.length === 1 || at <= first.t) return boxOf(first, src, aspect)
  if (at >= last.t) return boxOf(last, src, aspect)
  let seg = 0
  while (seg < path.length - 2 && (path[seg + 1] as Waypoint).t < at) seg += 1
  if (interpolation === 'smooth') {
    const ts = path.map(w => w.t)
    const cx = pchip(
      ts,
      path.map(w => w.cx),
      at,
      seg,
    )
    const cy = pchip(
      ts,
      path.map(w => w.cy),
      at,
      seg,
    )
    const zoom = Math.exp(
      pchip(
        ts,
        path.map(w => Math.log(Math.max(w.zoom, 1))),
        at,
        seg,
      ),
    )
    return boxOf({ t: at, cx, cy, zoom, ease: 'inout' }, src, aspect)
  }
  const a = path[seg] as Waypoint
  const b = path[seg + 1] as Waypoint
  const span = Math.max(b.t - a.t, 1e-6)
  const u = easeValue((at - a.t) / span, b.ease)
  const zoom = Math.exp(Math.log(Math.max(a.zoom, 1)) + u * (Math.log(Math.max(b.zoom, 1)) - Math.log(Math.max(a.zoom, 1))))
  return boxOf({ t: at, cx: a.cx + (b.cx - a.cx) * u, cy: a.cy + (b.cy - a.cy) * u, zoom, ease: b.ease }, src, aspect)
}
