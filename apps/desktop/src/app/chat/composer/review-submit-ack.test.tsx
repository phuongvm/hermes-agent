// @vitest-environment jsdom
import { cleanup, render, renderHook } from '@testing-library/react'
import { atom } from 'nanostores'
import type { PropsWithChildren } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PRIMARY_SESSION_VIEW, type SessionView, SessionViewProvider } from '@/app/chat/session-view'
import { TranscriptDirectiveLeaf } from '@/components/assistant-ui/transcript-directive'
import { PaneVisibleContext } from '@/components/pane-shell/pane-visibility'
import type { GroupNode, LayoutNode } from '@/components/pane-shell/tree/model'
import { $activeTreeGroup, $layoutTree } from '@/components/pane-shell/tree/store'
import { createPluginContext } from '@/contrib/plugin'
import {
  TRANSCRIPT_DIRECTIVE_AREA,
  type TranscriptDirectiveContribution,
  type TranscriptDirectiveProps
} from '@/lib/transcript-directives'
import { composerHost } from '@/sdk/composer'
import type { BackendTransitionKind } from '@/store/backend-transition'
import { clearQueuedPrompts } from '@/store/composer-queue'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $activeGatewayProfile, $profiles } from '@/store/profile'
import {
  $activeSessionId,
  $connection,
  $gatewayState,
  $selectedStoredSessionId,
  $sessions,
  _resetSessionOwnerHintsForTests,
  setSessionOwnerHint
} from '@/store/session'
import { $sessionStates, $sessionTiles } from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

import { type ComposerTarget, markActiveComposer, requestComposerSubmit } from './focus'
import { useComposerSubmit } from './hooks/use-composer-submit'
import { ComposerScopeProvider, ComposerSurfaceProvider, MAIN_COMPOSER_SCOPE } from './scope'

function makeRow(id: string, connectionId: string, profile: string): SessionInfo {
  return {
    connection_id: connectionId,
    created_at: 1,
    id,
    message_count: 2,
    model: 'gpt-test',
    profile,
    title: id,
    updated_at: 2
  } as unknown as SessionInfo
}

interface MountedReceiverOpts {
  backendTransition?: BackendTransitionKind | null
  connectionId?: string
  inputDisabled?: boolean
  paneVisible?: boolean
  profile?: string
  queueSessionKey: string | null
  runtimeSessionId?: string | null
  sessionLoading?: boolean
  surfaceId: string
  target: ComposerTarget
}

function mountComposerReceiver({
  backendTransition = null,
  connectionId,
  inputDisabled = false,
  paneVisible = true,
  profile,
  queueSessionKey,
  runtimeSessionId = 'rt-1',
  sessionLoading = false,
  surfaceId,
  target
}: MountedReceiverOpts) {
  const doc = window.document
  const editor = doc.createElement('div')
  editor.dataset.slot = 'composer-rich-input'
  const domLayer = doc.createElement('div')
  if (!paneVisible) {
    domLayer.setAttribute('data-pane-hidden', '')
  }
  const domSurface = doc.createElement('div')
  domSurface.dataset.composerTarget = target
  domSurface.dataset.composerSurfaceId = surfaceId
  domLayer.append(domSurface)
  doc.body.append(domLayer)

  const onSubmit = vi.fn(async () => true)
  const onSteer = vi.fn(async () => true)
  const onSteerHidden = vi.fn(async () => true)

  const Wrapper = ({ children }: PropsWithChildren) => (
    <ComposerScopeProvider
      value={{
        ...MAIN_COMPOSER_SCOPE,
        ...(connectionId ? { connectionId } : {}),
        ...(profile ? { profile } : {}),
        target
      }}
    >
      <ComposerSurfaceProvider value={surfaceId}>
        <PaneVisibleContext.Provider value={paneVisible}>{children}</PaneVisibleContext.Provider>
      </ComposerSurfaceProvider>
    </ComposerScopeProvider>
  )

  const hook = renderHook(
    () =>
      useComposerSubmit({
        activeQueueSessionKey: queueSessionKey,
        activeQueueSessionKeyRef: { current: queueSessionKey },
        attachments: [],
        backendTransition,
        busy: false,
        busyInputMode: 'interrupt',
        clearDraft: vi.fn(),
        disabled: false,
        draftRef: { current: '' },
        draftScopeRef: { current: queueSessionKey },
        drainNextQueued: vi.fn(async () => false),
        editorRef: { current: editor },
        exitQueuedEdit: vi.fn(() => false),
        focusInput: vi.fn(),
        inputDisabled,
        loadIntoComposer: vi.fn(),
        onCancel: vi.fn(),
        onSteer,
        onSteerHidden,
        onSubmit,
        queueCurrentDraft: vi.fn(() => true),
        queueEdit: null,
        queuedPrompts: [],
        sessionId: runtimeSessionId,
        sessionLoading,
        setComposerText: vi.fn(),
        stashAt: vi.fn()
      }),
    { wrapper: Wrapper }
  )

  return {
    domLayer,
    domSurface,
    onSteer,
    onSubmit,
    unmount: () => {
      hook.unmount()
      domLayer.remove()
    }
  }
}

describe('Option B verified composer receiver acknowledgement', () => {
  const disposers: Array<() => void> = []

  beforeEach(() => {
    window.document.body.innerHTML = ''
    markActiveComposer('main')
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
    $connectionsRegistry.set(null)
    $activeGatewayProfile.set('alpha')
    $profiles.set([
      { has_env: false, is_default: true, model: null, name: 'default', path: '/p/default', provider: null, skill_count: 0 },
      { has_env: false, is_default: false, model: null, name: 'alpha', path: '/p/alpha', provider: null, skill_count: 0 },
      { has_env: false, is_default: false, model: null, name: 'beta', path: '/p/beta', provider: null, skill_count: 0 }
    ])
    $sessions.set([
      makeRow('sess-alpha', 'local', 'alpha'),
      makeRow('sess-beta', 'local', 'beta')
    ])
    setSessionOwnerHint('sess-alpha', { connectionId: 'local', mode: 'local', profile: 'alpha' })
    setSessionOwnerHint('sess-beta', { connectionId: 'local', mode: 'local', profile: 'beta' })
    $selectedStoredSessionId.set('sess-alpha')
    $activeSessionId.set('rt-alpha')
    $sessionStates.set({})
    $sessionTiles.set([])
    $layoutTree.set(null)
    $activeTreeGroup.set(null)
  })

  afterEach(() => {
    cleanup()
    while (disposers.length > 0) {
      disposers.pop()?.()
    }
    clearQueuedPrompts('sess-alpha')
    clearQueuedPrompts('sess-beta')
    clearQueuedPrompts('shared-id')
    window.document.body.innerHTML = ''
    markActiveComposer('main')
    $layoutTree.set(null)
    $activeTreeGroup.set(null)
    $selectedStoredSessionId.set(null)
    $activeSessionId.set(null)
    $sessionTiles.set([])
    $sessionStates.set({})
    $sessions.set([])
    $connectionsRegistry.set(null)
    $connection.set(null)
    $gatewayState.set('idle')
    $activeGatewayProfile.set('default')
    $profiles.set([])
    _resetSessionOwnerHintsForTests({ storage: true })
  })

  it('acknowledges and delivers ONLY when a live mounted visible receiver on main or tile verifies matching authority-qualified identity', () => {
    const ctx = createPluginContext('redline', fn => disposers.push(fn))

    // 1. A visible DOM stamp WITHOUT a mounted useComposerSubmit listener MUST return false (unlike legacy requestComposerSubmit).
    const bareDom = window.document.createElement('div')
    bareDom.dataset.composerTarget = 'main'
    bareDom.dataset.composerSurfaceId = 'surf-bare'
    window.document.body.append(bareDom)

    const focusedSnapBare = ctx.reviewBinding!.observeFocused().get()
    expect(focusedSnapBare.status).toBe('verified')
    if (focusedSnapBare.status !== 'verified') {return}

    // Legacy bus returns true on visible DOM stamp without listener, while verified submit MUST fail closed (false).
    expect(requestComposerSubmit('legacy ping', { surfaceId: 'surf-bare', target: 'main' })).toBe(true)
    expect(focusedSnapBare.submit('verified ping')).toBe(false)
    bareDom.remove()

    // 2. Mount real primary receiver + card origin sharing surfaceId 'surf-main-alpha'.
    const mainReceiver = mountComposerReceiver({
      connectionId: 'local',
      profile: 'alpha',
      queueSessionKey: 'sess-alpha',
      runtimeSessionId: 'rt-alpha',
      surfaceId: 'surf-main-alpha',
      target: 'main'
    })
    disposers.push(mainReceiver.unmount)

    let cardOrigin: TranscriptDirectiveProps['origin']
    ctx.register({
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: {
        name: 'rlack',
        render: props => {
          cardOrigin = props.origin
          return <div>card</div>
        }
      } satisfies TranscriptDirectiveContribution,
      id: 'ack'
    })

    const primaryView: SessionView = {
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom<null | string>('rt-alpha'),
      $storedId: $selectedStoredSessionId,
      $transcriptStoredId: atom<null | string>('sess-alpha')
    }

    render(
      <SessionViewProvider value={primaryView}>
        <ComposerScopeProvider value={{ ...MAIN_COMPOSER_SCOPE, connectionId: 'local', profile: 'alpha', target: 'main' }}>
          <ComposerSurfaceProvider value="surf-main-alpha">
            <TranscriptDirectiveLeaf text="::rlack" />
          </ComposerSurfaceProvider>
        </ComposerScopeProvider>
      </SessionViewProvider>
    )

    const cardSnap = ctx.reviewBinding!.observe(cardOrigin!).get()
    expect(cardSnap.status).toBe('verified')
    if (cardSnap.status !== 'verified') {return}

    expect(cardSnap.submit('⁂ redline — batch 1')).toBe(true)
    expect(mainReceiver.onSubmit).toHaveBeenCalledTimes(1)
    expect(mainReceiver.onSubmit).toHaveBeenCalledWith(
      '⁂ redline — batch 1',
      expect.objectContaining({ attachments: [], composerScope: 'sess-alpha' })
    )

    // 3. Also verify a mounted tile:<id> receiver when focus is on that tile.
    $sessionTiles.set([
      {
        ownerRoute: { connectionId: 'local', mode: 'local', profile: 'beta' },
        runtimeId: 'rt-beta',
        storedSessionId: 'sess-beta'
      }
    ])
    const gMain: GroupNode = { active: 'workspace', id: 'g-main', panes: ['workspace'], type: 'group' }
    const gTile: GroupNode = {
      active: 'session-tile:sess-beta',
      id: 'g-tile',
      panes: ['session-tile:sess-beta'],
      type: 'group'
    }
    const tree: LayoutNode = { children: [gMain, gTile], id: 'root', orientation: 'row', type: 'split', weights: [0.5, 0.5] }
    $layoutTree.set(tree)
    $activeTreeGroup.set('g-tile')

    const tileReceiver = mountComposerReceiver({
      connectionId: 'local',
      profile: 'beta',
      queueSessionKey: 'sess-beta',
      runtimeSessionId: 'rt-beta',
      surfaceId: 'surf-tile-beta',
      target: 'tile:sess-beta'
    })
    disposers.push(tileReceiver.unmount)

    const tileFocusedSnap = ctx.reviewBinding!.observeFocused().get()
    expect(tileFocusedSnap.status).toBe('verified')
    if (tileFocusedSnap.status !== 'verified') {return}

    expect(tileFocusedSnap.submit('⁂ redline — tile batch')).toBe(true)
    expect(tileReceiver.onSubmit).toHaveBeenCalledTimes(1)
    expect(tileReceiver.onSubmit).toHaveBeenCalledWith(
      '⁂ redline — tile batch',
      expect.objectContaining({ attachments: [], composerScope: 'sess-beta' })
    )
    expect(mainReceiver.onSubmit).toHaveBeenCalledTimes(1)
  })

  it('returns false with zero dispatch and zero fallback when surface is hidden, replaced, loading, disabled, or owned by a different namespace', () => {
    const sharedId = 'shared-id'
    $sessions.set([
      makeRow(sharedId, 'local', 'alpha'),
      makeRow(sharedId, 'local', 'beta')
    ])
    setSessionOwnerHint(sharedId, { connectionId: 'local', mode: 'local', profile: 'alpha' })
    setSessionOwnerHint(sharedId, { connectionId: 'local', mode: 'local', profile: 'beta' })
    $selectedStoredSessionId.set(sharedId)
    $activeGatewayProfile.set('alpha')

    const ctx = createPluginContext('redline', fn => disposers.push(fn))

    // Wrong-owner receiver: surfaceId matches 'surf-shared', target is 'main', sessionId is 'shared-id',
    // BUT mounted receiver scope belongs to profile 'beta' while binding expects profile 'alpha'!
    const wrongOwnerReceiver = mountComposerReceiver({
      connectionId: 'local',
      profile: 'beta',
      queueSessionKey: sharedId,
      runtimeSessionId: 'rt-beta',
      surfaceId: 'surf-shared',
      target: 'main'
    })

    const snapAlpha = ctx.reviewBinding!.observeFocused().get()
    expect(snapAlpha.status).toBe('verified')
    if (snapAlpha.status !== 'verified') {return}
    expect(snapAlpha.identity.profile).toBe('alpha')

    expect(snapAlpha.submit('must not deliver to beta')).toBe(false)
    expect(wrongOwnerReceiver.onSubmit).not.toHaveBeenCalled()
    wrongOwnerReceiver.unmount()

    // Hidden pane -> false, 0 calls
    const hiddenReceiver = mountComposerReceiver({
      connectionId: 'local',
      paneVisible: false,
      profile: 'alpha',
      queueSessionKey: sharedId,
      surfaceId: 'surf-hidden',
      target: 'main'
    })
    const snapHidden = ctx.reviewBinding!.observeFocused().get()
    if (snapHidden.status === 'verified') {
      expect(snapHidden.submit('hidden')).toBe(false)
    }
    expect(hiddenReceiver.onSubmit).not.toHaveBeenCalled()
    hiddenReceiver.unmount()

    // Loading session -> false, 0 calls
    const loadingReceiver = mountComposerReceiver({
      connectionId: 'local',
      profile: 'alpha',
      queueSessionKey: sharedId,
      sessionLoading: true,
      surfaceId: 'surf-loading',
      target: 'main'
    })
    const snapLoading = ctx.reviewBinding!.observeFocused().get()
    expect(snapLoading.status).toBe('verified')
    if (snapLoading.status === 'verified') {
      expect(snapLoading.submit('while loading')).toBe(false)
    }
    expect(loadingReceiver.onSubmit).not.toHaveBeenCalled()
    loadingReceiver.unmount()

    // Disabled / backend-switching composer -> false, 0 calls
    const disabledReceiver = mountComposerReceiver({
      connectionId: 'local',
      inputDisabled: true,
      profile: 'alpha',
      queueSessionKey: sharedId,
      surfaceId: 'surf-disabled',
      target: 'main'
    })
    const snapDisabled = ctx.reviewBinding!.observeFocused().get()
    expect(snapDisabled.status).toBe('verified')
    if (snapDisabled.status === 'verified') {
      expect(snapDisabled.submit('while disabled')).toBe(false)
    }
    expect(disabledReceiver.onSubmit).not.toHaveBeenCalled()
    disabledReceiver.unmount()

    // Replaced surfaceId -> false, 0 calls; while legacy composerHost.submit remains unchanged on visible main surface.
    const validReceiver = mountComposerReceiver({
      connectionId: 'local',
      profile: 'alpha',
      queueSessionKey: sharedId,
      surfaceId: 'surf-original',
      target: 'main'
    })
    disposers.push(validReceiver.unmount)

    const snapBeforeReplace = ctx.reviewBinding!.observeFocused().get()
    expect(snapBeforeReplace.status).toBe('verified')
    if (snapBeforeReplace.status !== 'verified') {return}

    // Simulate ChatView remounting onto a new surfaceId before submit runs.
    validReceiver.domSurface.dataset.composerSurfaceId = 'surf-replaced'
    expect(snapBeforeReplace.submit('after replace')).toBe(false)
    expect(validReceiver.onSubmit).not.toHaveBeenCalled()

    // Legacy composerHost.submit still works unchanged for unrelated plugins.
    validReceiver.domSurface.dataset.composerSurfaceId = 'surf-original'
    expect(composerHost.submit(sharedId, 'legacy host submit')).toBe(true)
    expect(validReceiver.onSubmit).toHaveBeenCalledTimes(1)
  })
})
