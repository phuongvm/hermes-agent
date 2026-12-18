// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setApiRequestConnection, setApiRequestProfile } from '@/api/client'
import { resetPluginReadThrottle } from '@/api/plugin-read-throttle'
import { pluginRest } from '@/api/plugins'
import { createPluginContext } from '@/contrib/plugin'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { reportConnectionSocket, retireConnectionSocket } from '@/store/connection-sockets'
import { $activeGatewayProfile, $profiles } from '@/store/profile'
import {
  $connection,
  $gatewayState,
  $selectedStoredSessionId,
  $sessions,
  _resetSessionOwnerHintsForTests,
  setSessionOwnerHint
} from '@/store/session'
import type { SessionInfo } from '@/types/hermes'

function row(id: string, connectionId: string, profile: string): SessionInfo {
  return {
    connection_id: connectionId,
    created_at: 1,
    id,
    message_count: 1,
    model: 'gpt-test',
    profile,
    title: id,
    updated_at: 2
  } as unknown as SessionInfo
}

describe('Option B bound plugin REST and dual-layer coalescer partitioning', () => {
  const originalDesktop = window.hermesDesktop
  const disposers: Array<() => void> = []

  beforeEach(() => {
    resetPluginReadThrottle()
    setApiRequestConnection(null)
    setApiRequestProfile(null)
    _resetSessionOwnerHintsForTests({ storage: true })

    $connection.set({
      authMode: 'native',
      baseUrl: 'http://127.0.0.1:8765',
      connectionId: 'local',
      isFullscreen: false,
      logs: [],
      mode: 'local',
      nativeOverlayWidth: 0,
      token: 'tok',
      windowButtonPosition: null,
      wsUrl: 'ws://127.0.0.1:8765/ws'
    })
    $gatewayState.set('open')
    $connectionsRegistry.set({
      connections: [
        { id: 'local', kind: 'local', label: 'Local', tokenPreview: null, tokenSet: false },
        {
          authMode: 'token',
          id: 'remote-1',
          kind: 'remote',
          label: 'Remote 1',
          tokenPreview: '••1',
          tokenSet: true,
          url: 'https://remote-1.example.test'
        }
      ],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    })
    $activeGatewayProfile.set('alpha')
    $profiles.set([
      { has_env: false, is_default: true, model: null, name: 'default', path: '/p/default', provider: null, skill_count: 0 },
      { has_env: false, is_default: false, model: null, name: 'alpha', path: '/p/alpha', provider: null, skill_count: 0 },
      { has_env: false, is_default: false, model: null, name: 'beta', path: '/p/beta', provider: null, skill_count: 0 }
    ])
    $sessions.set([
      row('sess-a', 'local', 'alpha'),
      row('sess-b', 'remote-1', 'beta')
    ])
    setSessionOwnerHint('sess-a', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    setSessionOwnerHint('sess-b', { connectionId: 'remote-1', mode: 'remote', profile: 'beta' })
  })

  afterEach(() => {
    while (disposers.length > 0) {
      disposers.pop()?.()
    }
    resetPluginReadThrottle()
    setApiRequestConnection(null)
    setApiRequestProfile(null)
    $selectedStoredSessionId.set(null)
    $sessions.set([])
    $connectionsRegistry.set(null)
    $connection.set(null)
    $gatewayState.set('idle')
    $activeGatewayProfile.set('default')
    $profiles.set([])
    _resetSessionOwnerHintsForTests({ storage: true })
    Object.defineProperty(window, 'hermesDesktop', {
      configurable: true,
      value: originalDesktop,
      writable: true
    })
  })

  it('pins (connectionId, profile) with zero ambient fallback and leaks zero internal partition fields onto window.hermesDesktop.api', async () => {
    const calls: Array<Record<string, unknown>> = []
    const api = vi.fn(async (req: Record<string, unknown>) => {
      calls.push(req)
      return { content: '# Hello' }
    })
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api }, writable: true })

    const remoteSocket = {}
    reportConnectionSocket(remoteSocket, 'remote-1', 'open')
    try {
      // Point ambient request scope at a completely different connection/profile to prove zero ambient fallback.
      setApiRequestConnection('local')
      setApiRequestProfile('default')
      $selectedStoredSessionId.set('sess-b')

      const ctx = createPluginContext('redline', fn => disposers.push(fn))
      const obs = ctx.reviewBinding!.observeFocused()
      const snap = obs.get()
      expect(snap.status).toBe('verified')
      if (snap.status !== 'verified') {return}

      const res = await snap.rest<{ content: string }>('/doc?path=README.md')
      expect(res).toEqual({ content: '# Hello' })
      expect(calls).toHaveLength(1)
      expect(calls[0]).toMatchObject({
        connectionId: 'remote-1',
        path: '/api/plugins/redline/doc?path=README.md',
        profile: 'beta'
      })
      expect('coalescePartition' in calls[0]).toBe(false)
      expect('partitionKey' in calls[0]).toBe(false)
      expect('revision' in calls[0]).toBe(false)
    } finally {
      retireConnectionSocket(remoteSocket)
    }
  })

  it('rejects revoked bindings synchronously before transport and post-await with typed ERR_REVIEW_BINDING_REVOKED (never 404)', async () => {
    const deferred = Promise.withResolvers<{ items: unknown[] }>()
    const api = vi.fn(() => deferred.promise)
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api }, writable: true })

    $selectedStoredSessionId.set('sess-a')
    const ctx = createPluginContext('redline', fn => disposers.push(fn))
    const obs = ctx.reviewBinding!.observeFocused()
    const snap = obs.get()
    expect(snap.status).toBe('verified')
    if (snap.status !== 'verified') {return}

    // Start an in-flight bound read under R1, then revoke R1 mid-flight by switching focus to sess-b.
    const inFlight = snap.rest('/recent?limit=32&session_id=sess-a')
    expect(api).toHaveBeenCalledTimes(1)

    const remoteSocket = {}
    reportConnectionSocket(remoteSocket, 'remote-1', 'open')
    try {
      $selectedStoredSessionId.set('sess-b')
      expect(obs.get().revision).not.toBe(snap.revision)

      // Post-await check must reject R1's completion as revoked once transport resolves.
      deferred.resolve({ items: [{ path: 'late.md' }] })
      let postAwaitErr: unknown
      try {
        await inFlight
      } catch (err) {
        postAwaitErr = err
      }
      expect(postAwaitErr).toBeInstanceOf(Error)
      expect((postAwaitErr as { code?: string }).code).toBe('ERR_REVIEW_BINDING_REVOKED')
      expect((postAwaitErr as { status?: number }).status).toBeUndefined()

      // Calling a revoked snapshot's rest() again rejects BEFORE transport (zero new api calls).
      let preDispatchErr: unknown
      try {
        await snap.rest('/doc?path=late.md')
      } catch (err) {
        preDispatchErr = err
      }
      expect(api).toHaveBeenCalledTimes(1)
      expect((preDispatchErr as { code?: string }).code).toBe('ERR_REVIEW_BINDING_REVOKED')
      expect((preDispatchErr as { status?: number }).status).toBeUndefined()
    } finally {
      retireConnectionSocket(remoteSocket)
    }
  })

  it('partitions BOTH executePluginRead and callApiCoalesced across A->B->A revisions while preserving same-revision and legacy coalescing', async () => {
    const flightR1 = Promise.withResolvers<{ rev: string }>()
    const flightR2 = Promise.withResolvers<{ rev: string }>()
    const flightLegacy = Promise.withResolvers<{ legacy: boolean }>()
    const calls: Array<Record<string, unknown>> = []

    const api = vi
      .fn()
      .mockImplementationOnce((req: Record<string, unknown>) => {
        calls.push(req)
        return flightR1.promise
      })
      .mockImplementationOnce((req: Record<string, unknown>) => {
        calls.push(req)
        return flightR2.promise
      })
      .mockImplementationOnce((req: Record<string, unknown>) => {
        calls.push(req)
        return flightLegacy.promise
      })
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api }, writable: true })

    const remoteSocket = {}
    reportConnectionSocket(remoteSocket, 'remote-1', 'open')
    try {
      $selectedStoredSessionId.set('sess-a')
      const ctx = createPluginContext('redline', fn => disposers.push(fn))
      const obs = ctx.reviewBinding!.observeFocused()
      const snapR1 = obs.get()
      expect(snapR1.status).toBe('verified')
      if (snapR1.status !== 'verified') {return}

      // 1. Dispatch bound GET under R1 (stays in flight).
      const pR1 = snapR1.rest<{ rev: string }>('/doc?path=shared.md')
      expect(api).toHaveBeenCalledTimes(1)

      // 2. Focus transitions A -> B -> A producing a new revision R2 for the EXACT same (local, alpha, path).
      $selectedStoredSessionId.set('sess-b')
      expect(obs.get().status).toBe('verified')
      $selectedStoredSessionId.set('sess-a')
      const snapR2 = obs.get()
      expect(snapR2.status).toBe('verified')
      if (snapR2.status !== 'verified') {return}
      expect(snapR2.revision).not.toBe(snapR1.revision)

      // 3. Dispatch two concurrent bound GETs under R2 while R1 is STILL in flight:
      // R2 must NOT join R1 in either executePluginRead or callApiCoalesced (api call #2),
      // and the two R2 calls MUST coalesce with each other (still 2 calls total, not 3).
      const pR2a = snapR2.rest<{ rev: string }>('/doc?path=shared.md')
      const pR2b = snapR2.rest<{ rev: string }>('/doc?path=shared.md')
      expect(api).toHaveBeenCalledTimes(2)

      // 4. Legacy pluginRest for the same route also stays partitioned from bound R2 and coalesces with itself.
      const legA = pluginRest<{ legacy: boolean }>('redline', '/doc?path=shared.md')
      const legB = pluginRest<{ legacy: boolean }>('redline', '/doc?path=shared.md')
      expect(api).toHaveBeenCalledTimes(3)

      // Zero internal wire fields on any transport call.
      for (const call of calls) {
        expect('coalescePartition' in call).toBe(false)
        expect('partitionKey' in call).toBe(false)
      }

      flightR2.resolve({ rev: 'R2-fresh' })
      expect(await Promise.all([pR2a, pR2b])).toEqual([{ rev: 'R2-fresh' }, { rev: 'R2-fresh' }])

      flightR1.resolve({ rev: 'R1-stale' })
      await expect(pR1).rejects.toMatchObject({ code: 'ERR_REVIEW_BINDING_REVOKED' })

      flightLegacy.resolve({ legacy: true })
      expect(await Promise.all([legA, legB])).toEqual([{ legacy: true }, { legacy: true }])
    } finally {
      retireConnectionSocket(remoteSocket)
    }
  })
})
