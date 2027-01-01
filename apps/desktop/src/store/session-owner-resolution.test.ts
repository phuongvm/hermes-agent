// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $connectionsRegistry } from './connections'
import { $focusedAgentOwner } from './focused-agent'
import { $profiles } from './profile'
import {
  $corruptSessionStores,
  $cronSessions,
  $messagingSessions,
  $selectedStoredSessionId,
  $sessionProfilesTruncated,
  $sessions,
  $unlistedSessionOwnerRows,
  _resetSessionOwnerHintsForTests,
  getSessionOwnerHints,
  ownerLookupSessionRows,
  sessionMatchesStoredId,
  setSessionOwnerHint
} from './session'
import {
  ambientGatewayOwnsEverySession,
  assertSessionOwnerResolved,
  sessionOwnerIsKnown,
  unresolvedSessionOwnerError
} from './session-owner-resolution'
import {
  deleteRuntimeSessionOwner,
  recordRuntimeSessionEventScope,
  runtimeSessionOwner
} from './session-runtime-owners'

const registry = (...ids: string[]) =>
  ({
    connections: ids.map(id => ({ id })),
    lastUsed: ids[0] ?? null,
    launchMode: 'primary',
    primary: ids[0] ?? null
  }) as never

beforeEach(() => {
  $connectionsRegistry.set(null)
  $profiles.set([])
})

afterEach(() => {
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
})

describe('session evidence for review binding', () => {
  const id = 'review-scope'
  const owner = { connectionId: 'local', profile: 'alpha' }
  const row = (profile: string, connection = 'local', stored = id) =>
    ({ connection_id: connection, id: stored, profile }) as ReturnType<typeof $sessions.get>[number]

  beforeEach(() => {
    $connectionsRegistry.set(registry('local', 'other'))
    $selectedStoredSessionId.set(id)
    $sessions.set([row('alpha')])
    setSessionOwnerHint(id, owner)
  })

  afterEach(() => {
    $selectedStoredSessionId.set(null)
    $sessions.set([])
    $corruptSessionStores.set([])
    $sessionProfilesTruncated.set({})
    deleteRuntimeSessionOwner('rt-review')
    $cronSessions.set([])
    $messagingSessions.set([])
    $unlistedSessionOwnerRows.set([])
    _resetSessionOwnerHintsForTests({ storage: true })
  })

  it.each(['recent', 'cron', 'messaging'] as const)(
    'reveals an alias conflict in %s independently of a fixed hint',
    slice => {
      const rows = { cron: $cronSessions, messaging: $messagingSessions, recent: $sessions }[slice]
      const original = rows.get()
      const matching = () => ownerLookupSessionRows().filter(candidate => sessionMatchesStoredId(candidate, id))
      expect(matching()).toHaveLength(1)
      expect($focusedAgentOwner.get()).toEqual(owner)
      rows.set([...original, { ...row('alpha', 'other', 'compressed'), _lineage_ids: [id] }])
      expect(matching().map(candidate => candidate.connection_id)).toEqual(['local', 'other'])
      expect(getSessionOwnerHints(id)).toHaveLength(1)
      expect($focusedAgentOwner.get()).toEqual(owner)
      rows.set(original)
      expect(matching()).toHaveLength(1)
      expect(getSessionOwnerHints(id)).toHaveLength(1)
    }
  )

  it('the receiving socket identifies its own runtime, not coverage of the other sources', () => {
    recordRuntimeSessionEventScope({ ...owner, session_id: 'rt-review' })
    expect(runtimeSessionOwner('rt-review')).toEqual(owner)
    $sessionProfilesTruncated.set({ beta: true })
    expect($focusedAgentOwner.get()).toEqual(owner)
    $sessionProfilesTruncated.set({})
    $corruptSessionStores.set(['beta'])
    expect($focusedAgentOwner.get()).toEqual(owner)
    $connectionsRegistry.set(registry('other'))
    expect($focusedAgentOwner.get()).toEqual(owner)
    deleteRuntimeSessionOwner('rt-review')
    expect(runtimeSessionOwner('rt-review')).toBeUndefined()
    expect($focusedAgentOwner.get()).toEqual(owner)
  })

  it('a listed ID shadows a contradictory unlisted owner in the lookup projection', () => {
    $unlistedSessionOwnerRows.set([row('beta')])
    expect($unlistedSessionOwnerRows.get()[0].profile).toBe('beta')
    expect(ownerLookupSessionRows().map(candidate => candidate.profile)).toEqual(['alpha'])
    expect($focusedAgentOwner.get()).toEqual(owner)
  })
})

describe('session owner topology', () => {
  it('fails closed while the modern registry bridge is present but its async cache is not loaded', () => {
    ;(window as unknown as { hermesDesktop?: unknown }).hermesDesktop = {
      connections: { list: vi.fn(async () => Promise.reject(new Error('ipc unavailable'))) }
    }
    $connectionsRegistry.set(null)
    $profiles.set([{ name: 'default' }] as never)

    expect(sessionOwnerIsKnown('default')).toBe(true)
    expect(ambientGatewayOwnsEverySession()).toBe(false)
    expect(() =>
      assertSessionOwnerResolved('default', { method: 'session.resume', sessionId: 'registry-loading' })
    ).not.toThrow()
    expect(() => assertSessionOwnerResolved(null, { method: 'session.resume', sessionId: 'registry-loading' })).toThrow(
      /could not be resolved/i
    )
  })

  it('fails closed on an unknown owner in registry topology while preserving legacy profile routes', () => {
    // A connection registry means the ambient gateway is never provably the
    // sole backend, even with one profile listed: an unknown owner fails
    // closed. A bare profile still names a backend — the legacy profile door
    // (a pick on the primary / explicit `local` source) mints sessions owned
    // by that profile's pool socket in every topology.
    $connectionsRegistry.set(registry('local'))
    $profiles.set([{ name: 'default' }] as never)

    expect(sessionOwnerIsKnown('default')).toBe(true)
    expect(ambientGatewayOwnsEverySession()).toBe(false)
    expect(() =>
      assertSessionOwnerResolved('default', { method: 'session.resume', sessionId: 'registry-profile' })
    ).not.toThrow()
    expect(() => assertSessionOwnerResolved(null, { method: 'session.resume', sessionId: 'unknown-owner' })).toThrow(
      /could not be resolved/i
    )

    $connectionsRegistry.set(registry('local', 'homelab'))
    expect(sessionOwnerIsKnown(null)).toBe(false)
    expect(ambientGatewayOwnsEverySession()).toBe(false)
    expect(() => assertSessionOwnerResolved(null, { method: 'session.resume', sessionId: 'unknown-owner' })).toThrow(
      /could not be resolved/i
    )

    $connectionsRegistry.set(null)
    expect(sessionOwnerIsKnown('default')).toBe(true)
    expect(ambientGatewayOwnsEverySession()).toBe(true)
    expect(() =>
      assertSessionOwnerResolved(null, { method: 'session.resume', sessionId: 'legacy-single-profile' })
    ).not.toThrow()

    $profiles.set([{ name: 'default' }, { name: 'loki' }] as never)
    expect(sessionOwnerIsKnown('loki')).toBe(true)
    expect(ambientGatewayOwnsEverySession()).toBe(false)
    expect(() =>
      assertSessionOwnerResolved('loki', { method: 'session.resume', sessionId: 'legacy-profile-owner' })
    ).not.toThrow()
  })

  it('hands callers that surface a refused write the same refusal without throwing', () => {
    $connectionsRegistry.set(registry('local', 'ssh-homelab'))
    $profiles.set([{ name: 'default' }] as never)

    const refusal = unresolvedSessionOwnerError(null, { method: 'prompt.put', sessionId: 'homeless' })

    expect(refusal?.name).toBe('SessionOwnerResolutionError')
    expect(refusal?.message).toMatch(/could not be resolved/i)
    // A bare profile still names a backend, and a fresh draft has no session to
    // route: neither is a refusal.
    expect(unresolvedSessionOwnerError('default', { method: 'prompt.submit', sessionId: 's' })).toBeNull()
    expect(unresolvedSessionOwnerError(null, { method: 'prompt.submit', sessionId: null })).toBeNull()
  })
})
