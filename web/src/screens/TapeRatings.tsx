import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type CutRange, MomentRatingTrack, useAsyncAction } from 'strata-react'
import { api, keys } from '../api'

type RatingOp =
  | { kind: 'add'; at: number; rating: number }
  | { kind: 'update'; id: number; rating: number; onResult: (r: { id: number }) => void }
  | { kind: 'delete'; id: number }

/** Per-source 1-5 moment ratings wired to `/api/sources/{id}/ratings` over `strata-react`'s `<MomentRatingTrack>`. */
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
  const { data: ratings = [], isError: loadFailed } = useQuery({
    queryKey: keys.ratings(sourceId),
    queryFn: () => api.get('/api/sources/{source_id}/ratings', { path: { source_id: sourceId } }),
  })

  const write = useAsyncAction(async (op: RatingOp) => {
    if (op.kind === 'add') {
      const res = await api.post('/api/sources/{source_id}/ratings', {
        path: { source_id: sourceId },
        json: { at: op.at, rating: op.rating },
      })
      queryClient.setQueryData(keys.ratings(sourceId), res.ratings)
      return res.rating
    }
    if (op.kind === 'update') {
      const res = await api.patch('/api/sources/{source_id}/ratings/{rating_id}', {
        path: { source_id: sourceId, rating_id: op.id },
        json: { rating: op.rating },
      })
      queryClient.setQueryData(keys.ratings(sourceId), res.ratings)
      op.onResult(res.rating)
      return
    }
    const remaining = await api.delete('/api/sources/{source_id}/ratings/{rating_id}', {
      path: { source_id: sourceId, rating_id: op.id },
    })
    queryClient.setQueryData(keys.ratings(sourceId), remaining)
  })

  return (
    <MomentRatingTrack
      duration={duration}
      time={time}
      getPlayheadTime={getPlayheadTime}
      cuts={cuts}
      ratings={ratings}
      busy={write.phase === 'pending'}
      error={write.error ?? (loadFailed ? 'Could not load ratings.' : null)}
      onAdd={(at, rating) => write.run({ kind: 'add', at, rating })}
      onUpdate={async (id, rating) => {
        let next: { id: number } | undefined
        await write.run({
          kind: 'update',
          id,
          rating,
          onResult: r => {
            next = r
          },
        })
        return next
      }}
      onDelete={id => write.run({ kind: 'delete', id })}
      onSeek={onSeek}
    />
  )
}
