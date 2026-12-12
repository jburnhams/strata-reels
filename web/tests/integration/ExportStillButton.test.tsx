import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ExportStillButton } from '../../src/components/ExportStillButton'

describe('ExportStillButton', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('fetches PNG still through api.url and triggers browser download with server filename', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
        status: 200,
        headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="shot-00m01s000.png"' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:still-1')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    let downloadedName = ''
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloadedName = this.download
    })

    render(<ExportStillButton getUrl={() => '/api/sources/1/still?at=1.000'} fallbackName="cam.png" />)
    fireEvent.click(screen.getByRole('button', { name: 'Export still' }))

    await waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(1))
    expect(downloadedName).toBe('shot-00m01s000.png')
    expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining('/api/sources/1/still?at=1.000'))
    expect(createUrl).toHaveBeenCalledTimes(1)
    expect(revokeUrl).toHaveBeenCalledWith('blob:still-1')
  })

  it('surfaces server error detail when still export fails', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: 'No video stream' }), { status: 400 })))
    render(<ExportStillButton getUrl={() => '/api/sources/1/still?at=0'} />)
    fireEvent.click(screen.getByRole('button', { name: 'Export still' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/No video stream/))
  })
})
