import { afterEach, describe, expect, it, vi } from 'vitest'

import { setApiRequestConnection, setApiRequestProfile } from '@/hermes'

import {
  executePluginRead,
  isPluginRouteBackoffError,
  PLUGIN_ROUTE_BACKOFF_CODE,
  resetPluginReadThrottle
} from './plugin-read-throttle'

describe('plugin-read-throttle', () => {
  afterEach(() => {
    resetPluginReadThrottle()
    setApiRequestConnection(null)
    setApiRequestProfile(null)
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('coalesces concurrent identical GET calls per (scope, pluginId, suffix)', async () => {
    let resolveBoard: (value: { ok: boolean }) => void = () => undefined

    const run = vi.fn(
      () =>
        new Promise<{ ok: boolean }>(resolve => {
          resolveBoard = resolve
        })
    )

    const p1 = executePluginRead('local\ndefault', 'radar', '/board.json', 'GET', run)
    const p2 = executePluginRead('local\ndefault', 'radar', '/board.json', 'GET', run)
    const p3 = executePluginRead('local\ndefault', 'radar', '/board.json', 'get', run)

    expect(run).toHaveBeenCalledTimes(1)
    resolveBoard({ ok: true })

    await expect(Promise.all([p1, p2, p3])).resolves.toEqual([{ ok: true }, { ok: true }, { ok: true }])

    // Subsequent GET after settlement executes a fresh call
    const runNext = vi.fn(async () => ({ ok: true, seq: 2 }))
    await expect(executePluginRead('local\ndefault', 'radar', '/board.json', 'GET', runNext)).resolves.toEqual({
      ok: true,
      seq: 2
    })
    expect(runNext).toHaveBeenCalledTimes(1)
  })

  it('applies 5s -> 10s -> 20s -> 30s capped exponential backoff with jitter on timeouts and 502/503/504', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-11-29T00:00:00Z'))
    vi.spyOn(Math, 'random').mockReturnValue(0.5) // neutral 1.0x jitter factor

    const timeoutErr = new Error('Timed out connecting to Hermes backend after 30000ms')
    const err503 = Object.assign(new Error('Service Unavailable'), { status: 503 })
    const err504 = Object.assign(new Error('Gateway Timeout'), { statusCode: 504 })
    const err502 = new Error('HTTP 502 Bad Gateway')

    const expectedDelays = [5_000, 10_000, 20_000, 30_000, 30_000]
    const failures = [timeoutErr, err503, err504, err502, timeoutErr]

    for (let i = 0; i < failures.length; i += 1) {
      const failingRun = vi.fn(async () => {
        throw failures[i]
      })

      await expect(executePluginRead('s1', 'crew', '/board.json', 'GET', failingRun)).rejects.toThrow()
      expect(failingRun).toHaveBeenCalledTimes(1)

      // Suppressed locally inside cooldown without invoking run()
      const suppressedRun = vi.fn(async () => ({ ok: true }))
      let caught: unknown

      try {
        await executePluginRead('s1', 'crew', '/board.json', 'GET', suppressedRun)
      } catch (err) {
        caught = err
      }

      expect(suppressedRun).not.toHaveBeenCalled()
      expect(isPluginRouteBackoffError(caught)).toBe(true)
      expect((caught as { code?: string }).code).toBe(PLUGIN_ROUTE_BACKOFF_CODE)

      // Healthy sibling route / plugin remains completely unthrottled
      const healthyRun = vi.fn(async () => ({ radar: 'ok' }))
      await expect(executePluginRead('s1', 'radar', '/board.json', 'GET', healthyRun)).resolves.toEqual({
        radar: 'ok'
      })
      expect(healthyRun).toHaveBeenCalledTimes(1)

      // Advance just before cooldown expiry -> still throttled
      await vi.advanceTimersByTimeAsync(expectedDelays[i] - 1)
      await expect(executePluginRead('s1', 'crew', '/board.json', 'GET', suppressedRun)).rejects.toMatchObject({
        code: PLUGIN_ROUTE_BACKOFF_CODE
      })
      expect(suppressedRun).not.toHaveBeenCalled()

      // Advance past cooldown expiry -> next attempt allowed
      await vi.advanceTimersByTimeAsync(1)
    }
  })

  it('does not back off on 4xx errors and resets ladder on 200 OK, bypassBackoff, POST mutation, or scope change', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-11-29T00:00:00Z'))
    vi.spyOn(Math, 'random').mockReturnValue(0.5)

    // 404 client error never triggers backoff
    const err404 = Object.assign(new Error('Card not found'), { status: 404 })
    await expect(
      executePluginRead('s1', 'crew', '/card/missing.json', 'GET', async () => {
        throw err404
      })
    ).rejects.toThrow('Card not found')
    const immediateRetry = vi.fn(async () => ({ found: true }))
    await expect(executePluginRead('s1', 'crew', '/card/missing.json', 'GET', immediateRetry)).resolves.toEqual({
      found: true
    })
    expect(immediateRetry).toHaveBeenCalledTimes(1)

    // Trigger 504 backoff on /board.json
    await expect(
      executePluginRead('s1', 'crew', '/board.json', 'GET', async () => {
        throw Object.assign(new Error('Gateway timeout'), { status: 504 })
      })
    ).rejects.toThrow('Gateway timeout')

    // bypassBackoff: true bypasses active cooldown and 200 OK resets consecutiveFailures to 0
    const manualRefresh = vi.fn(async () => ({ ok: true, manual: true }))
    await expect(
      executePluginRead('s1', 'crew', '/board.json', 'GET', manualRefresh, { bypassBackoff: true })
    ).resolves.toEqual({ ok: true, manual: true })
    expect(manualRefresh).toHaveBeenCalledTimes(1)

    // Next background poll immediately runs (cooldown cleared) and if it fails again, starts back at 5_000ms (step 1)
    await expect(
      executePluginRead('s1', 'crew', '/board.json', 'GET', async () => {
        throw new Error('Timed out connecting to Hermes backend')
      })
    ).rejects.toThrow()
    await vi.advanceTimersByTimeAsync(5_000)

    // Trigger another failure, then clear via POST mutation on same (scope, pluginId)
    await expect(
      executePluginRead('s1', 'crew', '/board.json', 'GET', async () => {
        throw new Error('Timed out connecting to Hermes backend')
      })
    ).rejects.toThrow()
    const postMutation = vi.fn(async () => ({ ack: true }))
    await expect(executePluginRead('s1', 'crew', '/ack/1', 'POST', postMutation)).resolves.toEqual({ ack: true })
    const postClearedPoll = vi.fn(async () => ({ board: 'fresh' }))
    await expect(executePluginRead('s1', 'crew', '/board.json', 'GET', postClearedPoll)).resolves.toEqual({
      board: 'fresh'
    })

    // Trigger failure and verify $apiRequestScope change resets backoff state
    setApiRequestProfile('coder')
    await expect(
      executePluginRead('\ncoder', 'radar', '/board.json', 'GET', async () => {
        throw new Error('ETIMEDOUT')
      })
    ).rejects.toThrow('ETIMEDOUT')
    setApiRequestProfile('reviewer')
    const afterScopeChange = vi.fn(async () => ({ ok: true }))
    await expect(executePluginRead('\ncoder', 'radar', '/board.json', 'GET', afterScopeChange)).resolves.toEqual({
      ok: true
    })
  })
})
