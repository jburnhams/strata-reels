import { Pause, Play, Video } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, format } from 'strata-react'
import { api } from '../api'
import {
  type ActiveAudioTrack,
  activeAudioTracksOf,
  type Doc,
  type DocShot,
  seconds,
  shotDomain,
  shotLane,
  videoEnabled,
  visibleVideoAt,
} from './timelineDoc'

/** Convert decibels to an HTMLMediaElement volume in `[0, 1]`. */
export const gainToVolume = (db: number): number => Math.min(1, Math.max(0, 10 ** (db / 20)))

/** URL of one audio track or stem for synchronized `<audio>` playback. */
export const trackAudioUrl = (t: ActiveAudioTrack, projectId?: number, part?: 'clean' | 'bleed'): string => {
  if (t.splitSig && part && projectId !== undefined) {
    const q = new URLSearchParams({ part, sig: t.splitSig })
    if (t.stem) q.set('stem', t.stem)
    return api.url(`/api/projects/${projectId}/timeline/subtracted/${encodeURIComponent(t.shotId)}?${q.toString()}`)
  }
  if (t.kind === 'stem' && t.stem) return api.url(`/api/sources/${t.sourceId}/stems/file/${encodeURIComponent(t.stem)}`)
  return api.url(`/api/sources/${t.sourceId}/audio`)
}

/** Sync a single HTMLMediaElement to `targetTime`, `shouldPlay`, `volume`, and `rate` without thrashing seeks within 0.15 s. */
export function syncElement(el: HTMLMediaElement | null | undefined, targetTime: number, shouldPlay: boolean, volume?: number, rate = 1) {
  if (!el) return
  if (volume !== undefined) el.volume = volume
  if (el.playbackRate !== rate) el.playbackRate = rate
  if (Math.abs(el.currentTime - targetTime) > 0.15) {
    el.currentTime = Math.max(0, targetTime)
  }
  if (shouldPlay) {
    if (el.paused)
      void Promise.resolve(el.play()).catch(err => {
        console.warn('TimelinePreview playback failed:', err)
      })
  } else if (!el.paused) {
    el.pause()
  }
}

export function TimelinePreview({
  doc,
  duration,
  nameOf,
  position,
  onPositionChange,
  activeVideoLane,
  onActiveVideoLaneChange,
  aspect,
  projectId,
  subtractAmount,
  gainOverrides,
}: {
  doc: Doc
  duration: number
  nameOf: (sourceId: number) => string
  position: number
  onPositionChange: (t: number) => void
  activeVideoLane: number | null
  onActiveVideoLaneChange: (lane: number | null) => void
  aspect?: number
  projectId?: number
  subtractAmount?: number
  gainOverrides?: Record<string, number>
}) {
  const [playing, setPlaying] = useState(false)
  const posRef = useRef(position)
  posRef.current = position
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const audioRefs = useRef(new Map<string, HTMLAudioElement>())
  const subAmt = subtractAmount ?? doc.subtract_audio?.amount ?? 0

  const videoLanes = useMemo(() => {
    const byLane = new Map<number, DocShot>()
    for (const s of doc.shots) {
      if (shotDomain(s) === 'video' && !byLane.has(shotLane(s))) byLane.set(shotLane(s), s)
    }
    return [...byLane.entries()].sort((a, b) => a[0] - b[0])
  }, [doc.shots])

  const audioTracks = useMemo(() => activeAudioTracksOf(doc, nameOf), [doc, nameOf])
  const activeShot = useMemo(() => visibleVideoAt(doc, position, activeVideoLane), [doc, position, activeVideoLane])
  const activeSrc = activeShot ? api.url(`/api/sources/${activeShot.source_id}/proxy`) : undefined

  const syncAll = useCallback(
    (t: number, isPlaying: boolean) => {
      const vid = visibleVideoAt(doc, t, activeVideoLane)
      if (vid) {
        const rate = vid.speed ?? 1
        const localT = seconds(vid.start) + (t - seconds(vid.at)) * rate
        syncElement(videoRef.current, localT, isPlaying, undefined, rate)
      } else {
        videoRef.current?.pause()
      }
      for (const tr of audioTracks) {
        const inRange = t >= tr.at && t < tr.at + tr.length
        const rate = tr.speed ?? 1
        const localT = tr.srcStart + (t - tr.at) * rate
        const gainDb = tr.kind === 'main' && gainOverrides?.[tr.shotId] !== undefined ? gainOverrides[tr.shotId]! : tr.gainDb
        const vol = gainToVolume(gainDb)
        if (tr.splitSig && projectId !== undefined) {
          const cleanEl = audioRefs.current.get(`${tr.id}:clean`)
          const bleedEl = audioRefs.current.get(`${tr.id}:bleed`)
          syncElement(cleanEl, inRange ? localT : tr.srcStart, isPlaying && inRange, vol, 1)
          syncElement(bleedEl, inRange ? localT : tr.srcStart, isPlaying && inRange, vol * Math.max(0, 1 - subAmt), 1)
          if (cleanEl && bleedEl && isPlaying && inRange && Math.abs(bleedEl.currentTime - cleanEl.currentTime) > 0.02) {
            bleedEl.currentTime = cleanEl.currentTime
          }
        } else {
          const el = audioRefs.current.get(tr.id)
          syncElement(el, inRange ? localT : tr.srcStart, isPlaying && inRange, vol, rate)
        }
      }
    },
    [doc, activeVideoLane, audioTracks, projectId, subAmt, gainOverrides],
  )

  useEffect(() => {
    syncAll(position, playing)
  }, [position, playing, syncAll, activeSrc])

  useEffect(() => {
    if (!playing) return
    let raf = 0
    let last = performance.now()
    const tick = (now: number) => {
      const dt = (now - last) / 1000
      last = now
      const next = posRef.current + dt
      if (duration > 0 && next >= duration) {
        posRef.current = duration
        onPositionChange(duration)
        setPlaying(false)
        syncAll(duration, false)
        return
      }
      posRef.current = next
      onPositionChange(next)
      syncAll(next, true)
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [playing, duration, onPositionChange, syncAll])

  const safeDuration = Math.max(duration, 0.1)
  return (
    <div className="grid w-full max-w-2xl gap-3">
      <div
        className="relative flex items-center justify-center overflow-hidden rounded-panel border border-border bg-black"
        style={{ aspectRatio: String(aspect ?? 16 / 9) }}
      >
        {activeSrc ? (
          <video ref={videoRef} src={activeSrc} muted playsInline preload="auto" className="h-full w-full object-contain" />
        ) : (
          <p className="type-body-sm text-muted-foreground">No video enabled at {format.runningTime(position)}</p>
        )}
        {activeShot && (
          <span className="pointer-events-none absolute top-2 left-2 rounded-control bg-black/70 px-2 py-0.5 text-xs text-white">
            Video {shotLane(activeShot) + 1}: {nameOf(activeShot.source_id)}
          </span>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Button
          size="sm"
          variant="outline"
          onPress={() => {
            if (!playing && duration > 0 && posRef.current >= duration) {
              posRef.current = 0
              onPositionChange(0)
            }
            setPlaying(p => !p)
          }}
          aria-label={playing ? 'Pause preview' : 'Play preview'}
        >
          {playing ? <Pause className="size-3.5" aria-hidden="true" /> : <Play className="size-3.5" aria-hidden="true" />}
          {playing ? 'Pause' : 'Play'}
        </Button>
        <input
          type="range"
          aria-label="Preview timeline position"
          min={0}
          max={safeDuration}
          step={0.05}
          value={Math.min(position, safeDuration)}
          onChange={e => onPositionChange(Number(e.target.value))}
          className="min-w-0 flex-1 accent-accent"
        />
        <span className="type-caption tabular-nums text-muted-foreground">
          {format.runningTime(position)} / {format.runningTime(duration)}
        </span>
      </div>

      {videoLanes.length > 1 && (
        <fieldset className="flex flex-wrap items-center gap-1.5 border-0 p-0">
          <legend className="sr-only">Show video</legend>
          <span className="type-caption mr-1 flex items-center gap-1 text-muted-foreground">
            <Video className="size-3.5" aria-hidden="true" />
            Show video:
          </span>
          {videoLanes.map(([lane, shot]) => {
            const isShown = activeShot !== null && shotLane(activeShot) === lane
            const enabled = doc.shots.some(s => shotDomain(s) === 'video' && shotLane(s) === lane && videoEnabled(s))
            return (
              <Button
                key={lane}
                size="sm"
                variant={isShown ? 'default' : 'outline'}
                disabled={!enabled}
                onPress={() => onActiveVideoLaneChange(lane)}
              >
                {nameOf(shot.source_id)}
              </Button>
            )
          })}
        </fieldset>
      )}

      <p className="type-caption text-muted-foreground">
        {(() => {
          const labels = [...new Set(audioTracks.map(t => t.label))]
          const subPct = subAmt > 0 ? Math.round(subAmt * 100) : 0
          return (
            <>
              Audio mix ({labels.length}): {labels.length > 0 ? labels.join(', ') : 'Muted (enable an audio track or stem below)'}
              {subPct > 0 ? ` · -${subPct}% backing` : ''}
            </>
          )
        })()}
      </p>

      <div className="hidden" aria-hidden="true">
        {audioTracks.flatMap(tr =>
          tr.splitSig && projectId !== undefined
            ? (['clean', 'bleed'] as const).map(part => {
                const refKey = `${tr.id}:${part}`
                return (
                  <audio
                    key={`${refKey}:${tr.splitSig}`}
                    src={trackAudioUrl(tr, projectId, part)}
                    preload="auto"
                    ref={el => {
                      if (el) audioRefs.current.set(refKey, el)
                      else audioRefs.current.delete(refKey)
                    }}
                  >
                    <track kind="captions" />
                  </audio>
                )
              })
            : [
                <audio
                  key={tr.id}
                  src={trackAudioUrl(tr, projectId)}
                  preload="auto"
                  ref={el => {
                    if (el) audioRefs.current.set(tr.id, el)
                    else audioRefs.current.delete(tr.id)
                  }}
                >
                  <track kind="captions" />
                </audio>,
              ],
        )}
      </div>
    </div>
  )
}
