import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { applyLinearGain, dbToLinear, gainToVolume, syncElement, TimelinePreview, trackAudioUrl } from '../../src/screens/TimelinePreview'
import { type Doc, readDoc } from '../../src/screens/timelineDoc'

const baseDoc: Doc = readDoc({
  shots: [
    {
      id: 'v0',
      source_id: 1,
      lane: 0,
      at: '0',
      start: '1',
      end: '6',
      gain_db: 0,
      mute: false,
      stems: [{ stem: 'speech', gain_db: -6, mute: false }],
    },
    {
      id: 'v0b',
      source_id: 1,
      lane: 0,
      at: '6',
      start: '6',
      end: '8',
      gain_db: 0,
      mute: true,
      stems: [],
    },
    {
      id: 'v1',
      source_id: 2,
      lane: 1,
      at: '0',
      start: '0',
      end: '5',
      gain_db: 0,
      mute: true,
      stems: [],
    },
    {
      id: 'v2',
      source_id: 3,
      lane: 2,
      at: '0',
      start: '0',
      end: '5',
      gain_db: 0,
      mute: true,
      video_mute: true,
      stems: [],
    },
    {
      id: 'a0',
      source_id: 4,
      lane: 0,
      domain: 'audio',
      at: '2',
      start: '0',
      end: '4',
      gain_db: 0,
      mute: false,
      stems: [],
    },
  ],
  groups: [],
})

const names = (id: number) => `Cam ${id}`

describe('TimelinePreview', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('converts gain dB to volume, builds audio URLs, and syncs media elements safely', async () => {
    expect(gainToVolume(0)).toBe(1)
    expect(gainToVolume(-6)).toBeCloseTo(0.501, 2)
    expect(gainToVolume(12)).toBe(1)
    expect(dbToLinear(6)).toBeGreaterThan(1.9)

    // Web Audio GainNode routing (allows boosts > 1.0), reuse, and fallback when createMediaElementSource throws
    const gainNode = { gain: { value: 1 }, connect: vi.fn() }
    const srcNode = { connect: vi.fn() }
    const fakeCtx = {
      state: 'suspended',
      destination: {},
      resume: vi.fn().mockResolvedValue(undefined),
      createMediaElementSource: vi.fn().mockReturnValue(srcNode),
      createGain: vi.fn().mockReturnValue(gainNode),
    }
    class FakeAudioContext {
      constructor() {
        Object.assign(this, fakeCtx)
      }
    }
    vi.stubGlobal('AudioContext', FakeAudioContext)
    const ctxRef = { current: null as AudioContext | null }
    const nodes = new WeakMap<HTMLMediaElement, GainNode>()
    const fakeAudio = { volume: 0.5 } as unknown as HTMLMediaElement
    applyLinearGain(null, 2, ctxRef, nodes)
    applyLinearGain(fakeAudio, 2.0, ctxRef, nodes)
    expect(gainNode.gain.value).toBe(2.0)
    expect(fakeAudio.volume).toBe(1)
    applyLinearGain(fakeAudio, 0.5, ctxRef, nodes)
    expect(gainNode.gain.value).toBe(0.5)
    fakeCtx.createMediaElementSource.mockImplementationOnce(() => {
      throw new Error('cors')
    })
    const fallbackAudio = { volume: 1 } as unknown as HTMLMediaElement
    applyLinearGain(fallbackAudio, 0.25, ctxRef, nodes)
    expect(fallbackAudio.volume).toBe(0.25)
    vi.unstubAllGlobals()

    expect(
      trackAudioUrl({
        id: 'v0:main',
        shotId: 'v0',
        sourceId: 1,
        label: 'Cam 1',
        kind: 'main',
        at: 0,
        srcStart: 0,
        length: 5,
        gainDb: 0,
        normalize: false,
      }),
    ).toContain('/api/sources/1/audio')
    expect(
      trackAudioUrl({
        id: 'v0:speech',
        shotId: 'v0',
        sourceId: 1,
        label: 'Cam 1 · Speech',
        kind: 'stem',
        stem: 'speaker:S1',
        at: 0,
        srcStart: 0,
        length: 5,
        gainDb: 0,
        normalize: false,
      }),
    ).toContain('/api/sources/1/stems/file/speaker%3AS1')
    expect(
      trackAudioUrl(
        {
          id: 'v0:main',
          shotId: 'v0',
          sourceId: 1,
          label: 'Cam 1',
          kind: 'main',
          at: 0,
          srcStart: 0,
          length: 5,
          gainDb: 0,
          normalize: false,
          splitSig: 'a0:0:0:5:1:0:5',
        },
        7,
        'clean',
      ),
    ).toContain('/api/projects/7/timeline/subtracted/v0?part=clean&sig=a0%3A0%3A0%3A5%3A1%3A0%3A5')
    expect(
      trackAudioUrl(
        {
          id: 'v0:speech',
          shotId: 'v0',
          sourceId: 1,
          label: 'Cam 1 · Speech',
          kind: 'stem',
          stem: 'speech',
          at: 0,
          srcStart: 0,
          length: 5,
          gainDb: 0,
          normalize: false,
          splitSig: 'a0:0:0:5:1:0:5',
        },
        7,
        'bleed',
      ),
    ).toContain('/api/projects/7/timeline/subtracted/v0?part=bleed&sig=a0%3A0%3A0%3A5%3A1%3A0%3A5&stem=speech')

    // Errored element is skipped without attempting play or seek
    const brokenPlay = vi.fn()
    const brokenEl = {
      error: { code: 4 },
      volume: 1,
      playbackRate: 1,
      currentTime: 0,
      paused: true,
      seeking: false,
      play: brokenPlay,
      pause: vi.fn(),
    } as unknown as HTMLMediaElement
    syncElement(brokenEl, 3.0, true)
    expect(brokenEl.currentTime).toBe(0)
    expect(brokenPlay).not.toHaveBeenCalled()

    // In-progress seek during playback is not aborted by re-assigning currentTime
    const seekingEl = {
      error: null,
      volume: 1,
      playbackRate: 1,
      currentTime: 0,
      paused: false,
      seeking: true,
      play: vi.fn().mockResolvedValue(undefined),
      pause: vi.fn(),
    } as unknown as HTMLMediaElement
    syncElement(seekingEl, 5.0, true)
    expect(seekingEl.currentTime).toBe(0)

    // Null element is a no-op
    syncElement(null, 1, true, 0.5)

    // Mock media element covers seek, no-seek, play (with rejected promise), already-playing, pause, already-paused
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const play = vi.fn().mockRejectedValue(new Error('autoplay'))
    const pause = vi.fn()
    const el = {
      volume: 1,
      playbackRate: 1,
      currentTime: 0,
      paused: true,
      play,
      pause,
    } as unknown as HTMLMediaElement

    syncElement(el, 2.0, true, 0.5, 0.998)
    expect(el.volume).toBe(0.5)
    expect(el.playbackRate).toBe(0.998)
    expect(el.currentTime).toBe(2.0)
    expect(play).toHaveBeenCalledTimes(1)
    await Promise.resolve()
    await Promise.resolve()
    expect(warnSpy).toHaveBeenCalledTimes(1)

    // Within 0.15 s and already playing -> no seek, no second play
    ;(el as unknown as { paused: boolean }).paused = false
    syncElement(el, 2.05, true)
    expect(el.currentTime).toBe(2.0)
    expect(play).toHaveBeenCalledTimes(1)

    // Stop playing -> pause() called; calling again while paused does not call pause() again
    syncElement(el, 2.05, false)
    expect(pause).toHaveBeenCalledTimes(1)
    ;(el as unknown as { paused: boolean }).paused = true
    syncElement(el, 2.05, false)
    expect(pause).toHaveBeenCalledTimes(1)
  })

  it('switches cameras, scrubs, plays through RAF ticks to end of timeline, and renders empty/muted states', async () => {
    const playSpy = vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined)
    const pauseSpy = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})

    let rafCb: FrameRequestCallback | null = null
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      rafCb = cb
      return 1
    })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {})
    let now = 1000
    vi.spyOn(performance, 'now').mockImplementation(() => now)

    const onPositionChange = vi.fn()
    const onActiveVideoLaneChange = vi.fn()

    const { rerender } = render(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={0}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        aspect={16 / 9}
      />,
    )

    // Shows active video label, Auto + camera switcher buttons (with video_mute lane disabled), and audio mix summary
    expect(screen.getByText('Video 1: Cam 1')).toBeInTheDocument()
    expect(screen.getByText(/Audio mix \(3\): Cam 1, Cam 1 · Speech, Cam 4/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Auto' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Cam 3' })).toBeDisabled()

    // Switch camera to lane 1, then back to Auto (null)
    fireEvent.click(screen.getByRole('button', { name: 'Cam 2' }))
    expect(onActiveVideoLaneChange).toHaveBeenCalledWith(1)
    fireEvent.click(screen.getByRole('button', { name: 'Auto' }))
    expect(onActiveVideoLaneChange).toHaveBeenCalledWith(null)

    // Media load/error events sync currentTime and show unavailable message when video errors
    const videoEl = document.querySelector('video')
    expect(videoEl).toBeTruthy()
    if (videoEl) {
      videoEl.currentTime = 0
      fireEvent.loadedMetadata(videoEl)
      expect(videoEl.currentTime).toBe(1)
      videoEl.currentTime = 0
      fireEvent.canPlay(videoEl)
      expect(videoEl.currentTime).toBe(1)
      fireEvent.error(videoEl)
    }
    expect(screen.getByText('Preview unavailable for Cam 1 (proxy not ready yet)')).toBeInTheDocument()

    // Scrub timeline position and rerender at 3 s so playback starts from the scrubbed position
    fireEvent.change(screen.getByLabelText('Preview timeline position'), { target: { value: '3' } })
    expect(onPositionChange).toHaveBeenCalledWith(3)
    rerender(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={3}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        aspect={16 / 9}
      />,
    )

    // Play and step two RAF frames: first mid-timeline (t=5.5), second past duration (stops playback at 8)
    fireEvent.click(screen.getByRole('button', { name: 'Play preview' }))
    expect(screen.getByRole('button', { name: 'Pause preview' })).toBeInTheDocument()

    act(() => {
      now = 3500
      rafCb?.(now)
    })
    expect(onPositionChange).toHaveBeenLastCalledWith(5.5)
    expect(playSpy).toHaveBeenCalled()

    act(() => {
      now = 12000
      rafCb?.(now)
    })
    expect(onPositionChange).toHaveBeenLastCalledWith(8)
    expect(screen.getByRole('button', { name: 'Play preview' })).toBeInTheDocument()

    // Pressing Play at the end of the timeline restarts from 0
    rerender(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={8}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        aspect={16 / 9}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Play preview' }))
    expect(onPositionChange).toHaveBeenLastCalledWith(0)
    fireEvent.click(screen.getByRole('button', { name: 'Pause preview' }))

    // No video enabled at gap + muted audio + default aspect (omitted)
    const subDoc = readDoc({
      shots: [
        { id: 'v0', source_id: 1, lane: 0, at: '0', start: '0', end: '5', gain_db: 0, mute: false, stems: [] },
        { id: 'a0', source_id: 4, lane: 0, domain: 'audio', at: '0', start: '0', end: '5', gain_db: 0, mute: false, stems: [] },
      ],
      groups: [],
      subtract_audio: { reference_shot_id: 'a0', amount: 0.75 },
    })
    rerender(
      <TimelinePreview
        doc={subDoc}
        duration={5}
        nameOf={names}
        position={0}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        projectId={2}
        gainOverrides={{ 'a0:main': -6 }}
        normalizeOverrides={{ 'v0:main': true }}
        trackLevels={{ 'v0:main': -16, 'a0:main': -16 }}
      />,
    )
    expect(screen.getByText(/-75% backing/)).toBeInTheDocument()
    // Split track renders both clean and bleed <audio> elements; bleed snaps to clean if drifted while playing
    const audios = Array.from(document.querySelectorAll('audio'))
    const cleanEl = audios.find(a => a.src.includes('part=clean'))
    const bleedEl = audios.find(a => a.src.includes('part=bleed'))
    expect(cleanEl).toBeTruthy()
    expect(bleedEl).toBeTruthy()
    expect(bleedEl?.volume).toBeCloseTo(0.25, 2)
    if (cleanEl && bleedEl) {
      cleanEl.currentTime = 0
      bleedEl.currentTime = 0.05
    }
    const resumeSpy = vi.fn().mockResolvedValue(undefined)
    class SuspendedAudioCtx {
      state = 'suspended'
      destination = {}
      resume = resumeSpy
      createMediaElementSource = () => ({ connect: vi.fn() })
      createGain = () => ({ gain: { value: 1 }, connect: vi.fn() })
    }
    vi.stubGlobal('AudioContext', SuspendedAudioCtx)
    // Trigger suspended AudioContext creation + resume on Play
    rerender(
      <TimelinePreview
        doc={subDoc}
        duration={5}
        nameOf={names}
        position={0}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        projectId={2}
        gainOverrides={{ 'a0:main': -3 }}
        normalizeOverrides={{ 'v0:main': true }}
        trackLevels={{ 'v0:main': -16, 'a0:main': -16 }}
        cleanLevels={{ 'v0:main': -22 }}
      />,
    )
    if (cleanEl && bleedEl) {
      cleanEl.currentTime = 0
      bleedEl.currentTime = 0.05
    }
    fireEvent.click(screen.getByRole('button', { name: 'Play preview' }))
    expect(resumeSpy).toHaveBeenCalled()
    expect(bleedEl?.currentTime).toBe(0)
    fireEvent.click(screen.getByRole('button', { name: 'Pause preview' }))
    vi.unstubAllGlobals()
    rerender(
      <TimelinePreview
        doc={subDoc}
        duration={5}
        nameOf={names}
        position={6}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        projectId={2}
      />,
    )

    const emptyAudioDoc = readDoc({
      shots: [{ id: 'only', source_id: 1, lane: 0, at: '0', start: '0', end: '2', gain_db: 0, mute: true, stems: [] }],
      groups: [],
    })
    rerender(
      <TimelinePreview
        doc={emptyAudioDoc}
        duration={5}
        nameOf={names}
        position={4}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
      />,
    )
    expect(screen.getByText(/No video enabled at 0:04/)).toBeInTheDocument()
    expect(screen.getByText(/Audio mix \(0\): Muted/)).toBeInTheDocument()
    expect(pauseSpy).toHaveBeenCalled()

    // Export still button builds full-pipeline timeline URL with and without activeVideoLane
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
          status: 200,
          headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="tl.png"' },
        }),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:tl')
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    rerender(
      <TimelinePreview
        doc={subDoc}
        duration={5}
        nameOf={names}
        position={1.5}
        onPositionChange={onPositionChange}
        activeVideoLane={null}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        projectId={2}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Export still' }))
    await waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(1))
    expect(fetchMock).toHaveBeenLastCalledWith(expect.stringContaining('/api/projects/2/timeline/still?at=1.500'))

    rerender(
      <TimelinePreview
        doc={subDoc}
        duration={5}
        nameOf={names}
        position={1.5}
        onPositionChange={onPositionChange}
        activeVideoLane={0}
        onActiveVideoLaneChange={onActiveVideoLaneChange}
        projectId={2}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /Export/ }))
    await waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(2))
    expect(fetchMock).toHaveBeenLastCalledWith(expect.stringContaining('/api/projects/2/timeline/still?at=1.500&lane=0'))
    vi.unstubAllGlobals()
  })

  it('renders multi-cam vision mixer tiles with crops and applies per-tile audio boost in real time', () => {
    vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined)
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
    const gains: { value: number }[] = []
    class FakeAudioCtx {
      state = 'running'
      destination = {}
      createMediaElementSource = vi.fn(() => ({ connect: vi.fn() }))
      createGain = vi.fn(() => {
        const g = { value: 1 }
        gains.push(g)
        return { gain: g, connect: vi.fn() }
      })
    }
    vi.stubGlobal('AudioContext', FakeAudioCtx)

    const tileMotionDefaults = {
      crop_end: null,
      rect_end: null,
      mask_end: '',
      border_color_end: '',
      border_width_scale: 1,
      border_width_scale_end: 1,
      motion_ease: 'inout',
      pip_in: '',
      pip_out: '',
    }

    const plan = {
      filter_id: 'f-vm',
      bpm: 128,
      beats: [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4],
      output_aspect: 16 / 9,
      festive_flair: 'none',
      segments: [
        {
          start: 0,
          end: 2,
          layout: 'single',
          transition_in: '',
          transition_dur: 0,
          tiles: [
            {
              shot_id: 'v0',
              source_id: 1,
              lane: 0,
              src_start: 0,
              src_end: 2,
              rect: { x: 0, y: 0, w: 1, h: 1 },
              crop: { x: 0.1, y: 0.1, w: 0.8, h: 0.8 },
              src_aspect: 16 / 9,
              speed: 0.995,
              area_share: 1,
              boost_db: 6,
              score: 0.9,
              mask: 'rect',
              border_color: '',
              ...tileMotionDefaults,
            },
          ],
        },
        {
          start: 2,
          end: 4,
          layout: 'split',
          transition_in: '',
          transition_dur: 0,
          tiles: [
            {
              shot_id: 'v0',
              source_id: 1,
              lane: 0,
              src_start: 2,
              src_end: 4,
              rect: { x: 0, y: 0, w: 0.5, h: 1 },
              crop: { x: 0.0, y: 0.1, w: 1.0, h: 0.8 },
              src_aspect: 16 / 9,
              speed: 1,
              area_share: 0.5,
              boost_db: 3,
              score: 0.85,
              mask: 'rect',
              border_color: '#E6B84C',
              ...tileMotionDefaults,
            },
            {
              shot_id: 'v1',
              source_id: 2,
              lane: 1,
              src_start: 2,
              src_end: 4,
              rect: { x: 0.5, y: 0, w: 0.5, h: 1 },
              crop: { x: 0.3, y: 0.0, w: 0.3, h: 1.0 },
              src_aspect: 16 / 9,
              speed: 1,
              area_share: 0.5,
              boost_db: 3,
              score: 0.8,
              mask: 'rect',
              border_color: '#E6B84C',
              ...tileMotionDefaults,
            },
          ],
        },
      ],
    }

    const onPos = vi.fn()
    const onLane = vi.fn()
    const { rerender, unmount } = render(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={0.5}
        onPositionChange={onPos}
        activeVideoLane={null}
        onActiveVideoLaneChange={onLane}
        visionMix={plan}
      />,
    )
    expect(screen.getByText('Vision mixer · 128 BPM · 1 cam')).toBeInTheDocument()
    expect(screen.getByTestId('vm-tile-v0')).toHaveStyle({ left: '0%', width: '100%' })
    const tileVideo = screen.getByTestId('vm-tile-v0').querySelector('video')
    expect(tileVideo?.playbackRate).toBeCloseTo(0.995, 3)
    // v0 audio tracks get +6 dB boost (~2.0 linear) while unshown shots stay unboosted
    expect(gains[0]?.value).toBeCloseTo(10 ** (6 / 20), 2)

    rerender(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={2.5}
        onPositionChange={onPos}
        activeVideoLane={null}
        onActiveVideoLaneChange={onLane}
        visionMix={plan}
      />,
    )
    expect(screen.getByText('Vision mixer · 128 BPM · 2 cams')).toBeInTheDocument()
    expect(screen.getByTestId('vm-tile-v0')).toHaveStyle({ left: '0%', width: '50%' })
    expect(screen.getByTestId('vm-tile-v0').firstElementChild).toHaveStyle({ width: '100%', height: '40%' })
    expect(screen.getByTestId('vm-tile-v1')).toHaveStyle({ left: '50%', width: '50%' })
    expect(screen.getByTestId('vm-tile-v1').firstElementChild).toHaveStyle({ width: '60%', height: '100%' })
    expect(gains[0]?.value).toBeCloseTo(10 ** (3 / 20), 2)

    // Pan-and-scan plan shows normal video label instead of Vision mixer badge
    rerender(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={0.5}
        onPositionChange={onPos}
        activeVideoLane={null}
        onActiveVideoLaneChange={onLane}
        visionMix={{ ...plan, filter_id: 'aspect-pan-scan' }}
      />,
    )
    expect(screen.getByText('Video 1: Cam 1')).toBeInTheDocument()

    // Creative masks: circle, rounded, bezier_l, and omitted mask/border_color fallback
    const baseTile = plan.segments[0]!.tiles[0]!
    rerender(
      <TimelinePreview
        doc={baseDoc}
        duration={8}
        nameOf={names}
        position={0.5}
        onPositionChange={onPos}
        activeVideoLane={null}
        onActiveVideoLaneChange={onLane}
        visionMix={{
          ...plan,
          segments: [
            {
              start: 0,
              end: 2,
              layout: 'pip',
              transition_in: '',
              transition_dur: 0,
              tiles: [
                {
                  ...baseTile,
                  shot_id: 'm1',
                  mask: 'circle',
                  border_color: '#6CB880',
                  rect_end: { x: 0.1, y: 0.1, w: 0.8, h: 0.8 },
                  crop_end: { x: 0.1, y: 0.1, w: 0.8, h: 0.8 },
                },
                {
                  ...baseTile,
                  shot_id: 'm2',
                  mask: 'rounded',
                  border_color: '',
                  rect_end: baseTile.rect,
                  crop_end: baseTile.crop,
                },
                { ...baseTile, shot_id: 'm3', mask: 'bezier_l', border_color: '#5C95B8' },
                { ...baseTile, shot_id: 'm4', mask: '', border_color: '' },
              ],
            },
          ],
        }}
      />,
    )
    // At position=0.5 of a 0..2 segment, rawU=0.25 and smoothstep u = 0.25^2 * (3 - 0.5) = 0.15625.
    const m1 = screen.getByTestId('vm-tile-m1')
    expect(m1).toHaveStyle({
      borderRadius: '9999px',
      left: '1.5625%',
      top: '1.5625%',
      width: '96.875%',
      height: '96.875%',
    })
    const m1Video = m1.querySelector('video')!
    const u = 0.25 * 0.25 * (3 - 2 * 0.25)
    const expCropX = baseTile.crop.x + (0.1 - baseTile.crop.x) * u
    const expCropY = baseTile.crop.y + (0.1 - baseTile.crop.y) * u
    const expCropW = baseTile.crop.w + (0.8 - baseTile.crop.w) * u
    const expCropH = baseTile.crop.h + (0.8 - baseTile.crop.h) * u
    expect(m1Video).toHaveStyle({
      width: `${100 / expCropW}%`,
      height: `${100 / expCropH}%`,
      left: `${-(expCropX / expCropW) * 100}%`,
      top: `${-(expCropY / expCropH) * 100}%`,
    })
    // Identical rect_end/crop_end produces zero drift.
    expect(screen.getByTestId('vm-tile-m2')).toHaveStyle({
      borderRadius: '10px',
      left: `${baseTile.rect.x * 100}%`,
      top: `${baseTile.rect.y * 100}%`,
      width: `${baseTile.rect.w * 100}%`,
      height: `${baseTile.rect.h * 100}%`,
    })
    expect(screen.getByTestId('vm-tile-m3').style.clipPath).toContain('polygon(')
    expect(screen.getByTestId('vm-tile-m4')).toBeInTheDocument()

    unmount()
    vi.unstubAllGlobals()
  })
})
