// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react'
import { atom } from 'nanostores'
import { createElement, Fragment } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ComposerScopeProvider, ComposerSurfaceProvider, MAIN_COMPOSER_SCOPE } from '@/app/chat/composer/scope'
import { PRIMARY_SESSION_VIEW, type SessionView, SessionViewProvider } from '@/app/chat/session-view'
import { TranscriptDirectiveLeaf } from '@/components/assistant-ui/transcript-directive'
import type { GroupNode, LayoutNode } from '@/components/pane-shell/tree/model'
import { $activeTreeGroup, $layoutTree } from '@/components/pane-shell/tree/store'
import { createPluginContext } from '@/contrib/plugin'
import { registry } from '@/contrib/registry'
import type { DesktopConnectionsRegistry, HermesConnection } from '@/global'
import {
  TRANSCRIPT_DIRECTIVE_AREA,
  type TranscriptDirectiveContribution,
  type TranscriptDirectiveProps
} from '@/lib/transcript-directives'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $connectionSockets, reportConnectionSocket, retireConnectionSocket } from '@/store/connection-sockets'
import { $activeGatewayProfile, $profiles } from '@/store/profile'
import {
  $activeSessionId,
  $connection,
  $cronSessions,
  $gatewayState,
  $messagingSessions,
  $selectedStoredSessionId,
  $sessions,
  $unlistedSessionOwnerRows,
  _resetSessionOwnerHintsForTests,
  setSessionOwnerHint
} from '@/store/session'
import { $sessionStates, $sessionTiles } from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

function makeSessionRow(partial: Partial<SessionInfo> & { id: string }): SessionInfo {
  return {
    created_at: 1,
    message_count: 2,
    model: 'gpt-test',
    title: partial.id,
    updated_at: 2,
    ...partial
  } as SessionInfo
}

describe('Option B ctx.reviewBinding and mount-bound directive origin', () => {
  const originalDesktop = window.hermesDesktop
  const apiSpy = vi.fn(async () => ({ data: {}, ok: true, status: 200 }))
  const pluginDisposers: Array<() => void> = []

  const makePlugin = (pluginId = 'redline') => {
    const localDisposers: Array<() => void> = []
    const ctx = createPluginContext(pluginId, fn => {
      localDisposers.push(fn)
      pluginDisposers.push(fn)
    })

    return {
      ctx,
      unload: () => {
        while (localDisposers.length > 0) {
          localDisposers.pop()?.()
        }
      }
    }
  }

  beforeEach(() => {
    apiSpy.mockClear()
    window.hermesDesktop = {
      ...originalDesktop,
      api: apiSpy
    } as unknown as typeof window.hermesDesktop

    $connection.set({
      authMode: 'native',
      baseUrl: 'http://127.0.0.1:8765',
      connectionId: 'local',
      isFullscreen: false,
      logs: [],
      mode: 'local',
      nativeOverlayWidth: 0,
      token: 'tok-local',
      windowButtonPosition: null,
      wsUrl: 'ws://127.0.0.1:8765/ws'
    })
    $gatewayState.set('open')
    $connectionsRegistry.set(null)
    $connectionSockets.set({})
    $activeGatewayProfile.set('alpha')
    $profiles.set([
      { has_env: false, is_default: true, model: null, name: 'default', path: '/p/default', provider: null, skill_count: 0 },
      { has_env: false, is_default: false, model: null, name: 'alpha', path: '/p/alpha', provider: null, skill_count: 0 },
      { has_env: false, is_default: false, model: null, name: 'beta', path: '/p/beta', provider: null, skill_count: 0 }
    ])
    $sessions.set([])
    $cronSessions.set([])
    $messagingSessions.set([])
    $unlistedSessionOwnerRows.set([])
    $sessionStates.set({})
    $sessionTiles.set([])
    $activeSessionId.set(null)
    $selectedStoredSessionId.set(null)
    $layoutTree.set(null)
    $activeTreeGroup.set(null)
    _resetSessionOwnerHintsForTests({ storage: true })
  })

  afterEach(() => {
    cleanup()
    while (pluginDisposers.length > 0) {
      pluginDisposers.pop()?.()
    }
    $layoutTree.set(null)
    $activeTreeGroup.set(null)
    $selectedStoredSessionId.set(null)
    $activeSessionId.set(null)
    $sessionTiles.set([])
    $sessionStates.set({})
    $sessions.set([])
    $cronSessions.set([])
    $messagingSessions.set([])
    $unlistedSessionOwnerRows.set([])
    $connectionsRegistry.set(null)
    $connectionSockets.set({})
    $connection.set(null)
    $gatewayState.set('idle')
    $activeGatewayProfile.set('default')
    $profiles.set([])
    _resetSessionOwnerHintsForTests({ storage: true })
    window.hermesDesktop = originalDesktop
  })

  it('rejects missing, forged, transplanted, disposed, and unloaded-plugin origins', () => {
    const { ctx: redlineCtx, unload } = makePlugin('redline')
    const { ctx: otherCtx } = makePlugin('other-plugin')

    expect(redlineCtx.reviewBinding).toBeDefined()
    const rb = redlineCtx.reviewBinding!

    $sessions.set([makeSessionRow({ connection_id: 'local', id: 'sess-1', profile: 'alpha' })])
    setSessionOwnerHint('sess-1', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    $selectedStoredSessionId.set('sess-1')

    // Missing and forged origins must fail closed as unavailable.
    expect(rb.observe(undefined as never).get().status).toBe('unavailable')
    expect(rb.observe(null as never).get().status).toBe('unavailable')
    expect(rb.observe({} as never).get().status).toBe('unavailable')
    expect(rb.observe({ [Symbol('review-origin')]: true } as never).get().status).toBe('unavailable')

    // Capture real origins minted for two distinct plugins.
    let redlineProps: TranscriptDirectiveProps | undefined
    let otherProps: TranscriptDirectiveProps | undefined

    redlineCtx.register({
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: {
        name: 'rlcard',
        render: props => {
          redlineProps = props
          return createElement('div', { 'data-testid': 'rl-card' }, 'rl')
        }
      } satisfies TranscriptDirectiveContribution,
      id: 'directive'
    })
    otherCtx.register({
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: {
        name: 'othercard',
        render: props => {
          otherProps = props
          return createElement('div', { 'data-testid': 'other-card' }, 'other')
        }
      } satisfies TranscriptDirectiveContribution,
      id: 'directive'
    })

    const view: SessionView = {
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom<null | string>('rt-1'),
      $storedId: $selectedStoredSessionId,
      $transcriptStoredId: atom<null | string>('sess-1')
    }

    const mounted = render(
      createElement(
        SessionViewProvider,
        { value: view },
        createElement(
          ComposerSurfaceProvider,
          { value: 'surface-primary-1' },
          createElement(TranscriptDirectiveLeaf, { text: '::rlcard ::othercard' })
        )
      )
    )

    expect(redlineProps?.origin).toBeDefined()
    expect(otherProps?.origin).toBeDefined()

    // Transplanted origin from another plugin must fail closed.
    const transplanted = rb.observe(otherProps!.origin!).get()
    expect(transplanted.status).toBe('unavailable')

    // Own mounted origin verifies cleanly.
    const observedAtom = rb.observe(redlineProps!.origin!)
    const verified = observedAtom.get()
    expect(verified.status).toBe('verified')
    if (verified.status === 'verified') {
      expect(verified.identity).toMatchObject({
        canonicalSessionId: 'sess-1',
        connectionId: 'local',
        displayedProfile: 'alpha',
        profile: 'alpha',
        surfaceId: 'surface-primary-1',
        surfaceKind: 'primary'
      })
    }

    // React unmount immediately disposes the origin and revokes the live snapshot.
    mounted.unmount()
    const afterUnmount = observedAtom.get()
    expect(afterUnmount.status).toBe('unavailable')
    expect(afterUnmount.revision).not.toBe(verified.revision)

    //Focused observer also revokes cleanly when plugin unloads.
    const focusedAtom = rb.observeFocused()
    expect(focusedAtom.get().status).toBe('verified')
    unload()
    expect(focusedAtom.get().status).toBe('unavailable')
    expect(apiSpy).not.toHaveBeenCalled()
  })

  it('anchors origin to painted $transcriptStoredId across selection switches and rejects reserved or unmapped runtime IDs', () => {
    const { ctx } = makePlugin('redline')
    const rb = ctx.reviewBinding!

    $sessions.set([
      makeSessionRow({ connection_id: 'local', id: 'painted-a', profile: 'alpha' }),
      makeSessionRow({ connection_id: 'local', id: 'selected-b', profile: 'alpha' })
    ])
    setSessionOwnerHint('painted-a', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    setSessionOwnerHint('selected-b', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    $selectedStoredSessionId.set('painted-a')

    let capturedProps: TranscriptDirectiveProps | undefined
    const dispose = registry.register({
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: {
        name: 'rlswitch',
        render: props => {
          capturedProps = props
          return createElement('div', null, props.sessionId)
        }
      } satisfies TranscriptDirectiveContribution,
      id: 'redline:switch',
      source: 'plugin:redline'
    })

    const $painted = atom<null | string>('painted-a')
    const view: SessionView = {
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom<null | string>('rt-a'),
      $storedId: $selectedStoredSessionId,
      $transcriptStoredId: $painted
    }

    try {
      render(
        createElement(
          SessionViewProvider,
          { value: view },
          createElement(TranscriptDirectiveLeaf, { text: '::rlswitch' })
        )
      )

      const atomForOrigin = rb.observe(capturedProps!.origin!)
      const initial = atomForOrigin.get()
      expect(initial.status).toBe('verified')
      if (initial.status === 'verified') {
        expect(initial.identity.canonicalSessionId).toBe('painted-a')
      }

      // Selection switches to selected-b while transcript still paints painted-a:
      // legacy props.sessionId updates to selected-b, while origin stays anchored to painted-a and fails closed.
      $selectedStoredSessionId.set('selected-b')
      const midSwitch = atomForOrigin.get()
      expect(midSwitch.status).toBe('unavailable')
      expect(midSwitch.revision).not.toBe(initial.revision)

      // Reserved session IDs and bare unmapped runtime IDs must fail closed.
      for (const badId of ['new', 'active', '_']) {
        $selectedStoredSessionId.set(badId)
        expect(rb.observeFocused().get().status).toBe('unavailable')
      }

      $selectedStoredSessionId.set(null)
      $activeSessionId.set('rt-unmapped-only')
      expect(rb.observeFocused().get().status).toBe('unavailable')
    } finally {
      dispose()
    }
  })

  it('resolves linear compression lineage to canonical root and fails closed on same-namespace disputed aliases', () => {
    const { ctx } = makePlugin('redline')
    const rb = ctx.reviewBinding!

    // Valid 3-segment linear compression chain in (local, alpha).
    $sessions.set([
      makeSessionRow({
        _lineage_ids: ['root-lin', 'mid-lin', 'tip-lin'],
        _lineage_root_id: 'root-lin',
        connection_id: 'local',
        id: 'tip-lin',
        profile: 'alpha'
      })
    ])
    setSessionOwnerHint('mid-lin', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    $selectedStoredSessionId.set('mid-lin')

    const focused = rb.observeFocused()
    const validSnap = focused.get()
    expect(validSnap.status).toBe('verified')
    if (validSnap.status === 'verified') {
      expect(validSnap.identity.canonicalSessionId).toBe('root-lin')
    }

    // Same-namespace divergent forks claiming the same _lineage_root_id -> ambiguous.
    $sessions.set([
      makeSessionRow({ _lineage_root_id: 'root-fork', connection_id: 'local', id: 'fork-1', profile: 'alpha' }),
      makeSessionRow({ _lineage_root_id: 'root-fork', connection_id: 'local', id: 'fork-2', profile: 'alpha' })
    ])
    setSessionOwnerHint('root-fork', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    $selectedStoredSessionId.set('root-fork')
    expect(focused.get().status).toBe('ambiguous')

    // Same-namespace conflicting canonical roots sharing an alias -> ambiguous.
    $sessions.set([
      makeSessionRow({
        _lineage_ids: ['root-a', 'shared-seg', 'tip-a'],
        _lineage_root_id: 'root-a',
        connection_id: 'local',
        id: 'tip-a',
        profile: 'alpha'
      }),
      makeSessionRow({
        _lineage_ids: ['root-b', 'shared-seg', 'tip-b'],
        _lineage_root_id: 'root-b',
        connection_id: 'local',
        id: 'tip-b',
        profile: 'alpha'
      })
    ])
    setSessionOwnerHint('shared-seg', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    $selectedStoredSessionId.set('shared-seg')
    expect(focused.get().status).toBe('ambiguous')

    // Malformed _lineage_root_id (reserved token) -> ambiguous.
    $sessions.set([
      makeSessionRow({ _lineage_root_id: 'new', connection_id: 'local', id: 'bad-lineage', profile: 'alpha' })
    ])
    setSessionOwnerHint('bad-lineage', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    $selectedStoredSessionId.set('bad-lineage')
    expect(focused.get().status).toBe('ambiguous')
  })

  it('allows identical local session IDs across distinct authority namespaces without cross-profile scans and mints fresh revisions on A->B->A', () => {
    const { ctx } = makePlugin('redline')
    const rb = ctx.reviewBinding!
    const sharedId = 'shared-session-42'

    $connectionsRegistry.set({
      connections: [
        { id: 'local', kind: 'local', label: 'This computer', tokenPreview: null, tokenSet: false },
        {
          authMode: 'token',
          id: 'remote-box',
          kind: 'remote',
          label: 'Remote Box',
          tokenPreview: '•••1',
          tokenSet: true,
          url: 'https://remote-box.example.test'
        }
      ],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    })

    // Three distinct namespaces all hold the exact same local session ID, plus an unlisted session in beta.
    $sessions.set([
      makeSessionRow({ connection_id: 'local', id: sharedId, profile: 'alpha' }),
      makeSessionRow({ connection_id: 'local', id: sharedId, profile: 'beta' }),
      makeSessionRow({ connection_id: 'remote-box', id: sharedId, profile: 'default' })
    ])
    setSessionOwnerHint(sharedId, { connectionId: 'local', mode: 'local', profile: 'alpha' })
    setSessionOwnerHint(sharedId, { connectionId: 'local', mode: 'local', profile: 'beta' })
    setSessionOwnerHint(sharedId, { connectionId: 'remote-box', mode: 'remote', profile: 'default' })

    $selectedStoredSessionId.set(sharedId)
    $activeGatewayProfile.set('alpha')
    $sessionTiles.set([
      {
        ownerRoute: { connectionId: 'local', mode: 'local', profile: 'beta' },
        runtimeId: 'rt-beta',
        storedSessionId: sharedId
      }
    ])

    const mainGroup: GroupNode = { active: 'workspace', id: 'g-main', panes: ['workspace'], type: 'group' }
    const tilePaneId = `session-tile:${sharedId}`
    const tileGroup: GroupNode = { active: tilePaneId, id: 'g-tile', panes: [tilePaneId], type: 'group' }
    const tree: LayoutNode = {
      children: [mainGroup, tileGroup],
      id: 'split-root',
      orientation: 'row',
      type: 'split',
      weights: [0.5, 0.5]
    }
    $layoutTree.set(tree)
    $activeTreeGroup.set('g-main')

    const origins = new Map<string, TranscriptDirectiveProps['origin']>()
    ctx.register({
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: {
        name: 'rldual',
        render: props => {
          origins.set(props.attrs.ns, props.origin)
          return createElement('div', { 'data-testid': `card-${props.attrs.ns}` }, props.attrs.ns)
        }
      } satisfies TranscriptDirectiveContribution,
      id: 'dual'
    })

    const primaryView: SessionView = {
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom<null | string>('rt-alpha'),
      $storedId: $selectedStoredSessionId,
      $transcriptStoredId: atom<null | string>(sharedId)
    }
    const tileView: SessionView = {
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom<null | string>('rt-beta'),
      $storedId: atom<null | string>(sharedId),
      $transcriptStoredId: atom<null | string>(sharedId),
      kind: 'tile'
    }

    render(
      createElement(
        Fragment,
        null,
        createElement(
          SessionViewProvider,
          { value: primaryView },
          createElement(
            ComposerScopeProvider,
            { value: { ...MAIN_COMPOSER_SCOPE, connectionId: 'local', profile: 'alpha', target: 'main' } },
            createElement(
              ComposerSurfaceProvider,
              { value: 'surf-alpha' },
              createElement(TranscriptDirectiveLeaf, { text: '::rldual{ns="alpha"}' })
            )
          )
        ),
        createElement(
          SessionViewProvider,
          { value: tileView },
          createElement(
            ComposerScopeProvider,
            { value: { ...MAIN_COMPOSER_SCOPE, connectionId: 'local', profile: 'beta', target: `tile:${sharedId}` } },
            createElement(
              ComposerSurfaceProvider,
              { value: 'surf-beta' },
              createElement(TranscriptDirectiveLeaf, { text: '::rldual{ns="beta"}' })
            )
          )
        )
      )
    )

    const obsAlpha = rb.observe(origins.get('alpha')!)
    const obsBeta = rb.observe(origins.get('beta')!)
    const obsFocused = rb.observeFocused()

    // Focus on A (primary alpha): alpha verified, beta unfocused, focused == alpha.
    const snapA1 = obsAlpha.get()
    expect(snapA1.status).toBe('verified')
    expect(obsBeta.get().status).toBe('unavailable')
    expect(obsFocused.get().status).toBe('verified')
    if (snapA1.status === 'verified' && obsFocused.get().status === 'verified') {
      expect(snapA1.identity).toMatchObject({
        canonicalSessionId: sharedId,
        connectionId: 'local',
        profile: 'alpha',
        surfaceId: 'surf-alpha',
        surfaceKind: 'primary'
      })
      expect((obsFocused.get() as typeof snapA1).identity).toMatchObject({
        canonicalSessionId: sharedId,
        connectionId: 'local',
        profile: 'alpha',
        surfaceKind: 'primary'
      })
    }

    // Focus moves to B (tile beta): alpha immediately revokes, beta and focused verify independently.
    $activeTreeGroup.set('g-tile')
    expect(obsAlpha.get().status).toBe('unavailable')
    const snapB = obsBeta.get()
    expect(snapB.status).toBe('verified')
    if (snapB.status === 'verified') {
      expect(snapB.identity).toMatchObject({
        canonicalSessionId: sharedId,
        connectionId: 'local',
        profile: 'beta',
        surfaceId: 'surf-beta',
        surfaceKind: 'tile'
      })
    }
    const focusedB = obsFocused.get()
    expect(focusedB.status).toBe('verified')
    if (focusedB.status === 'verified') {
      expect(focusedB.identity).toMatchObject({
        canonicalSessionId: sharedId,
        connectionId: 'local',
        profile: 'beta',
        surfaceKind: 'tile'
      })
    }

    // Focus returns to A (A -> B -> A): fresh monotonic revision, distinct from snapA1.revision.
    $activeTreeGroup.set('g-main')
    const snapA2 = obsAlpha.get()
    expect(snapA2.status).toBe('verified')
    expect(snapA2.revision).not.toBe(snapA1.revision)
    expect(obsBeta.get().status).toBe('unavailable')

    // Zero cross-profile or backend REST scans occurred.
    expect(apiSpy).not.toHaveBeenCalled()
  })

  it('rotates authorityIncarnation clientEpoch on reconnect, endpoint repoint, and profile remap while keeping SSH loopback tunnel port rotation stable', () => {
    const { ctx } = makePlugin('redline')
    const rb = ctx.reviewBinding!

    const registryBase: DesktopConnectionsRegistry = {
      connections: [
        { id: 'local', kind: 'local', label: 'This computer', tokenPreview: null, tokenSet: false },
        {
          authMode: 'token',
          id: 'remote-url',
          kind: 'remote',
          label: 'Remote URL',
          tokenPreview: '•••1',
          tokenSet: true,
          url: 'https://gw-1.example.test'
        },
        {
          host: '10.0.0.5',
          id: 'ssh-box',
          kind: 'ssh',
          label: 'SSH Box',
          port: 2222,
          remoteProfile: 'ops',
          tokenPreview: null,
          tokenSet: false,
          user: 'ubuntu'
        }
      ],
      primary: 'local',
      secureTokenStorage: true,
      version: 2
    }
    $connectionsRegistry.set(registryBase)

    // 1. Remote URL repoint A -> B -> A must increment clientEpoch every time.
    const remoteSock = {}
    reportConnectionSocket(remoteSock, 'remote-url', 'open')
    setSessionOwnerHint('rem-sess', { connectionId: 'remote-url', mode: 'remote', profile: 'default' })
    $selectedStoredSessionId.set('rem-sess')

    const obs = rb.observeFocused()
    const rem1 = obs.get()
    expect(rem1.status).toBe('verified')
    const inc1 = rem1.status === 'verified' ? rem1.identity.authorityIncarnation : ''
    expect(inc1).toMatch(/^inc:/)

    // Repoint remote-url to gw-2, then back to gw-1 -> clientEpoch must increment (never reuse inc1).
    $connectionsRegistry.set({
      ...registryBase,
      connections: registryBase.connections.map(c =>
        c.id === 'remote-url' ? { ...c, url: 'https://gw-2.example.test' } : c
      )
    })
    const rem2 = obs.get()
    expect(rem2.status).toBe('verified')
    const inc2 = rem2.status === 'verified' ? rem2.identity.authorityIncarnation : ''
    expect(inc2).not.toBe(inc1)

    $connectionsRegistry.set(registryBase)
    const rem3 = obs.get()
    expect(rem3.status).toBe('verified')
    const inc3 = rem3.status === 'verified' ? rem3.identity.authorityIncarnation : ''
    expect(inc3).not.toBe(inc1)
    expect(inc3).not.toBe(inc2)
    expect(rem3.revision).not.toBe(rem1.revision)

    // Secondary socket disconnect -> unavailable; reconnect -> verified with bumped clientEpoch.
    reportConnectionSocket(remoteSock, 'remote-url', 'closed')
    expect(obs.get().status).toBe('unavailable')
    reportConnectionSocket(remoteSock, 'remote-url', 'open')
    const rem4 = obs.get()
    expect(rem4.status).toBe('verified')
    if (rem4.status === 'verified') {
      expect(rem4.identity.authorityIncarnation).not.toBe(inc3)
    }
    retireConnectionSocket(remoteSock)

    // 2. SSH tunnel loopback port rotation (N2): changing only loopback baseUrl/wsUrl without disconnect or SSH target change stays stable.
    const sshConnBase: HermesConnection = {
      authMode: 'token',
      baseUrl: 'http://127.0.0.1:54111',
      connectionId: 'ssh-box',
      isFullscreen: false,
      logs: [],
      mode: 'remote',
      nativeOverlayWidth: 0,
      profile: 'ops',
      registryScoped: true,
      remoteHost: 'ubuntu@10.0.0.5',
      remoteKind: 'ssh',
      ssh: { port: 2222 },
      token: 'tok-ssh',
      windowButtonPosition: null,
      wsUrl: 'ws://127.0.0.1:54111/ws'
    }
    $connection.set(sshConnBase)
    $gatewayState.set('open')
    $activeGatewayProfile.set('ops')
    setSessionOwnerHint('ssh-sess', { connectionId: 'ssh-box', mode: 'remote', profile: 'ops', targetProfile: 'ops' })
    $selectedStoredSessionId.set('ssh-sess')

    const ssh1 = obs.get()
    expect(ssh1.status).toBe('verified')
    const sshInc1 = ssh1.status === 'verified' ? ssh1.identity.authorityIncarnation : ''

    // Loopback tunnel port alone changes on descriptor refresh while gateway stays open.
    $connection.set({
      ...sshConnBase,
      baseUrl: 'http://127.0.0.1:54999',
      wsUrl: 'ws://127.0.0.1:54999/ws'
    })
    const ssh2 = obs.get()
    expect(ssh2.status).toBe('verified')
    if (ssh2.status === 'verified') {
      expect(ssh2.identity.authorityIncarnation).toBe(sshInc1)
    }

    // Actual gateway disconnect + reconnect on SSH bumps clientEpoch and revokes prior incarnation.
    $gatewayState.set('connecting')
    expect(obs.get().status).toBe('unavailable')
    $gatewayState.set('open')
    const ssh3 = obs.get()
    expect(ssh3.status).toBe('verified')
    if (ssh3.status === 'verified') {
      expect(ssh3.identity.authorityIncarnation).not.toBe(sshInc1)
    }

    // SSH remoteProfile remap also rotates authorityIncarnation.
    const sshInc3 = ssh3.status === 'verified' ? ssh3.identity.authorityIncarnation : ''
    $connectionsRegistry.set({
      ...registryBase,
      connections: registryBase.connections.map(c =>
        c.id === 'ssh-box' ? { ...c, remoteProfile: 'ops-v2' } : c
      )
    })
    setSessionOwnerHint('ssh-sess', {
      connectionId: 'ssh-box',
      mode: 'remote',
      profile: 'ops',
      targetProfile: 'ops-v2'
    })
    const ssh4 = obs.get()
    expect(ssh4.status).toBe('verified')
    if (ssh4.status === 'verified') {
      expect(ssh4.identity.authorityIncarnation).not.toBe(sshInc3)
    }
  })
})
