import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { currentTimeOf, ExportStillButton, filenameFromDisposition } from '../../src/components/ExportStillButton'

describe('ExportStillButton', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('parses filename from Content-Disposition or falls back', () => {
    expect(filenameFromDisposition('attachment; filename="cam1-00m02s500.png"', 'still.png')).toBe('cam1-00m02s500.png')
    expect(filenameFromDisposition(null, 'fallback.png')).toBe('fallback.png')
    expect(filenameFromDisposition('inline', 'fallback.png')).toBe('fallback.png')
    expect(currentTimeOf({ current: { time: 4.25 } })).toBe(4.25)
    expect(currentTimeOf({ current: null }, 1.5)).toBe(1.5)
    expect(currentTimeOf()).toBe(0)
  })

  it('fetches PNG still and triggers browser download with server filename', async () => {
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

  it('surfaces JSON and non-JSON server error responses', async () => {
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'No video stream' }), { status: 400 }))
        .mockResolvedValueOnce(new Response(JSON.stringify({}), { status: 500 }))
        .mockResolvedValueOnce(new Response('bad gateway', { status: 502 })),
    )

    const { rerender } = render(<ExportStillButton getUrl={() => '/api/sources/1/still?at=0'} />)
    fireEvent.click(screen.getByRole('button', { name: 'Export still' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/No video stream/))

    rerender(<ExportStillButton getUrl={() => '/api/sources/2/still?at=0'} />)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/Still export failed \(500\)/))

    rerender(<ExportStillButton getUrl={() => '/api/sources/3/still?at=0'} />)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/Still export failed \(502\)/))
  })
})
