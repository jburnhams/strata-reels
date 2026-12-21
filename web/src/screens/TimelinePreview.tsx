import { Pause, Play, Video } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, format } from 'strata-react'
import { api, type VisionMixPlan, type VisionSegment } from '../api'
import { ExportStillButton } from '../components/ExportStillButton'
import {
  type ActiveAudioTrack,
  activeAudioTracksOf,
  type Doc,
  type DocShot,
  normGainDb,
  postSubtractLufs,
  seconds,
  shotDomain,
  shotLane,
  TARGET_LUFS,
  videoEnabled,
  visibleVideoAt,
} from './timelineDoc'

/** Convert decibels to a linear gain factor (supports boosts > 1.0 via Web Audio GainNode). */
export const dbToLinear = (db: number): number => 10 ** (db / 20)

/** Convert decibels to an HTMLMediaElement volume in `[0, 1]` (fallback when Web Audio is unavailable). */
export const gainToVolume = (db: number): number => Math.min(1, Math.max(0, dbToLinear(db)))

type AudioTrackRefs = { single?: HTMLAudioElement; clean?: HTMLAudioElement; bleed?: HTMLAudioElement }

/** Route an HTMLAudioElement through a shared Web Audio `GainNode` so boosts above 0 dB work in real time. */
export function applyLinearGain(
  el: HTMLMediaElement | null | undefined,
  linearGain: number,
  ctxRef: React.MutableRefObject<AudioContext | null>,
  nodes: WeakMap<HTMLMediaElement, GainNode>,
): void {
  if (!el) return
  const safe = Math.max(0, linearGain)
  const existing = nodes.get(el)
  if (existing) {
    existing.gain.value = safe
    return
  }
  const AudioCtx = typeof AudioContext !== 'undefined' ? AudioContext : undefined
  if (AudioCtx) {
    try {
      const ctx = ctxRef.current ?? new AudioCtx()
      ctxRef.current = ctx
      const src = ctx.createMediaElementSource(el)
      const gain = ctx.createGain()
      gain.gain.value = safe
      src.connect(gain)
      gain.connect(ctx.destination)
      el.volume = 1
      nodes.set(el, gain)
      return
    } catch {
      // Fallback to native element volume if Web Audio cannot attach (e.g. jsdom or cross-origin restriction).
    }
  }
  el.volume = Math.min(1, safe)
}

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

/** Sync a single HTMLMediaElement to `targetTime`, `shouldPlay`, `volume`, and `rate` without thrashing seeks within 0.15 s during playback. */
export function syncElement(el: HTMLMediaElement | null | undefined, targetTime: number, shouldPlay: boolean, volume?: number, rate = 1) {
  if (!el || el.error) return
  if (volume !== undefined) el.volume = volume
  if (el.playbackRate !== rate) el.playbackRate = rate
  const threshold = shouldPlay ? 0.15 : 0.001
  if (!(shouldPlay && el.seeking) && Math.abs(el.currentTime - targetTime) > threshold) {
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

/** Find the active vision-mixer segment covering timeline time `t`. */
export const visionSegmentAt = (plan: VisionMixPlan | undefined, t: number): VisionSegment | undefined =>
  plan?.segments.find(s => t >= s.start && t < s.end)

const MASK_CLIP_PATHS: Record<string, string> = {
  diamond: 'polygon(50% 2%, 98% 50%, 50% 98%, 2% 50%)',
  hex: 'polygon(25% 4%, 75% 4%, 98% 50%, 75% 96%, 25% 96%, 2% 50%)',
  diag_tl: 'polygon(0 0, 96.8% 0, 64.5% 100%, 0 100%)',
  diag_br: 'polygon(35.5% 0, 100% 0, 100% 100%, 3.2% 100%)',
  diag_bl: 'polygon(0 0, 64.5% 0, 96.8% 100%, 0 100%)',
  diag_tr: 'polygon(3.2% 0, 100% 0, 100% 100%, 35.5% 100%)',
  bezier_l: 'polygon(0 0, 93.5% 0, 81% 25%, 80.6% 50%, 80% 75%, 67.7% 100%, 0 100%)',
  bezier_r: 'polygon(32.3% 0, 100% 0, 100% 100%, 6.5% 100%, 19% 75%, 19.4% 50%, 20% 25%)',
  wave_l: 'polygon(0 0, 74.2% 0, 86.5% 25%, 90.2% 50%, 86.5% 75%, 74.2% 100%, 0 100%)',
  wave_r: 'polygon(12.9% 0, 100% 0, 100% 100%, 12.9% 100%, 25.2% 75%, 28.9% 50%, 25.2% 25%)',
  tri_l: 'polygon(0 0, 37% 0, 29% 100%, 0 100%)',
  tri_c: 'polygon(37% 0, 71% 0, 63% 100%, 29% 100%)',
  tri_r: 'polygon(71% 0, 100% 0, 100% 100%, 63% 100%)',
}

function tileMaskStyle(mask: string, borderCol: string): React.CSSProperties {
  if (mask === 'circle') {
    return { borderRadius: '9999px', boxShadow: `0 0 0 2.5px ${borderCol}, 3px 4px 12px rgba(0,0,0,0.45)` }
  }
  if (mask === 'rounded') {
    return { borderRadius: '10px', boxShadow: `0 0 0 2.5px ${borderCol}, 3px 4px 12px rgba(0,0,0,0.45)` }
  }
  const clipPath = MASK_CLIP_PATHS[mask]
  return clipPath ? { clipPath } : {}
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
  normalizeOverrides,
  trackLevels,
  cleanLevels,
  targetLufs = TARGET_LUFS,
  visionMix,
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
  normalizeOverrides?: Record<string, boolean>
  trackLevels?: Record<string, number>
  cleanLevels?: Record<string, number>
  targetLufs?: number
  visionMix?: VisionMixPlan
}) {
  const [playing, setPlaying] = useState(false)
  const [videoError, setVideoError] = useState(false)
  const playingRef = useRef(playing)
  playingRef.current = playing
  const posRef = useRef(position)
  posRef.current = position
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const tileVideoRefs = useRef(new Map<string, HTMLVideoElement>())
  const audioRefs = useRef(new Map<string, AudioTrackRefs>())
  const audioCtxRef = useRef<AudioContext | null>(null)
  const gainNodesRef = useRef(new WeakMap<HTMLMediaElement, GainNode>())
  const subAmt = subtractAmount ?? doc.subtract_audio?.amount ?? 0

  const setTrackRef = (trackId: string, slot: keyof AudioTrackRefs, el: HTMLAudioElement | null) => {
    const rec = audioRefs.current.get(trackId) ?? {}
    if (el) {
      rec[slot] = el
      audioRefs.current.set(trackId, rec)
    } else {
      delete rec[slot]
      if (!rec.single && !rec.clean && !rec.bleed) audioRefs.current.delete(trackId)
    }
  }

  const videoLanes = useMemo(() => {
    const byLane = new Map<number, DocShot>()
    for (const s of doc.shots) {
      if (shotDomain(s) === 'video' && !byLane.has(shotLane(s))) byLane.set(shotLane(s), s)
    }
    return [...byLane.entries()].sort((a, b) => a[0] - b[0])
  }, [doc.shots])

  const audioTracks = useMemo(() => activeAudioTracksOf(doc, nameOf), [doc, nameOf])
  const visionSeg = useMemo(() => visionSegmentAt(visionMix, position), [visionMix, position])
  const activeShot = useMemo(() => visibleVideoAt(doc, position, activeVideoLane), [doc, position, activeVideoLane])
  const activeSrc = activeShot ? api.url(`/api/sources/${activeShot.source_id}/proxy`) : undefined

  const syncAll = useCallback(
    (t: number, isPlaying: boolean) => {
      if (isPlaying && audioCtxRef.current?.state === 'suspended') {
        void audioCtxRef.current.resume()
      }
      const vmSeg = visionSegmentAt(visionMix, t)
      const vmBoost = new Map<string, number>()
      if (vmSeg) {
        videoRef.current?.pause()
        for (const tile of vmSeg.tiles) {
          vmBoost.set(tile.shot_id, tile.boost_db)
          const el = tileVideoRefs.current.get(tile.shot_id)
          const localT = tile.src_start + (t - vmSeg.start) * tile.speed
          syncElement(el, localT, isPlaying, undefined, tile.speed)
        }
      } else {
        const vid = visibleVideoAt(doc, t, activeVideoLane)
        if (vid) {
          const rate = vid.speed ?? 1
          const localT = seconds(vid.start) + (t - seconds(vid.at)) * rate
          syncElement(videoRef.current, localT, isPlaying, undefined, rate)
        } else {
          videoRef.current?.pause()
        }
      }
      for (const tr of audioTracks) {
        const inRange = t >= tr.at && t < tr.at + tr.length
        const rate = tr.speed ?? 1
        const localT = tr.srcStart + (t - tr.at) * rate
        const userGainDb = gainOverrides?.[tr.id] ?? tr.gainDb
        const isNorm = normalizeOverrides?.[tr.id] ?? tr.normalize
        const postLufs = postSubtractLufs(trackLevels?.[tr.id], tr.splitSig ? cleanLevels?.[tr.id] : undefined, subAmt)
        const effGainDb = userGainDb + (isNorm ? normGainDb(postLufs, targetLufs) : 0) + (vmBoost.get(tr.shotId) ?? 0)
        const linear = dbToLinear(effGainDb)
        const rec = audioRefs.current.get(tr.id)
        if (tr.splitSig && projectId !== undefined) {
          const cleanEl = rec?.clean
          const bleedEl = rec?.bleed
          applyLinearGain(cleanEl, linear, audioCtxRef, gainNodesRef.current)
          applyLinearGain(bleedEl, linear * Math.max(0, 1 - subAmt), audioCtxRef, gainNodesRef.current)
          syncElement(cleanEl, inRange ? localT : tr.srcStart, isPlaying && inRange, undefined, 1)
          syncElement(bleedEl, inRange ? localT : tr.srcStart, isPlaying && inRange, undefined, 1)
          if (cleanEl && bleedEl && isPlaying && inRange && Math.abs(bleedEl.currentTime - cleanEl.currentTime) > 0.02) {
            bleedEl.currentTime = cleanEl.currentTime
          }
        } else {
          const el = rec?.single
          applyLinearGain(el, linear, audioCtxRef, gainNodesRef.current)
          syncElement(el, inRange ? localT : tr.srcStart, isPlaying && inRange, undefined, rate)
        }
      }
    },
    [
      doc,
      activeVideoLane,
      audioTracks,
      projectId,
      subAmt,
      gainOverrides,
      normalizeOverrides,
      trackLevels,
      cleanLevels,
      targetLufs,
      visionMix,
    ],
  )

  useEffect(() => {
    setVideoError(false)
  }, [activeSrc])

  useEffect(() => {
    syncAll(position, playing)
  }, [position, playing, syncAll, activeSrc, visionSeg])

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

  const syncNow = () => syncAll(posRef.current, playingRef.current)
  const safeDuration = Math.max(duration, 0.1)
  return (
    <div className="grid w-full max-w-2xl gap-3">
      <div
        className="relative flex items-center justify-center overflow-hidden rounded-panel border border-border bg-black"
        style={{ aspectRatio: String(aspect ?? 16 / 9) }}
      >
        {visionSeg && visionMix ? (
          <>
            {visionSeg.tiles.map(tile => {
              const rawU = Math.max(0, Math.min(1, (position - visionSeg.start) / (visionSeg.end - visionSeg.start)))
              const u = rawU * rawU * (3 - 2 * rawU)
              const rect = tile.rect_end
                ? {
                    x: tile.rect.x + (tile.rect_end.x - tile.rect.x) * u,
                    y: tile.rect.y + (tile.rect_end.y - tile.rect.y) * u,
                    w: tile.rect.w + (tile.rect_end.w - tile.rect.w) * u,
                    h: tile.rect.h + (tile.rect_end.h - tile.rect.h) * u,
                  }
                : tile.rect
              const crop = tile.crop_end
                ? {
                    x: tile.crop.x + (tile.crop_end.x - tile.crop.x) * u,
                    y: tile.crop.y + (tile.crop_end.y - tile.crop.y) * u,
                    w: tile.crop.w + (tile.crop_end.w - tile.crop.w) * u,
                    h: tile.crop.h + (tile.crop_end.h - tile.crop.h) * u,
                  }
                : tile.crop
              const tileAr = (rect.w * visionMix.output_aspect) / rect.h
              const cropAr = (crop.w * tile.src_aspect) / crop.h
              const innerW = cropAr >= tileAr ? 100 : (cropAr / tileAr) * 100
              const innerH = cropAr >= tileAr ? (tileAr / cropAr) * 100 : 100
              const mask = tile.mask || 'rect'
              const borderCol = tile.border_color || 'rgba(255,255,255,0.88)'
              const maskStyle = tileMaskStyle(mask, borderCol)
              return (
                <div
                  key={tile.shot_id}
                  data-testid={`vm-tile-${tile.shot_id}`}
                  className="absolute flex items-center justify-center overflow-hidden bg-black"
                  style={{
                    left: `${rect.x * 100}%`,
                    top: `${rect.y * 100}%`,
                    width: `${rect.w * 100}%`,
                    height: `${rect.h * 100}%`,
                    ...maskStyle,
                  }}
                >
                  <div className="relative overflow-hidden" style={{ width: `${innerW}%`, height: `${innerH}%` }}>
                    <video
                      ref={el => {
                        if (el) tileVideoRefs.current.set(tile.shot_id, el)
                        else tileVideoRefs.current.delete(tile.shot_id)
                      }}
                      src={api.url(`/api/sources/${tile.source_id}/proxy`)}
                      muted
                      playsInline
                      preload="auto"
                      onLoadedMetadata={syncNow}
                      onCanPlay={syncNow}
                      className="absolute max-w-none object-cover"
                      style={{
                        width: `${100 / crop.w}%`,
                        height: `${100 / crop.h}%`,
                        left: `${-(crop.x / crop.w) * 100}%`,
                        top: `${-(crop.y / crop.h) * 100}%`,
                      }}
                    />
                  </div>
                </div>
              )
            })}
            <span className="pointer-events-none absolute top-2 left-2 rounded-control bg-black/70 px-2 py-0.5 text-xs text-white">
              {visionMix.filter_id === 'aspect-pan-scan' && visionSeg.tiles[0]
                ? `Video ${visionSeg.tiles[0].lane + 1}: ${nameOf(visionSeg.tiles[0].source_id)}`
                : `Vision mixer · ${Math.round(visionMix.bpm)} BPM · ${visionSeg.tiles.length} ${visionSeg.tiles.length === 1 ? 'cam' : 'cams'}`}
            </span>
          </>
        ) : activeSrc ? (
          <>
            <video
              ref={videoRef}
              src={activeSrc}
              muted
              playsInline
              preload="auto"
              onLoadedMetadata={syncNow}
              onCanPlay={syncNow}
              onError={() => setVideoError(true)}
              className="h-full w-full object-contain"
            />
            {videoError && activeShot && (
              <p className="type-body-sm pointer-events-none absolute inset-x-4 text-center text-white/80">
                Preview unavailable for {nameOf(activeShot.source_id)} (proxy not ready yet)
              </p>
            )}
          </>
        ) : (
          <p className="type-body-sm text-muted-foreground">No video enabled at {format.runningTime(position)}</p>
        )}
        {!visionSeg && activeShot && (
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
            if (!playing) {
              if (audioCtxRef.current?.state === 'suspended') void audioCtxRef.current.resume()
              if (duration > 0 && posRef.current >= duration) {
                posRef.current = 0
                onPositionChange(0)
              }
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
        {projectId !== undefined && (
          <ExportStillButton
            disabled={!activeShot}
            getUrl={() => {
              const q = new URLSearchParams({ at: position.toFixed(3) })
              if (activeVideoLane !== null) q.set('lane', String(activeVideoLane))
              return `/api/projects/${projectId}/timeline/still?${q.toString()}`
            }}
            fallbackName="timeline-still.png"
          />
        )}
      </div>

      {videoLanes.length > 1 && !visionSeg && (
        <fieldset className="flex flex-wrap items-center gap-1.5 border-0 p-0">
          <legend className="sr-only">Show video</legend>
          <span className="type-caption mr-1 flex items-center gap-1 text-muted-foreground">
            <Video className="size-3.5" aria-hidden="true" />
            Show video:
          </span>
          <Button size="sm" variant={activeVideoLane === null ? 'default' : 'outline'} onPress={() => onActiveVideoLaneChange(null)}>
            Auto
          </Button>
          {videoLanes.map(([lane, shot]) => {
            const isSelected = activeVideoLane === lane
            const enabled = doc.shots.some(s => shotDomain(s) === 'video' && shotLane(s) === lane && videoEnabled(s))
            return (
              <Button
                key={lane}
                size="sm"
                variant={isSelected ? 'default' : 'outline'}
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
            ? (['clean', 'bleed'] as const).map(part => (
                <audio
                  key={`split:${tr.id}:${part}:${tr.splitSig}`}
                  src={trackAudioUrl(tr, projectId, part)}
                  preload="auto"
                  onLoadedMetadata={syncNow}
                  onCanPlay={syncNow}
                  ref={el => setTrackRef(tr.id, part, el)}
                >
                  <track kind="captions" />
                </audio>
              ))
            : [
                <audio
                  key={`single:${tr.id}`}
                  src={trackAudioUrl(tr, projectId)}
                  preload="auto"
                  onLoadedMetadata={syncNow}
                  onCanPlay={syncNow}
                  ref={el => setTrackRef(tr.id, 'single', el)}
                >
                  <track kind="captions" />
                </audio>,
              ],
        )}
      </div>
    </div>
  )
}
