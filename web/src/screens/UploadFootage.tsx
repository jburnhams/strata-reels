// Adding footage by sending it: a drop zone (and its picker button, the way in without a pointer) for video, sound and
// still pictures. Each file goes to the project's folder on the server and becomes a source of the project; the
// server saves it as it arrives, so a tape of several GB is never held in memory on either side. Files go one after
// another, not all at once: they share one disk and one connection, and the first is usable sooner. Each file has its
// own outcome row (strata-react's `useFileIntake`/`FileOutcomes`): a wrong type is named at once, a refusal from the
// server shows its reason with Try again, and a file whose content is already a source is added to the project without
// being stored again. While a file is on its way a meter shows how much has gone.
import { useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { FileButton, FileDropZone, FileOutcomes, format, Meter, useFileIntake } from 'strata-react'
import { keys } from '../api'
import { ACCEPT, type Progress, sendFile } from '../upload'

// An outcome row knows its file's name and size, not its modified time: two files of one name and size share a meter.
const idOf = (f: { name: string; size: number }) => `${f.name}:${f.size}`

export function UploadFootage({ projectId }: { projectId: number }) {
  const queryClient = useQueryClient()
  const [progress, setProgress] = useState<Record<string, Progress>>({})
  const turn = useRef<Promise<unknown>>(Promise.resolve())
  const intake = useFileIntake({
    accept: ACCEPT,
    acceptLabel: 'a video, a sound recording or a picture',
    process: (file, { signal }) => {
      const id = idOf(file)
      const run = turn.current.then(() => sendFile(projectId, file, signal, p => setProgress(all => ({ ...all, [id]: p }))))
      turn.current = run.catch(() => undefined) // one file's failure does not hold the next
      return run
        .then(async () => {
          await Promise.all(
            [keys.project(projectId), keys.projects, keys.sources, keys.system, keys.runs].map(queryKey =>
              queryClient.invalidateQueries({ queryKey }),
            ),
          )
        })
        .finally(() => setProgress(({ [id]: _gone, ...rest }) => rest))
    },
  })
  const sending = intake.outcomes.filter(o => o.status === 'processing' && progress[idOf(o)])
  return (
    <section aria-labelledby="upload" className="grid max-w-2xl gap-3">
      <h2 id="upload" className="type-heading">
        Send footage
      </h2>
      <FileDropZone
        onFiles={intake.add}
        acceptLabel="a video, a sound recording or a picture"
        title="Drop files here to add them to this project"
      >
        <p className="type-body-sm text-muted-foreground">
          Videos, sound recordings and pictures are saved on the server, in this project&rsquo;s folder, and then read like any other
          footage.
        </p>
        <FileButton accept={ACCEPT} multiple onFiles={intake.add}>
          Choose files
        </FileButton>
      </FileDropZone>
      {sending.map(o => {
        const p = progress[idOf(o)] as Progress
        return (
          <Meter
            key={o.id}
            label={`Sending ${o.name}`}
            value={p.loaded}
            max={p.total}
            valueText={`${format.bytes(p.loaded)} of ${format.bytes(p.total)}`}
          />
        )
      })}
      <FileOutcomes intake={intake} />
    </section>
  )
}
