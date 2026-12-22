// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  hermesApi,
  hermesApiAs,
  hermesApiFresh,
  setApiRequestConnection,
  setApiRequestLocalMode,
  setSessionOwnerResolver
} from '@/api/client'
import type { DesktopConnectionsRegistry, HermesApiRequest } from '@/global'
import { resetAuthTerminalState, setTerminalSignedOut } from '@/store/auth-terminal-state'
import { clearSessionDraft, stashSessionDraft, takeSessionDraft } from '@/store/composer'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { resetDeadSessionPrune, watchDeadSessionPrune } from '@/store/dead-session-prune'
import { $pinnedSessionIds } from '@/store/layout'
import {
  $portalAgentProjects,
  $portalLocalProjectSessions,
  createPortalProject,
  portalProjectCacheKey,
  recordPortalBackendProjectSupport
} from '@/store/portal-projects'
import {
  $portalCarriedSessions,
  $portalDetachedSessionIds,
  $portalNoProjectPreviewSessions,
  visiblePortalCarriedRows
} from '@/store/portal-projects-carried'
import {
  fetchLocalPortalProjectSessions,
  resetLocalPortalProjectHydration
} from '@/store/portal-projects-local'
import {
  fetchDetachedPortalSessions,
  resetDetachedPortalSessionHydration
} from '@/store/portal-projects-sync'
import { $activeGatewayProfile, $profiles } from '@/store/profile'
import { $connection, $sessions } from '@/store/session'
import type { ProfileInfo, SessionInfo } from '@/types/hermes'

const PRIMARY_URL = 'https://ir-workspace-template.example.com'
const SIGNED_OUT_SECONDARY_URL = 'https://agent4070.example.com'

const makeProfile = (name: string): ProfileInfo =>
  ({
    has_env: false,
    is_default: name === 'default',
    model: null,
    name,
    path: name,
    provider: null,
    skill_count: 0
  }) as ProfileInfo

const makeRow = (id: string, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({
    id,
    message_count: 2,
    profile: 'default',
    project_id: null,
    source: 'desktop',
    started_at: 100,
    title: id,
    ...extra
  }) as SessionInfo

const makeRegistry = (): DesktopConnectionsRegistry => ({
  version: 2,
  primary: 'ir-workspace-template',
  secureTokenStorage: true,
  connections: [
    {
      id: 'local',
      kind: 'local',
      label: 'This device',
      tokenPreview: null,
      tokenSet: false
    },
    {
      authMode: 'oauth',
      id: 'ir-workspace-template',
      kind: 'remote',
      label: 'IR Workspace',
      tokenPreview: null,
      tokenSet: false,
      url: PRIMARY_URL
    },
    {
      authMode: 'oauth',
      id: 'agent4070',
      kind: 'remote',
      label: 'Agent 4070',
      tokenPreview: null,
      tokenSet: false,
      url: SIGNED_OUT_SECONDARY_URL
    },
    {
      authMode: 'token',
      id: 'token-node',
      kind: 'remote',
      label: 'Token Node',
      tokenPreview: 'tok-***',
      tokenSet: true,
      url: SIGNED_OUT_SECONDARY_URL
    }
  ]
})

const ipcWrappedSignedOutError = () =>
  new Error("Error invoking remote method 'hermes:api': Error: Authentication required (signed-out)")

describe('DESKTOP-AUTH-RETRY-STORM regression suite', () => {
  const apiTransportMock = vi.fn<(req: HermesApiRequest) => Promise<unknown>>()
  const draftedIds: string[] = []

  beforeEach(() => {
    window.localStorage.clear()
    apiTransportMock.mockReset()
    ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {
      api: (req: HermesApiRequest) => apiTransportMock(req),
      connections: { list: vi.fn() }
    }

    resetAuthTerminalState()
    resetDeadSessionPrune()
    resetLocalPortalProjectHydration()
    resetDetachedPortalSessionHydration()

    setApiRequestConnection(null)
    setApiRequestLocalMode(false)
    setSessionOwnerResolver(null)

    $connectionsRegistry.set(makeRegistry())
    $connection.set({
      baseUrl: PRIMARY_URL,
      connectionId: 'ir-workspace-template',
      isFullscreen: false,
      logs: [],
      mode: 'remote',
      nativeOverlayWidth: 0,
      token: null,
      wsUrl: 'wss://ir-workspace-template.example.com/ws'
    } as never)

    $profiles.set([makeProfile('default'), makeProfile('coder')])
    $activeGatewayProfile.set('default')
    $sessions.set([])
    $pinnedSessionIds.set([])
    $portalAgentProjects.set({})
    $portalLocalProjectSessions.set({})
    $portalCarriedSessions.set({})
    $portalDetachedSessionIds.set({})
    $portalNoProjectPreviewSessions.set({})
    draftedIds.length = 0
  })

  afterEach(() => {
    for (const id of draftedIds) {
      clearSessionDraft(id)
    }
    setSessionOwnerResolver(null)
    setApiRequestConnection(null)
    setApiRequestLocalMode(false)
    resetAuthTerminalState()
    resetDeadSessionPrune()
    resetLocalPortalProjectHydration()
    resetDetachedPortalSessionHydration()
    $connectionsRegistry.set(null)
    $connection.set(null)
    $sessions.set([])
    $pinnedSessionIds.set([])
    vi.useRealTimers()
  })

  it('short-circuits hermesApi, hermesApiFresh, and hermesApiAs pre-IPC for a signed-out secondary connection without blocking primary, local, or token routes', async () => {
    apiTransportMock.mockResolvedValue({ ok: true })
    setTerminalSignedOut(SIGNED_OUT_SECONDARY_URL, true)

    await expect(
      hermesApi({ connectionId: 'agent4070', path: '/api/sessions/s1?profile=default' })
    ).rejects.toMatchObject({
      code: 'ERR_SIGNED_OUT',
      message: 'Authentication required (signed-out)',
      statusCode: 401
    })

    await expect(
      hermesApiFresh({ connectionId: 'agent4070', path: '/api/sessions/s1?profile=default' })
    ).rejects.toMatchObject({
      code: 'ERR_SIGNED_OUT',
      statusCode: 401
    })

    await expect(
      hermesApiAs({ connectionId: 'agent4070', profile: 'default' }, { path: '/api/sessions/s1' })
    ).rejects.toMatchObject({
      code: 'ERR_SIGNED_OUT',
      statusCode: 401
    })

    // Zero IPC invocations for the signed-out secondary OAuth connection.
    expect(apiTransportMock).not.toHaveBeenCalled()

    // Healthy primary, explicit local, and token-authenticated routes still pass through.
    await expect(hermesApi({ path: '/api/status' })).resolves.toEqual({ ok: true })
    await expect(hermesApi({ connectionId: 'local', path: '/api/status' })).resolves.toEqual({ ok: true })
    await expect(hermesApi({ connectionId: 'token-node', path: '/api/status' })).resolves.toEqual({ ok: true })
    expect(apiTransportMock).toHaveBeenCalledTimes(3)

    // Conversely, when primary is signed out, explicit local route is NOT falsely blocked.
    apiTransportMock.mockClear()
    setTerminalSignedOut(PRIMARY_URL, true)
    await expect(hermesApi({ path: '/api/status' })).rejects.toMatchObject({ code: 'ERR_SIGNED_OUT' })
    expect(apiTransportMock).not.toHaveBeenCalled()
    await expect(hermesApi({ connectionId: 'local', path: '/api/status' })).resolves.toEqual({ ok: true })
    expect(apiTransportMock).toHaveBeenCalledTimes(1)

    // Re-authenticating the secondary connection immediately restores requests to it.
    apiTransportMock.mockClear()
    setTerminalSignedOut(SIGNED_OUT_SECONDARY_URL, false)
    await expect(
      hermesApi({ connectionId: 'agent4070', path: '/api/sessions/s1?profile=default' })
    ).resolves.toEqual({ ok: true })
    expect(apiTransportMock).toHaveBeenCalledTimes(1)
  })

  it('stops 51-session dead-session-prune retry storms on signed-out state (both pre-latched and IPC-rejected) and recovers on re-auth', async () => {
    vi.useFakeTimers()

    const stormIds = [
      ...Array.from({ length: 50 }, (_, i) => `20261117_195841_${String(i).padStart(6, '0')}`),
      'local-75110f77afcde0c59f589e1ed8f70fd8d377a9c6723f76e92325e5e394f530bb'
    ]
    expect(stormIds).toHaveLength(51)

    $pinnedSessionIds.set(stormIds.slice(0, 25))
    for (const draftId of stormIds.slice(25)) {
      stashSessionDraft(draftId, `draft for ${draftId}`, [])
      draftedIds.push(draftId)
    }

    // All 51 stored sessions belong to secondary connection 'agent4070'.
    setSessionOwnerResolver(id =>
      stormIds.includes(id) ? { connectionId: 'agent4070', profile: 'default' } : undefined
    )

    // Simulate the IPC race first: main rejects with IPC-wrapped signed-out error before renderer
    // receives onTerminalStateChanged, followed by 3 periodic 10s $sessions updates.
    apiTransportMock.mockImplementation(async req => {
      if (req.connectionId === 'agent4070') {
        throw ipcWrappedSignedOutError()
      }
      return makeRow('primary-row')
    })

    const unsubscribe = watchDeadSessionPrune()
    try {
      // Tick 1 (boot payload): first pass runs at +2s and observes signed-out rejection.
      $sessions.set([makeRow('primary-active-1', { connection_id: 'ir-workspace-template' })])
      await vi.advanceTimersByTimeAsync(2_500)

      const callsAfterFirstSweep = apiTransportMock.mock.calls.length
      // Must be bounded (<= 51) and MUST NOT drop any pins or drafts!
      expect(callsAfterFirstSweep).toBeLessThanOrEqual(51)
      expect($pinnedSessionIds.get()).toHaveLength(25)
      expect(takeSessionDraft(stormIds[50]).text).toBe(`draft for ${stormIds[50]}`)

      // Ticks 2, 3, 4 (every 10s as primary session list refreshes): ZERO repeat probes!
      apiTransportMock.mockClear()
      setTerminalSignedOut(SIGNED_OUT_SECONDARY_URL, true)

      for (let tick = 2; tick <= 4; tick += 1) {
        $sessions.set([
          makeRow('primary-active-1', { connection_id: 'ir-workspace-template', message_count: tick })
        ])
        await vi.advanceTimersByTimeAsync(10_000)
      }

      expect(apiTransportMock).not.toHaveBeenCalled()
      expect($pinnedSessionIds.get()).toHaveLength(25)

      // Now simulate re-authentication: agent4070 signs back in; first id is genuinely gone (404),
      // the other 50 exist on default.
      apiTransportMock.mockImplementation(async req => {
        if (req.path.includes(encodeURIComponent(stormIds[0]))) {
          throw new Error('404: {"detail":"Session not found"}')
        }
        return makeRow('recovered', { connection_id: 'agent4070', profile: 'default' })
      })

      setTerminalSignedOut(SIGNED_OUT_SECONDARY_URL, false)
      await vi.advanceTimersByTimeAsync(5_500)

      expect(apiTransportMock).toHaveBeenCalled()
      // Only the genuinely 404'd pin was pruned after re-auth; the other 24 pins & 26 drafts remain!
      expect($pinnedSessionIds.get()).toEqual(stormIds.slice(1, 25))
      expect(takeSessionDraft(stormIds[50]).text).toBe(`draft for ${stormIds[50]}`)
    } finally {
      unsubscribe()
    }
  })

  it('suppresses [2s, 8s, 30s] retry fan-out on signed-out Portal local/detached session reads and re-hydrates on re-auth', async () => {
    vi.useFakeTimers()

    const remoteOwner = { connectionId: 'agent4070', profile: 'default' }
    recordPortalBackendProjectSupport(remoteOwner, true)
    const created = createPortalProject(remoteOwner, 'Remote Notes', 'filed-remote-1')
    const project = created!.project
    const ownerKey = '["agent4070","default"]'
    $portalDetachedSessionIds.set({ [ownerKey]: ['detached-remote-1'] })

    apiTransportMock.mockRejectedValue(ipcWrappedSignedOutError())

    await fetchLocalPortalProjectSessions(remoteOwner, project.id)
    await fetchDetachedPortalSessions(remoteOwner)

    const initialCalls = apiTransportMock.mock.calls.length
    expect(initialCalls).toBeLessThanOrEqual(2)

    // Loading flag must not get stuck true.
    const cacheKey = portalProjectCacheKey(remoteOwner, project.id)
    expect($portalLocalProjectSessions.get()[cacheKey]?.loading ?? false).toBe(false)

    // Advancing past all [2s, 8s, 30s] transient retry windows must fire ZERO retries while signed out!
    apiTransportMock.mockClear()
    setTerminalSignedOut(SIGNED_OUT_SECONDARY_URL, true)
    await vi.advanceTimersByTimeAsync(45_000)
    expect(apiTransportMock).not.toHaveBeenCalled()

    // Re-calling while still signed out is also a zero-IPC no-op.
    await fetchLocalPortalProjectSessions(remoteOwner, project.id)
    await fetchDetachedPortalSessions(remoteOwner)
    expect(apiTransportMock).not.toHaveBeenCalled()

    // User signs back in -> parked local-project and detached sessions automatically re-hydrate!
    apiTransportMock.mockImplementation(async req => {
      if (req.path.includes('filed-remote-1')) {
        return makeRow('filed-remote-1', { connection_id: 'agent4070', project_id: null })
      }
      if (req.path.includes('detached-remote-1')) {
        return makeRow('detached-remote-1', { connection_id: 'agent4070', project_id: '' })
      }
      throw new Error('404: {"detail":"Session not found"}')
    })

    setTerminalSignedOut(SIGNED_OUT_SECONDARY_URL, false)
    await vi.advanceTimersByTimeAsync(100)

    expect(
      $portalLocalProjectSessions.get()[cacheKey]?.rows.map(entry => entry.row.id)
    ).toEqual(['filed-remote-1'])
    expect(
      visiblePortalCarriedRows($portalCarriedSessions.get()).map(entry => entry.id)
    ).toContain('detached-remote-1')
  })
})
