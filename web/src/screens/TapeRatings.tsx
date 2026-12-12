import { useQuery, useQueryClient } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, format } from 'strata-react'
import { api, keys, type Rating } from '../api'
import { buildRatingSegments, type CutRange, ratingAt } from './ratingCurve'

const SCORES = [1, 2, 3, 4, 5] as const
const SCORE_HINTS: Record<number, string> = {
  1: '1 (worst)',
  2: '2',
  3: '3',
  4: '4',
  5: '5 (best)',
}

const SVG_W = 600
const SVG_H = 96
const PAD_L = 22
const PAD_R = 8
const PAD_T = 10
const PAD_B = 14
const PLOT_W = SVG_W - PAD_L - PAD_R
const PLOT_H = SVG_H - PAD_T - PAD_B

/** Whether a keyboard event originated inside a text-entry or form control where number/delete keys belong to typing. */
export function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(target.isContentEditable)
}

function xOf(at: number, duration: number): number {
  const frac = Math.max(0, Math.min(1, at / duration))
  return PAD_L + frac * PLOT_W
}

function yOf(rating: number): number {
  return PAD_T + ((5 - rating) / 4) * PLOT_H
}

/** 1-5 moment rating buttons (with 1-5 keyboard shortcuts) and cut-aware rating line graph under a source player. */
export function TapeRatings({
  sourceId,
  duration,
  time,
  getPlayheadTime,
  cuts,
  onSeek,
}: {
  sourceId: number
  duration: number
  time: number
  getPlayheadTime: () => number
  cuts: readonly CutRange[]
  onSeek: (t: number) => void
}) {
  const queryClient = useQueryClient()
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const plotRef = useRef<HTMLDivElement | null>(null)

  const { data: ratings = [] } = useQuery({
    queryKey: keys.ratings(sourceId),
    queryFn: () => api.get('/api/sources/{source_id}/ratings', { path: { source_id: sourceId } }),
  })

  const selected = useMemo<Rating | undefined>(() => ratings.find(r => r.id === selectedId), [ratings, selectedId])
  const segments = useMemo(() => buildRatingSegments(ratings, cuts), [ratings, cuts])
  const current = useMemo(() => ratingAt(time, ratings, cuts), [time, ratings, cuts])

  const recordOrUpdate = useCallback(
    async (score: number) => {
      if (selected) {
        const res = await api.patch('/api/sources/{source_id}/ratings/{rating_id}', {
          path: { source_id: sourceId, rating_id: selected.id },
          json: { rating: score },
        })
        queryClient.setQueryData(keys.ratings(sourceId), res.ratings)
        setSelectedId(res.rating.id)
      } else {
        const res = await api.post('/api/sources/{source_id}/ratings', {
          path: { source_id: sourceId },
          json: { at: getPlayheadTime(), rating: score },
        })
        queryClient.setQueryData(keys.ratings(sourceId), res.ratings)
      }
    },
    [selected, sourceId, queryClient, getPlayheadTime],
  )

  const removeRating = useCallback(
    async (id: number) => {
      const remaining = await api.delete('/api/sources/{source_id}/ratings/{rating_id}', {
        path: { source_id: sourceId, rating_id: id },
      })
      queryClient.setQueryData(keys.ratings(sourceId), remaining)
      setSelectedId(null)
    },
    [sourceId, queryClient],
  )

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey || isEditableTarget(e.target)) return
      if (e.key >= '1' && e.key <= '5') {
        e.preventDefault()
        void recordOrUpdate(Number(e.key))
      } else if (selected && (e.key === 'Delete' || e.key === 'Backspace')) {
        e.preventDefault()
        void removeRating(selected.id)
      } else if (selected && e.key === 'Escape') {
        setSelectedId(null)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [recordOrUpdate, removeRating, selected])

  const onGraphClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    setSelectedId(null)
    const rect = plotRef.current!.getBoundingClientRect()
    if (rect.width <= 0) return
    const relX = ((e.clientX - rect.left) / rect.width) * SVG_W
    const frac = Math.max(0, Math.min(1, (relX - PAD_L) / PLOT_W))
    onSeek(frac * duration)
  }

  return (
    <div className="grid w-full max-w-2xl gap-2 rounded-panel border border-border bg-muted/20 p-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="type-caption text-muted-foreground">
          {selected ? `Rating at ${format.runningTime(selected.at)}` : 'Rate moment'}
        </span>
        <div className="inline-flex items-center gap-1">
          {SCORES.map(n => (
            <Button
              key={n}
              size="sm"
              variant={selected?.rating === n ? 'default' : 'outline'}
              aria-label={selected ? `Change rating to ${SCORE_HINTS[n]}` : `Rate ${SCORE_HINTS[n]}`}
              onPress={() => void recordOrUpdate(n)}
            >
              {n}
            </Button>
          ))}
        </div>
        {selected ? (
          <Button size="sm" variant="outline" aria-label="Delete rating" onPress={() => void removeRating(selected.id)} className="ml-auto">
            <X className="size-3.5" aria-hidden="true" />
            Delete
          </Button>
        ) : (
          <span className="type-caption ml-auto tabular-nums text-muted-foreground">
            {current !== null ? `Now: ${current.toFixed(1)} / 5 · ` : ''}1 worst · 5 best
          </span>
        )}
      </div>

      <div ref={plotRef} className="relative h-24 w-full select-none">
        <button
          type="button"
          aria-label="Moment ratings over video timeline"
          onClick={onGraphClick}
          className="absolute inset-0 block size-full cursor-pointer border-0 bg-transparent p-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <svg
            viewBox={`0 0 ${SVG_W} ${SVG_H}`}
            preserveAspectRatio="none"
            aria-hidden="true"
            className="pointer-events-none size-full overflow-visible"
          >
            {SCORES.map(n => (
              <g key={n}>
                <line
                  x1={PAD_L}
                  y1={yOf(n)}
                  x2={SVG_W - PAD_R}
                  y2={yOf(n)}
                  stroke="currentColor"
                  strokeOpacity={n === 1 || n === 5 ? 0.18 : 0.09}
                  strokeWidth={1}
                />
                {(n === 1 || n === 3 || n === 5) && (
                  <text x={PAD_L - 6} y={yOf(n) + 3} textAnchor="end" fontSize={9} fill="currentColor" fillOpacity={0.55}>
                    {n}
                  </text>
                )}
              </g>
            ))}

            {cuts
              .filter(c => c.start > 0)
              .map(c => (
                <line
                  key={c.start}
                  x1={xOf(c.start, duration)}
                  y1={PAD_T}
                  x2={xOf(c.start, duration)}
                  y2={SVG_H - PAD_B}
                  stroke="currentColor"
                  strokeOpacity={0.22}
                  strokeDasharray="2 3"
                  strokeWidth={1}
                />
              ))}

            {segments.map(seg => (
              <polyline
                key={`${seg.cutStart}-${seg.cutEnd}`}
                fill="none"
                stroke="var(--accent)"
                strokeWidth={2}
                strokeLinejoin="round"
                points={seg.points.map(p => `${xOf(p.at, duration).toFixed(1)},${yOf(p.rating).toFixed(1)}`).join(' ')}
              />
            ))}

            <line
              x1={xOf(time, duration)}
              y1={PAD_T - 2}
              x2={xOf(time, duration)}
              y2={SVG_H - PAD_B + 2}
              stroke="currentColor"
              strokeOpacity={0.65}
              strokeWidth={1.25}
            />
          </svg>
        </button>

        {ratings.map(p => {
          const isSelected = p.id === selected?.id
          const leftPct = (xOf(p.at, duration) / SVG_W) * 100
          const topPct = (yOf(p.rating) / SVG_H) * 100
          return (
            <button
              key={p.id}
              type="button"
              aria-label={`Rating ${p.rating} at ${format.runningTime(p.at)}`}
              aria-pressed={isSelected}
              onClick={() => {
                setSelectedId(prev => (prev === p.id ? null : p.id))
                onSeek(p.at)
              }}
              style={{ left: `${leftPct}%`, top: `${topPct}%` }}
              className={`absolute z-10 -translate-x-1/2 -translate-y-1/2 cursor-pointer rounded-full border-2 border-accent transition-transform focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                isSelected ? 'size-3 bg-accent ring-4 ring-accent/25' : 'size-2.5 bg-background hover:scale-125'
              }`}
            />
          )
        })}
      </div>
    </div>
  )
}
