// @vitest-environment jsdom
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HermesConnection } from '@/global'
import type { SessionInfo } from '@/types/hermes'

// A cached pin is localStorage, not a click: replaying it at boot or after a
// connection rescope overwrote an unpin another client made meanwhile
// (#152798). Each case imports the stores fresh, so the pin set is seeded from
// storage exactly as a restarted app sees it.

const patch = vi.fn<(id: string, pinned: boolean, profile?: unknown) => Promise<{ ok: boolean }>>(() =>
  Promise.resolve({ ok: true })
)

vi.mock('@/hermes', () => ({
  setApiRequestProfile: () => {},
  setSessionPinnedRemote: (id: string, pinned: boolean, profile?: unknown) => patch(id, pinned, profile)
}))

const PIN_KEY = 'hermes.desktop.pinnedSessions'

const row = (id: string, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({ id, message_count: 1, source: 'cli', started_at: 0, title: id, ...extra }) as SessionInfo

const remote = (baseUrl: string, extra: Partial<HermesConnection> = {}): HermesConnection =>
  ({
    baseUrl,
    mode: 'remote',
    profile: 'default',
    token: 't',
    wsUrl: 'ws://x',
    ...extra
  }) as unknown as HermesConnection

const flush = () => Promise.resolve()

async function bootWithCachedPins(pins: string[]) {
  window.localStorage.setItem(PIN_KEY, JSON.stringify(pins))
  vi.resetModules()

  const layout = await import('@/store/layout')
  const session = await import('@/store/session')
  const sync = await import('./session-pin-sync')

  sync.watchSessionPins()
  await flush()

  return { ...layout, ...session, ...sync }
}

// The first import transforms the whole store graph; keep that cost out of
// the per-case timeout.
beforeAll(async () => {
  await import('./session-pin-sync')
}, 120_000)

beforeEach(() => {
  ;(globalThis as { window?: unknown }).window ??= {}
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {}
  window.localStorage.clear()
  patch.mockClear()
})

describe('cached pins at boot (#152798)', () => {
  it('does not PATCH pinned=true for a cached pin another client unpinned', async () => {
    const { $pinnedSessionIds, $sessions } = await bootWithCachedPins(['stale'])

    expect($pinnedSessionIds.get()).toEqual(['stale'])

    $sessions.set([row('stale', { pinned: false, profile: 'work' })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).toEqual([])
  })

  it('keeps a cached pin the server still has and adopts remote pins without echoing', async () => {
    const { $pinnedSessionIds, $sessions } = await bootWithCachedPins(['kept'])

    $sessions.set([row('kept', { pinned: true }), row('server-new', { pinned: true })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['kept', 'server-new'])
    expect(patch).not.toHaveBeenCalled()
  })

  it('still migrates a cached pin to a backend that predates the pinned flag', async () => {
    const { $pinnedSessionIds, $sessions } = await bootWithCachedPins(['legacy'])

    $sessions.set([row('legacy', { profile: 'work' })])
    await flush()

    expect(patch).toHaveBeenCalledWith('legacy', true, 'work')
    expect($pinnedSessionIds.get()).toEqual(['legacy'])
  })

  it('still pushes a pin the user makes before its row has loaded', async () => {
    const { $pinnedSessionIds, $sessions, pinSession } = await bootWithCachedPins([])

    pinSession('clicked')
    await flush()
    expect(patch).not.toHaveBeenCalled()

    // The first page predates the click.
    $sessions.set([row('clicked', { pinned: false })])
    await flush()

    expect(patch).toHaveBeenCalledWith('clicked', true, undefined)
    expect($pinnedSessionIds.get()).toEqual(['clicked'])
  })

  it('unpins a cached pin the user removes before its row loads', async () => {
    const { $pinnedSessionIds, $sessions, unpinSession } = await bootWithCachedPins(['gone'])

    unpinSession('gone')
    await flush()
    $sessions.set([row('gone', { pinned: true })])
    await flush()

    expect(patch).toHaveBeenCalledWith('gone', false, undefined)
    expect(patch).not.toHaveBeenCalledWith('gone', true, expect.anything())
    expect($pinnedSessionIds.get()).toEqual([])
  })

  it('settles a sidebar write over an unverified boot pin without issuing a duplicate PATCH', async () => {
    const { $pinnedSessionIds, $sessions, localPinToggleCount, settleRemotePinWrite } = await bootWithCachedPins([
      'boot-cached'
    ])
    const beforeCount = localPinToggleCount('boot-cached')

    settleRemotePinWrite(row('boot-cached', { pinned: false }), false)
    await flush()

    expect($pinnedSessionIds.get()).toEqual([])
    expect(patch).not.toHaveBeenCalled()
    expect(localPinToggleCount('boot-cached')).toBe(beforeCount)

    // Neither a pre-write stale page nor the settled page triggers a replay.
    $sessions.set([row('boot-cached', { pinned: true })])
    await flush()
    $sessions.set([row('boot-cached', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual([])
    expect(patch).not.toHaveBeenCalled()
  })
})

describe('cached pins after a connection rescope (#152798, #157222)', () => {
  it('cold-boots on a populated bare key and rescopes to a remote gateway without replaying either cache', async () => {
    const remoteUrl = 'https://agent4070-dashboard.example'
    window.localStorage.setItem(
      `${PIN_KEY}.remote.${encodeURIComponent(remoteUrl)}`,
      JSON.stringify(['shared-stale', 'shared-kept', 'remote-stale'])
    )

    const { $pinnedSessionIds, $sessions, setConnection } = await bootWithCachedPins([
      'bare-only-stale',
      'shared-stale',
      'shared-kept'
    ])

    expect($pinnedSessionIds.get()).toEqual(['bare-only-stale', 'shared-stale', 'shared-kept'])

    // Boot publishes local first, then activates the remote primary gateway.
    setConnection({ connectionId: 'local', mode: 'local', profile: 'default' } as unknown as HermesConnection)
    await flush()
    setConnection(remote(remoteUrl, { connectionId: 'agent4070' }))
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['shared-stale', 'shared-kept', 'remote-stale'])

    $sessions.set([
      row('bare-only-stale', { connection_id: 'agent4070', pinned: false }),
      row('shared-stale', { connection_id: 'agent4070', pinned: false }),
      row('shared-kept', { connection_id: 'agent4070', pinned: true }),
      row('remote-stale', { connection_id: 'agent4070', pinned: false })
    ])
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).toEqual(['shared-kept'])
  })

  it('does not PATCH the new gateway with its stale cached pins', async () => {
    window.localStorage.setItem(`${PIN_KEY}.remote.${encodeURIComponent('https://gw-b.example')}`, '["stale-b"]')

    const { $pinnedSessionIds, $sessions, setConnection } = await bootWithCachedPins([])

    setConnection(remote('https://gw-a.example'))
    await flush()
    setConnection(remote('https://gw-b.example'))
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['stale-b'])

    $sessions.set([row('stale-b', { pinned: false })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).toEqual([])
  })

  it('still pushes a pin the user makes on the new gateway', async () => {
    const { $pinnedSessionIds, $sessions, pinSession, setConnection } = await bootWithCachedPins([])

    setConnection(remote('https://gw-a.example'))
    await flush()
    $sessions.set([row('fresh', { pinned: false })])
    await flush()

    pinSession('fresh')
    await flush()

    expect(patch).toHaveBeenCalledWith('fresh', true, undefined)
    expect($pinnedSessionIds.get()).toEqual(['fresh'])
  })
})
