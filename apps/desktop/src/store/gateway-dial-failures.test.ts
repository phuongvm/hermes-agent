// @vitest-environment jsdom
import { GatewayTransportError } from '@hermes/shared'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HermesConnection } from '@/global'
import { HermesGateway } from '@/hermes'
import { TimeoutError } from '@/lib/with-timeout'

vi.mock('@/store/session-states', () => ({
  reconcileBusyStatesOnReconnect: vi.fn(),
  resetRouteOwnedTileRuntimeBindings: vi.fn(),
  resetTileRuntimeBindings: vi.fn()
}))

import { $connectionsRegistry } from './connection-registry-state'
import {
  closeSecondaryGateways,
  configureGatewayRegistry,
  ensureGatewayForAgent,
  openGatewayForAgent,
  requestGatewayForAgent,
  retainGatewayForAgent,
  setPrimaryGateway,
  setPrimaryGatewayConnection
} from './gateway'
import { connectionStallParked, isStalledDialError, parkStalledSecondary } from './gateway-dial-failures'
import { liveSecondaryConnectionIds } from './gateway-live-secondaries'
import { startPersistentGateways } from './gateway-persistence'
import { gatewayState } from './gateway-registry-state'

// Synthetic WebSocket whose reachability per URL host can be toggled between
// blackhole (hangs in CONNECTING until JsonRpcGatewayClient's 15s open deadline),
// refused (fires error + 1006 close in 1ms), and healthy (opens + sends gateway.ready).
class ControlledSocket extends EventTarget {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: ControlledSocket[] = []
  static hostMode = new Map<string, 'blackhole' | 'open' | 'refused'>()
  readyState = ControlledSocket.CONNECTING

  constructor(readonly url: string) {
    super()
    ControlledSocket.instances.push(this)
    const host = new URL(url).hostname
    const mode = ControlledSocket.hostMode.get(host) ?? 'open'

    if (mode === 'open') {
      setTimeout(() => {
        if (this.readyState !== ControlledSocket.CONNECTING) {
          return
        }

        this.readyState = ControlledSocket.OPEN
        this.dispatchEvent(new Event('open'))
        this.dispatchEvent(
          new MessageEvent('message', {
            data: JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'gateway.ready', payload: {} } })
          })
        )
      }, 1)
    } else if (mode === 'refused') {
      setTimeout(() => {
        if (this.readyState !== ControlledSocket.CONNECTING) {
          return
        }

        this.dispatchEvent(new Event('error'))
        this.readyState = ControlledSocket.CLOSED
        this.dispatchEvent(new CloseEvent('close', { code: 1006 }))
      }, 1)
    }
    // 'blackhole': never fires open/error/close until the client's 15s deadline closes it.
  }

  send(_data: string): void {}

  close(): void {
    if (this.readyState === ControlledSocket.CLOSED) {
      return
    }

    this.readyState = ControlledSocket.CLOSED
    this.dispatchEvent(new CloseEvent('close', { code: 1000 }))
  }
}

const HP_PROFILES = ['default', 'coder', 'researcher', 'reviewer', 'leader', 'qa', 'designer'] as const

function remoteDescriptor(connectionId: string, profile: string): HermesConnection {
  return {
    connectionId,
    profile,
    mode: 'remote',
    authMode: 'token',
    token: 'synthetic-token',
    wsUrl: `wss://${connectionId}.invalid/api/ws?profile=${profile}`,
    baseUrl: `https://${connectionId}.invalid`,
    registryScoped: true,
    isFullscreen: false,
    nativeOverlayWidth: 0,
    logs: [],
    windowButtonPosition: null
  }
}

let primary: HermesGateway
let stopKeeper: (() => void) | null = null
const getConnectionFor = vi.fn(async ({ connectionId, profile }: { connectionId: string; profile: string }) =>
  remoteDescriptor(connectionId, profile)
)

beforeEach(async () => {
  vi.useFakeTimers()
  vi.spyOn(Math, 'random').mockReturnValue(0.5)
  vi.spyOn(console, 'error').mockImplementation(() => undefined)
  vi.spyOn(console, 'warn').mockImplementation(() => undefined)
  vi.stubGlobal('WebSocket', ControlledSocket)
  ControlledSocket.instances = []
  ControlledSocket.hostMode.clear()
  ControlledSocket.hostMode.set('local.invalid', 'open')
  ControlledSocket.hostMode.set('hp-15s.invalid', 'blackhole')

  getConnectionFor
    .mockReset()
    .mockImplementation(async ({ connectionId, profile }) => remoteDescriptor(connectionId, profile))

  configureGatewayRegistry({
    activeConnectionId: () => 'local',
    foregroundScopes: () => new Set(),
    onEvent: vi.fn()
  })

  primary = new HermesGateway()
  const openingPrimary = primary.connect('wss://local.invalid/api/ws')
  await vi.advanceTimersByTimeAsync(2)
  await openingPrimary
  setPrimaryGateway(primary, 'default')
  setPrimaryGatewayConnection({ connectionId: 'local', mode: 'local' })

  Object.defineProperty(window, 'hermesDesktop', {
    configurable: true,
    value: {
      probeLocalBackend: vi.fn(async () => ({ bootstrapNeeded: false })),
      getConnectionFor,
      getGatewayWsUrlFor: vi.fn(
        async ({ connectionId, profile }: { connectionId: string; profile: string }) =>
          `wss://${connectionId}.invalid/api/ws?profile=${profile}`
      )
    }
  })

  $connectionsRegistry.set({
    version: 2,
    primary: 'local',
    secureTokenStorage: true,
    connections: [
      { id: 'local', kind: 'local', label: 'This device', tokenSet: false, tokenPreview: null },
      { id: 'hp-15s', kind: 'remote', label: 'HP-15s', tokenSet: true, tokenPreview: null }
    ]
  })
})

afterEach(() => {
  stopKeeper?.()
  stopKeeper = null
  closeSecondaryGateways()
  primary.close()
  setPrimaryGateway(null)
  setPrimaryGatewayConnection(null)
  $connectionsRegistry.set(null)
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  vi.clearAllTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('isStalledDialError classification', () => {
  it('classifies WebSocket open deadline and backend/profile connect timeouts as stalled dials', () => {
    expect(
      isStalledDialError(new Error('Could not connect to Hermes gateway (no WebSocket open within 15000 ms)'))
    ).toBe(true)
    expect(
      isStalledDialError(
        new GatewayTransportError(
          'unreachable',
          'Could not connect to Hermes gateway (no WebSocket open within 15000 ms)'
        )
      )
    ).toBe(true)
    expect(isStalledDialError(new Error('Timed out connecting to Hermes backend after 15000ms'))).toBe(true)
    expect(
      isStalledDialError(
        new Error("Error invoking remote method 'hermes:connection:for': Error: Timed out connecting to Hermes backend")
      )
    ).toBe(true)
    expect(isStalledDialError(new Error('Timed out connecting to profile "coder"'))).toBe(true)
    expect(isStalledDialError(new TimeoutError('Timed out connecting to profile "default"'))).toBe(true)
    expect(isStalledDialError(new Error('Local backend start timed out while waiting for a free slot.'))).toBe(true)
  })

  it('keeps fast transport errors out of the stalled-dial budget', () => {
    expect(isStalledDialError(new Error('ECONNREFUSED'))).toBe(false)
    expect(isStalledDialError(new Error('ECONNRESET'))).toBe(false)
    expect(isStalledDialError(new Error('socket closed before open'))).toBe(false)
    expect(
      isStalledDialError(
        new GatewayTransportError('unreachable', 'Could not connect to Hermes gateway (WebSocket error before open)')
      )
    ).toBe(false)
    expect(
      isStalledDialError(
        new GatewayTransportError(
          'unreachable',
          'Could not connect to Hermes gateway (WebSocket closed during handshake: code 1006)'
        )
      )
    ).toBe(false)
    expect(
      isStalledDialError(
        new GatewayTransportError('unreachable', 'Hermes gateway connection closed before protocol readiness')
      )
    ).toBe(false)
  })
})

describe('connection-level stall parking for unreachable remote hosts (conn:hp-15s::*)', () => {
  it('parks conn:hp-15s::default after 3 WebSocket open timeouts instead of redialing forever', async () => {
    stopKeeper = startPersistentGateways()

    // Across 2 minutes, an unparked secondary would burn 7+ 15s WebSocket open timeouts;
    // with WebSocket open timeouts recognized as stalled dials, it parks after 3 and retries at most once on the 60s keeper cadence.
    await vi.advanceTimersByTimeAsync(55_000)

    const hpSockets = () => ControlledSocket.instances.filter(socket => socket.url.includes('hp-15s.invalid'))
    expect(hpSockets()).toHaveLength(3)

    const defaultEntry = gatewayState().secondaries.get('conn:hp-15s::default')
    expect(defaultEntry?.wantOpen).toBe(false)
    expect(defaultEntry?.stallRetryAt).not.toBeNull()
  })

  it('suppresses sibling background fan-out when another scope on the same connectionId is already stall-parked, while preserving foreground opens', async () => {
    ControlledSocket.hostMode.set('hp-15s.invalid', 'open')
    const initial = openGatewayForAgent('hp-15s', 'default')
    await vi.advanceTimersByTimeAsync(5)
    await initial

    const defaultEntry = gatewayState().secondaries.get('conn:hp-15s::default')!
    defaultEntry.gateway.close()
    await vi.advanceTimersByTimeAsync(5)
    parkStalledSecondary(defaultEntry)
    expect(defaultEntry.wantOpen).toBe(false)
    expect(defaultEntry.stallRetryAt).not.toBeNull()

    ControlledSocket.hostMode.set('hp-15s.invalid', 'blackhole')
    const hpSockets = () => ControlledSocket.instances.filter(socket => socket.url.includes('hp-15s.invalid'))
    const beforePolls = hpSockets().length

    // Advance 20s so per-failure reconnectBackoffDelayMs (15s cap) has expired, while the 60s stall-park is active.
    await vi.advanceTimersByTimeAsync(20_000)
    expect(connectionStallParked({ connectionId: 'hp-15s', scope: 'conn:hp-15s::coder' })).toBe(true)

    // Background polls, prewarms, and retains across all 6 sibling profiles must NOT fan out 15s dials.
    for (const profile of HP_PROFILES.slice(1)) {
      const req = requestGatewayForAgent('hp-15s', profile, 'projects.list').then(
        () => null,
        (err: unknown) => err
      )
      const warm = openGatewayForAgent('hp-15s', profile).then(
        () => null,
        (err: unknown) => err
      )
      const hold = retainGatewayForAgent('hp-15s', profile).then(
        () => null,
        (err: unknown) => err
      )
      await vi.advanceTimersByTimeAsync(16_000)
      expect(await req).toBeInstanceOf(Error)
      expect(await warm).toBeInstanceOf(Error)
      expect(await hold).toBeInstanceOf(Error)
    }

    expect(hpSockets().length - beforePolls).toBe(0)

    // Explicit foreground / wake open still dials immediately when the user clicks an agent on hp-15s.
    ControlledSocket.hostMode.set('hp-15s.invalid', 'open')
    const activating = ensureGatewayForAgent('hp-15s', 'coder')
    await vi.advanceTimersByTimeAsync(10)
    expect(await activating).toBe(true)
    expect(liveSecondaryConnectionIds().has('hp-15s')).toBe(true)

    // Once coder proves hp-15s is reachable again, the stall-parked default route wakes and reconnects too.
    await vi.advanceTimersByTimeAsync(2_000)
    await vi.dynamicImportSettled()
    await vi.advanceTimersByTimeAsync(10)
    expect(defaultEntry.stallRetryAt).toBeNull()
    expect(defaultEntry.gateway.connectionState).toBe('open')
  })

  it('caps 7 dropping profiles of conn:hp-15s to one connection stall budget (3 × 15s, not 7 × 3 × 15s)', async () => {
    ControlledSocket.hostMode.set('hp-15s.invalid', 'open')

    for (const profile of HP_PROFILES) {
      const opening = openGatewayForAgent('hp-15s', profile)
      await vi.advanceTimersByTimeAsync(5)
      await opening
    }

    const beforeOutage = ControlledSocket.instances.filter(socket => socket.url.includes('hp-15s.invalid')).length
    expect(beforeOutage).toBe(HP_PROFILES.length)

    // Host goes dark (blackhole) and all 7 open sockets drop together.
    ControlledSocket.hostMode.set('hp-15s.invalid', 'blackhole')
    for (const socket of ControlledSocket.instances.filter(instance => instance.url.includes('hp-15s.invalid'))) {
      socket.close()
    }

    // Across 3 full minutes of virtual time with no keeper running, all 7 ladders together must spend
    // only the connection's 3-dial stall budget — never 7 × 3 = 21 timeouts.
    await vi.advanceTimersByTimeAsync(180_000)

    const outageDials =
      ControlledSocket.instances.filter(socket => socket.url.includes('hp-15s.invalid')).length - beforeOutage
    expect(outageDials).toBe(3)

    for (const profile of HP_PROFILES) {
      const entry = gatewayState().secondaries.get(`conn:hp-15s::${profile}`)
      expect(entry?.wantOpen, profile).toBe(false)
      expect(entry?.stallRetryAt, profile).not.toBeNull()
    }
  })

  it('runs a single keeper probe per slow-retry window across 7 stall-parked profiles and wakes siblings on recovery', async () => {
    ControlledSocket.hostMode.set('hp-15s.invalid', 'open')
    stopKeeper = startPersistentGateways()
    await vi.advanceTimersByTimeAsync(10)

    for (const profile of HP_PROFILES.slice(1)) {
      const opening = openGatewayForAgent('hp-15s', profile)
      await vi.advanceTimersByTimeAsync(5)
      await opening
    }

    const hpSockets = () => ControlledSocket.instances.filter(socket => socket.url.includes('hp-15s.invalid'))
    const beforeOutage = hpSockets().length
    expect(beforeOutage).toBe(HP_PROFILES.length)

    // Host goes dark and all 7 sockets drop.
    ControlledSocket.hostMode.set('hp-15s.invalid', 'blackhole')
    for (const socket of hpSockets()) {
      socket.close()
    }

    // Initial stall-park budget: 3 × 15s = 45s (+ jittered rungs) < 55s.
    await vi.advanceTimersByTimeAsync(55_000)
    expect(hpSockets().length - beforeOutage).toBe(3)

    // First slow-retry window (~60s later): keeper probes ONCE with default, fails after 15s, and re-parks all 7.
    await vi.advanceTimersByTimeAsync(90_000)
    expect(hpSockets().length - beforeOutage).toBe(4)

    // Host recovers before the next slow-retry window (~120s): keeper reconnects default, which wakes the 6 siblings.
    ControlledSocket.hostMode.set('hp-15s.invalid', 'open')
    await vi.advanceTimersByTimeAsync(150_000)
    await vi.dynamicImportSettled()
    await vi.advanceTimersByTimeAsync(3_000)

    for (const profile of HP_PROFILES) {
      const entry = gatewayState().secondaries.get(`conn:hp-15s::${profile}`)
      expect(entry?.gateway.connectionState, profile).toBe('open')
      expect(entry?.stallRetryAt, profile).toBeNull()
    }
  })
})
