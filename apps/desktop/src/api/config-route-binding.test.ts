// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getHermesConfigRecord,
  peekConfigReadOrigin,
  retainConfigReadOrigin,
  saveHermesConfig,
  setApiRequestConnection,
  setApiRequestProfile,
  STARTUP_REQUEST_TIMEOUT_MS
} from '@/hermes'
import type { HermesConfigRecord } from '@/types/hermes'

describe('config read/write route binding', () => {
  let api: ReturnType<typeof vi.fn>

  beforeEach(() => {
    api = vi.fn(async (request: { method?: string }) =>
      request.method === 'PUT' ? { ok: true } : { model: 'from-read' }
    )
    Object.defineProperty(window, 'hermesDesktop', {
      configurable: true,
      value: { api }
    })
    setApiRequestConnection(null)
    setApiRequestProfile(null)
  })

  afterEach(() => {
    setApiRequestConnection(null)
    setApiRequestProfile(null)
    vi.restoreAllMocks()
    Reflect.deleteProperty(window, 'hermesDesktop')
  })

  it('config record read from A cannot be written to B after primary changes', async () => {
    setApiRequestConnection('connection-a')
    setApiRequestProfile('default')

    const record = await getHermesConfigRecord()

    expect(peekConfigReadOrigin(record)).toEqual({ connectionId: 'connection-a', profile: 'default' })
    expect(api).toHaveBeenCalledWith(
      expect.objectContaining({ connectionId: 'connection-a', path: '/api/config', profile: 'default' })
    )

    setApiRequestConnection('connection-b')
    await saveHermesConfig(record)

    const puts = api.mock.calls.filter(call => call[0].method === 'PUT')

    expect(puts).toHaveLength(1)
    expect(puts[0][0]).toEqual(
      expect.objectContaining({
        connectionId: 'connection-a',
        method: 'PUT',
        path: '/api/config',
        profile: 'default'
      })
    )
    expect(puts.filter(call => call[0].connectionId === 'connection-b')).toHaveLength(0)
  })

  it('keeps delayed reads and derived writes isolated for the same profile on two gateways', async () => {
    const readA = Promise.withResolvers<HermesConfigRecord>()
    const readB = Promise.withResolvers<HermesConfigRecord>()
    api.mockReturnValueOnce(readA.promise)
    api.mockReturnValueOnce(readB.promise)

    const ownerA = Object.freeze({ connectionId: 'connection-a', profile: 'worker' })
    const ownerB = Object.freeze({ connectionId: 'connection-b', profile: 'worker' })
    const pendingA = getHermesConfigRecord(ownerA)
    const pendingB = getHermesConfigRecord(ownerB)
    setApiRequestConnection('unrelated-gateway')
    setApiRequestProfile('unrelated-profile')

    readB.resolve({ model: 'model-b' })
    const recordB = await pendingB
    await saveHermesConfig(retainConfigReadOrigin({ ...recordB, model: 'updated-b' }, recordB))
    readA.resolve({ model: 'model-a' })
    const recordA = await pendingA
    await saveHermesConfig(retainConfigReadOrigin({ ...recordA, model: 'updated-a' }, recordA))

    expect(api.mock.calls.map(([request]) => request)).toEqual([
      { ...ownerA, priority: 'foreground', path: '/api/config', timeoutMs: STARTUP_REQUEST_TIMEOUT_MS },
      { ...ownerB, priority: 'foreground', path: '/api/config', timeoutMs: STARTUP_REQUEST_TIMEOUT_MS },
      {
        ...ownerB,
        priority: 'foreground',
        path: '/api/config',
        method: 'PUT',
        body: { config: { model: 'updated-b' } }
      },
      {
        ...ownerA,
        priority: 'foreground',
        path: '/api/config',
        method: 'PUT',
        body: { config: { model: 'updated-a' } }
      }
    ])
  })

  it('passes STARTUP_REQUEST_TIMEOUT_MS and coalesces concurrent identical config record reads while preserving bound origins', async () => {
    setApiRequestConnection('connection-a')
    setApiRequestProfile('default')

    const first = Promise.withResolvers<HermesConfigRecord>()
    const fullDefaults = Promise.withResolvers<HermesConfigRecord>()
    const workerRaw = Promise.withResolvers<HermesConfigRecord>()
    const afterSettle = Promise.withResolvers<HermesConfigRecord>()

    api
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(fullDefaults.promise)
      .mockReturnValueOnce(workerRaw.promise)
      .mockRejectedValueOnce(new Error('Timed out connecting to Hermes backend after 60000ms'))
      .mockReturnValueOnce(afterSettle.promise)

    const pending1 = getHermesConfigRecord(undefined, { includeDefaults: false })
    const pending2 = getHermesConfigRecord(undefined, { includeDefaults: false })

    expect(api).toHaveBeenCalledTimes(1)
    expect(api).toHaveBeenLastCalledWith({
      connectionId: 'connection-a',
      path: '/api/config?include_defaults=false',
      profile: 'default',
      timeoutMs: STARTUP_REQUEST_TIMEOUT_MS
    })

    // Distinct path (includeDefaults=true) and distinct scope/priority never coalesce into the raw ambient read.
    const pendingFull = getHermesConfigRecord()
    const pendingWorker = getHermesConfigRecord('worker', { includeDefaults: false })
    expect(api).toHaveBeenCalledTimes(3)

    first.resolve({ display: { language: 'en' } })
    fullDefaults.resolve({ model: 'full' })
    workerRaw.resolve({ display: { language: 'vi' } })

    const [record1, record2, fullRecord, workerRecord] = await Promise.all([
      pending1,
      pending2,
      pendingFull,
      pendingWorker
    ])

    expect(record1).toEqual({ display: { language: 'en' } })
    expect(record2).toEqual({ display: { language: 'en' } })
    expect(peekConfigReadOrigin(record1)).toEqual({ connectionId: 'connection-a', profile: 'default' })
    expect(peekConfigReadOrigin(record2)).toEqual({ connectionId: 'connection-a', profile: 'default' })
    expect(peekConfigReadOrigin(fullRecord)).toEqual({ connectionId: 'connection-a', profile: 'default' })
    expect(peekConfigReadOrigin(workerRecord)).toEqual({
      connectionId: 'connection-a',
      priority: 'foreground',
      profile: 'worker'
    })

    // A rejected read cleans up its in-flight slot so the next retry issues a fresh backend request.
    const failing1 = getHermesConfigRecord(undefined, { includeDefaults: false })
    const failing2 = getHermesConfigRecord(undefined, { includeDefaults: false })
    expect(api).toHaveBeenCalledTimes(4)
    await expect(failing1).rejects.toThrow('Timed out connecting to Hermes backend')
    await expect(failing2).rejects.toThrow('Timed out connecting to Hermes backend')

    const retry = getHermesConfigRecord(undefined, { includeDefaults: false })
    expect(api).toHaveBeenCalledTimes(5)
    afterSettle.resolve({ display: { language: 'ja' } })
    await expect(retry).resolves.toEqual({ display: { language: 'ja' } })
  })
})
