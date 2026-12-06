// @vitest-environment jsdom
import { act, cleanup, render, waitFor } from '@testing-library/react'
import type { MutableRefObject } from 'react'
import { useEffect } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { startWorkspaceSession } from '@/app/session/workspace-session-target'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { activeGatewayConnectionId, requestGatewayForAgent } from '@/store/gateway'
import {
  $activeGatewayProfile,
  $newChatConnectionId,
  $newChatProfile,
  $newChatRoute,
  pinNewChatRoute
} from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import { $projectTree } from '@/store/projects'
import {
  $currentCwd,
  $currentCwdExplicit,
  $newChatWorkspaceTarget,
  applyConfiguredDefaultProjectDir,
  setConnection,
  setCurrentCwd,
  setNewChatWorkspaceTarget,
  setSessions
} from '@/store/session'
import { $sessionTiles } from '@/store/session-states'

import type { ClientSessionState } from '../../../types'

import { useSessionActions } from './index'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  deleteSession: vi.fn(),
  getAllSessionMessages: vi.fn(),
  getLatestSessionMessages: vi.fn(),
  getSession: vi.fn(),
  listAllProfileSessions: vi.fn(),
  setApiRequestProfile: vi.fn(),
  setSessionArchived: vi.fn()
}))

vi.mock('@/store/profile', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn().mockResolvedValue(undefined),
  ensureGatewayProfile: vi.fn().mockResolvedValue(undefined)
}))

vi.mock('@/store/gateway', async importOriginal => {
  const original = await importOriginal<Record<string, unknown>>()

  return {
    ...original,
    activeGatewayConnectionId: vi.fn(original.activeGatewayConnectionId as () => null | string),
    requestGatewayForAgent: vi.fn(),
    requestGatewayForProfile: vi.fn(),
    retainGatewayForAgent: vi.fn(async () => () => undefined)
  }
})

vi.mock('@/components/pane-shell/tree/store', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  noteActiveTreeGroup: vi.fn(),
  revealTreePane: vi.fn()
}))

type ActionsHandle = Pick<
  ReturnType<typeof useSessionActions>,
  'createBackendSessionForSend' | 'openNewSessionTile' | 'startFreshSessionDraft' | 'submitTextToNewSession'
>

function ActionsHarness({
  onReady,
  requestGateway
}: {
  onReady: (handle: ActionsHandle) => void
  requestGateway: <T>(method: string, params?: Record<string, unknown>) => Promise<T>
}) {
  const ref = <T,>(value: T): MutableRefObject<T> => ({ current: value })

  const actions = useSessionActions({
    activeSessionId: null,
    activeSessionIdRef: ref<null | string>(null),
    busyRef: ref(false),
    creatingSessionRef: ref(false),
    ensureSessionState: () => ({}) as ClientSessionState,
    getRouteToken: () => 'route-token',
    getRoutedStoredSessionId: () => null,
    navigate: vi.fn() as never,
    requestGateway,
    resetViewSync: vi.fn(),
    routedSessionId: null,
    runtimeIdByStoredSessionIdRef: ref(new Map<string, string>()),
    selectedStoredSessionId: null,
    selectedStoredSessionIdRef: ref<null | string>(null),
    sessionStateByRuntimeIdRef: ref(new Map<string, ClientSessionState>()),
    syncSessionStateToView: vi.fn(),
    updateSessionState: () => ({}) as ClientSessionState
  })

  useEffect(() => {
    onReady(actions)
  }, [actions, onReady])

  return null
}

const WINDOWS_PRIMARY_CWD = 'O:\\workspaces\\devops-support\\optimality'

describe('secondary gateway session.create cwd isolation', () => {
  beforeEach(() => {
    vi.mocked(activeGatewayConnectionId).mockReturnValue('local')
    $connectionsRegistry.set({
      connections: [
        { id: 'local', kind: 'local', label: 'agent4070', tokenPreview: null, tokenSet: false },
        { id: 'vm-01', kind: 'remote', label: 'vm-01', tokenPreview: '...tok', tokenSet: true }
      ],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    })
  })

  afterEach(() => {
    cleanup()
    $connectionsRegistry.set(null)
    $newChatProfile.set(null)
    $newChatRoute.set(null)
    $newChatConnectionId.set(null)
    $activeGatewayProfile.set('default')
    $projectScope.set(ALL_PROJECTS)
    $projectTree.set([])
    $sessionTiles.set([])
    applyConfiguredDefaultProjectDir('')
    setCurrentCwd('')
    $currentCwdExplicit.set(false)
    setNewChatWorkspaceTarget(undefined)
    setConnection(null)
    setSessions([])
    vi.clearAllMocks()
  })

  it('omits primary Windows cwd when sending a new chat on secondary vm-01 without an explicit workspaceTarget', async () => {
    setCurrentCwd(WINDOWS_PRIMARY_CWD)
    applyConfiguredDefaultProjectDir('O:\\workspaces')
    $projectScope.set('p_win')
    $projectTree.set([{ id: 'p_win', label: 'Optimality', path: WINDOWS_PRIMARY_CWD, repos: [], sessionCount: 1 }])
    pinNewChatRoute({ connectionId: 'vm-01', profile: 'default' })

    let sentCreateParams: Record<string, unknown> | undefined
    vi.mocked(requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
      if (method === 'session.create') {
        sentCreateParams = params as Record<string, unknown>

        return {
          info: { cwd: '/home/ubuntu', model: 'm', skills: {}, tools: {} },
          session_id: 'rt-vm01',
          stored_session_id: 'stored-vm01'
        } as never
      }

      return {} as never
    })

    const requestGateway = vi.fn(async () => ({}) as never)
    let handle: ActionsHandle | null = null
    render(<ActionsHarness onReady={value => (handle = value)} requestGateway={requestGateway} />)
    await waitFor(() => expect(handle).not.toBeNull())

    await act(async () => {
      await expect(handle!.createBackendSessionForSend('hello vm-01')).resolves.toBe('rt-vm01')
    })

    expect(sentCreateParams).toBeDefined()
    expect(sentCreateParams).not.toHaveProperty('cwd')
    expect(sentCreateParams).not.toHaveProperty('cwd_explicit')
    expect(sentCreateParams).toMatchObject({ profile: 'default', source: 'desktop' })
  })

  it('does not re-seed Electron local Default Project Dir onto an already-switched remote connection', async () => {
    vi.mocked(activeGatewayConnectionId).mockReturnValue('vm-01')
    setConnection({ connectionId: 'vm-01', mode: 'remote', profile: 'default', registryScoped: true } as never)
    applyConfiguredDefaultProjectDir('O:\\workspaces')

    let sentCreateParams: Record<string, unknown> | undefined
    vi.mocked(requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
      if (method === 'session.create') {
        sentCreateParams = params as Record<string, unknown>

        return {
          info: { cwd: '/home/ubuntu', model: 'm', skills: {}, tools: {} },
          session_id: 'rt-switched',
          stored_session_id: 'stored-switched'
        } as never
      }

      return {} as never
    })

    const requestGateway = vi.fn(async () => ({}) as never)
    let handle: ActionsHandle | null = null
    render(<ActionsHarness onReady={value => (handle = value)} requestGateway={requestGateway} />)
    await waitFor(() => expect(handle).not.toBeNull())

    act(() => {
      handle!.startFreshSessionDraft({ preserveProfileSwitch: true })
    })

    expect($currentCwd.get()).toBe('')

    await act(async () => {
      await expect(handle!.createBackendSessionForSend('hello switched vm-01')).resolves.toBe('rt-switched')
    })

    expect(sentCreateParams).toBeDefined()
    expect(sentCreateParams).not.toHaveProperty('cwd')
    expect(sentCreateParams).not.toHaveProperty('cwd_explicit')
  })

  it('preserves explicit secondary workspace picks started via startOwnedWorkspaceSession', async () => {
    setCurrentCwd(WINDOWS_PRIMARY_CWD)
    applyConfiguredDefaultProjectDir('O:\\workspaces')

    let sentCreateParams: Record<string, unknown> | undefined
    vi.mocked(requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
      if (method === 'config.get') {
        return { branch: 'main', cwd: '/code/app' } as never
      }

      if (method === 'session.create') {
        sentCreateParams = params as Record<string, unknown>

        return {
          info: { cwd: '/code/app', model: 'm', skills: {}, tools: {} },
          session_id: 'rt-explicit',
          stored_session_id: 'stored-explicit'
        } as never
      }

      return {} as never
    })

    const requestGateway = vi.fn(async () => ({}) as never)
    let handle: ActionsHandle | null = null
    render(<ActionsHarness onReady={value => (handle = value)} requestGateway={requestGateway} />)
    await waitFor(() => expect(handle).not.toBeNull())

    act(() => {
      startWorkspaceSession({
        activeSessionIdRef: { current: null },
        owner: { connectionId: 'vm-01', profile: 'default' },
        path: '/code/app',
        requestGateway,
        startFreshSessionDraft: options => handle!.startFreshSessionDraft(options)
      })
    })

    await waitFor(() => expect($newChatWorkspaceTarget.get()).toBe('/code/app'))

    await act(async () => {
      await expect(handle!.createBackendSessionForSend('run in /code/app')).resolves.toBe('rt-explicit')
    })

    expect(sentCreateParams).toMatchObject({
      cwd: '/code/app',
      cwd_explicit: true,
      profile: 'default',
      source: 'desktop'
    })
  })

  it('omits primary Windows cwd in openNewSessionTile and Quick Entry for secondary vm-01 unless explicitly passed', async () => {
    setCurrentCwd(WINDOWS_PRIMARY_CWD)
    applyConfiguredDefaultProjectDir('O:\\workspaces')
    $projectScope.set('p_win')
    $projectTree.set([{ id: 'p_win', label: 'Optimality', path: WINDOWS_PRIMARY_CWD, repos: [], sessionCount: 1 }])

    const agentCreates: Record<string, unknown>[] = []
    vi.mocked(requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
      if (method === 'session.create') {
        agentCreates.push(params as Record<string, unknown>)

        return {
          info: { cwd: '/home/ubuntu', model: 'm', skills: {}, tools: {} },
          session_id: `rt-tile-${agentCreates.length}`,
          stored_session_id: `stored-tile-${agentCreates.length}`
        } as never
      }

      return {} as never
    })

    const quickCreates: Record<string, unknown>[] = []
    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      if (method === 'session.create') {
        quickCreates.push(params ?? {})

        return { session_id: 'rt-quick', stored_session_id: 'stored-quick' } as never
      }

      return {} as never
    })

    let handle: ActionsHandle | null = null
    render(<ActionsHarness onReady={value => (handle = value)} requestGateway={requestGateway} />)
    await waitFor(() => expect(handle).not.toBeNull())

    const vmRoute = { connectionId: 'vm-01', profile: 'default' }

    await act(async () => {
      await handle!.openNewSessionTile('right', { listed: false, route: vmRoute })
    })
    expect(agentCreates[0]).not.toHaveProperty('cwd')

    await act(async () => {
      await handle!.openNewSessionTile('right', { cwd: '/code/tile-app', listed: false, route: vmRoute })
    })
    expect(agentCreates[1]).toMatchObject({ cwd: '/code/tile-app', cwd_explicit: true })

    // Quick entry while a secondary route is pinned must not ship primary Windows cwd (nor leak the prior tile's cwd_explicit).
    pinNewChatRoute(vmRoute)
    $currentCwdExplicit.set(false)
    await act(async () => {
      await handle!.submitTextToNewSession('quick hello')
    })
    expect(quickCreates[0]).not.toHaveProperty('cwd')
  })
})
