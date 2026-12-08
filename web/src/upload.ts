// Sending one file to the server with progress. `fetch` cannot report how much of a request body has gone, so this is
// an XMLHttpRequest, the one thing the page uses it for; everything else goes through `api`. The file is the request
// body as it is (the browser streams it from disk, nothing is read into memory here), the server writes it to the
// project's folder as it arrives (src/app/uploads.py) and answers with the source it became. The server's refusal
// ("budget.xlsx is not a video, sound or picture file ...") is the error's message, so the intake list shows it as the
// reason.
import { api, type Source } from './api'

/** What the server takes by extension: keep in step with `EXTENSIONS` in src/app/uploads.py (ffprobe has the last word on the content). */
export const ACCEPT = [
  // video
  ...[
    '.mp4',
    '.m4v',
    '.mov',
    '.mkv',
    '.webm',
    '.avi',
    '.mpg',
    '.mpeg',
    '.ts',
    '.mts',
    '.m2ts',
    '.mxf',
    '.wmv',
    '.flv',
    '.3gp',
    '.ogv',
    '.gif',
  ],
  // audio
  ...['.wav', '.flac', '.mp3', '.m4a', '.aac', '.ogg', '.oga', '.opus', '.aif', '.aiff', '.wma'],
  // still images
  ...['.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff'],
] as const

export type Progress = { loaded: number; total: number }

/** PUT `file` into the project; resolves with the source it became (new, or the one with the same content). Rejects with the server's sentence. */
export function sendFile(projectId: number, file: File, signal: AbortSignal, onProgress: (p: Progress) => void): Promise<Source> {
  return new Promise<Source>((resolve, reject) => {
    if (signal.aborted) return reject(new DOMException('Cancelled', 'AbortError'))
    const xhr = new XMLHttpRequest()
    xhr.open('PUT', api.url(`/api/projects/${projectId}/uploads?name=${encodeURIComponent(file.name)}`))
    xhr.upload.onprogress = e => e.lengthComputable && onProgress({ loaded: e.loaded, total: e.total })
    xhr.onload = () => {
      let body: unknown = null
      try {
        body = JSON.parse(xhr.responseText)
      } catch {
        // not JSON: a proxy's error page; the status below says what happened
      }
      if (xhr.status >= 200 && xhr.status < 300) return resolve(body as Source)
      const detail = (body as { detail?: unknown } | null)?.detail
      reject(new Error(typeof detail === 'string' ? detail : `${file.name} was not added: the server answered ${xhr.status}. Try again.`))
    }
    xhr.onerror = () => reject(new Error(`${file.name} could not be sent: the connection dropped. Try again.`))
    xhr.onabort = () => reject(new DOMException('Cancelled', 'AbortError'))
    signal.addEventListener('abort', () => xhr.abort(), { once: true })
    xhr.send(file)
  })
}
