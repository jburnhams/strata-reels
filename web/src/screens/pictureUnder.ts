// A picture of the shot a filter sits over, for an editor that draws on it (the camera's windows): the shot is the one the filter
// is attached to, else the one playing where it starts; the picture is that tape's keyframe nearest the shot's first moment, with the
// tape's own size. Read through the tape's scenes (the same read the Tape screen makes, so it is already cached when one was opened).
import { useLoad } from 'strata-react'
import { api, keys } from '../api'
import type { DocFilter } from './filterDoc'
import { type DocShot, lengthOf, seconds } from './timelineDoc'

export type PictureUnder = { src: string; width: number; height: number }

/** The shot a filter is over: its attachment, else the shot playing at its start (null for a stretch with none). Pure. */
export function shotUnder(filter: DocFilter, shots: readonly DocShot[]): DocShot | null {
  if (filter.attach) return shots.find(s => s.id === filter.attach?.shot) ?? null
  const at = seconds(filter.at)
  return shots.find(s => seconds(s.at) <= at && at < seconds(s.at) + lengthOf(s)) ?? null
}

/** The keyframe nearest `time` among a tape's cuts that have one. Pure. */
export function nearestFrame(
  cuts: readonly { start: number; end: number; frame: { time: number; url: string } | null }[],
  time: number,
): string | null {
  let best: { d: number; url: string } | null = null
  for (const c of cuts) {
    if (!c.frame) continue
    const d =
      time >= c.start && time < c.end ? Math.abs(c.frame.time - time) : Math.min(Math.abs(c.start - time), Math.abs(c.end - time)) + 1e6
    if (best === null || d < best.d) best = { d, url: c.frame.url }
  }
  return best?.url ?? null
}

export function usePictureUnder(filter: DocFilter, shots: readonly DocShot[], enabled: boolean): PictureUnder | null {
  const shot = enabled ? shotUnder(filter, shots) : null
  const id = shot?.source_id ?? 0 // 0 is read by no one: the read below waits for a shot
  const scenes = useLoad({
    queryKey: keys.scenes(id),
    queryFn: () => api.get('/api/sources/{source_id}/scenes', { path: { source_id: id } }),
    enabled: shot !== null,
  })
  if (!shot || scenes.status !== 'ready') return null
  const video = scenes.data.source.video
  const url = nearestFrame(
    scenes.data.scenes.flatMap(s => s.cuts),
    seconds(shot.start),
  )
  if (!url || !video?.width || !video.height) return null
  return { src: api.url(url), width: video.width, height: video.height }
}
