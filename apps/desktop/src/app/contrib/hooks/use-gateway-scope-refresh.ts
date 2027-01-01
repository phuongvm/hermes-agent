import { useEffect, useRef } from 'react'

import { $configSaved } from '@/store/config-saved'
import { $activeGatewayProfile } from '@/store/profile'
import { $bareComposerWriteSeq, getComposerSelectionScope } from '@/store/session'

export interface GatewayScopeRefreshParams {
  activeConnectionId: string | null
  activeGatewayProfile: string
  gatewayState: string
  refreshCurrentModel: (force?: boolean, invalidateInFlight?: boolean) => Promise<unknown> | unknown
  refreshHermesConfig: (force?: boolean) => Promise<unknown> | unknown
  refreshActiveProfile: () => Promise<unknown> | unknown
  onScopeChanged?: () => void
}

/**
 * Coordinates scope-forced and reconnect refresh ownership for model, config,
 * and profile state.
 *
 * When the active backend scope changes (connection or profile):
 * - Computes whether the model refresh should force-reseed the Settings default
 *   (preserving manual picks across cold-boot hydration and bare-scope owner returns).
 * - If gateway is 'open', immediately fires refreshes.
 * - If gateway is not 'open', suppresses requests and defers them.
 *
 * When the gateway transitions to 'open' with a pending deferred refresh:
 * - Emits exactly one refresh sequence and clears the pending flag.
 */
export function useGatewayScopeRefresh({
  activeConnectionId,
  activeGatewayProfile,
  gatewayState,
  refreshCurrentModel,
  refreshHermesConfig,
  refreshActiveProfile,
  onScopeChanged
}: GatewayScopeRefreshParams): {
  isPendingRefresh: () => boolean
} {
  const gatewayScope = `${activeConnectionId ?? ''}\0${activeGatewayProfile}`
  const lastGatewayScopeRef = useRef({
    composerScope: getComposerSelectionScope(),
    connectionId: activeConnectionId,
    profile: activeGatewayProfile,
    scope: gatewayScope
  })
  const barePickOwnerRef = useRef<null | string>(
    getComposerSelectionScope() === '' && activeConnectionId ? activeGatewayProfile : null
  )
  const pendingGatewayScopeRefreshRef = useRef(false)
  const pendingForceModelReseedRef = useRef(false)

  // A setting changed from a chat reply should reach the same live stores as a Settings save.
  useEffect(() => $configSaved.listen(() => void refreshHermesConfig()), [refreshHermesConfig])

  useEffect(() => {
    return $bareComposerWriteSeq?.listen?.(() => {
      barePickOwnerRef.current = $activeGatewayProfile.get()
    })
  }, [])

  useEffect(() => {
    const prev = lastGatewayScopeRef.current

    if (gatewayScope === prev.scope) {
      return
    }

    const nextComposerScope = getComposerSelectionScope()

    lastGatewayScopeRef.current = {
      composerScope: nextComposerScope,
      connectionId: activeConnectionId,
      profile: activeGatewayProfile,
      scope: gatewayScope
    }
    onScopeChanged?.()

    const isInitialConnectionHydration = !prev.connectionId && Boolean(activeConnectionId)

    if (isInitialConnectionHydration && nextComposerScope === '') {
      barePickOwnerRef.current = activeGatewayProfile
    }

    const bareProfileChanged =
      barePickOwnerRef.current !== null
        ? barePickOwnerRef.current !== activeGatewayProfile
        : !isInitialConnectionHydration && (prev.composerScope === '' || prev.connectionId === activeConnectionId)
    const forceModelReseed = !isInitialConnectionHydration && nextComposerScope === '' && bareProfileChanged

    if (gatewayState !== 'open') {
      pendingGatewayScopeRefreshRef.current = true
      pendingForceModelReseedRef.current = forceModelReseed
      return
    }

    pendingGatewayScopeRefreshRef.current = false
    pendingForceModelReseedRef.current = false
    void refreshCurrentModel(forceModelReseed, true)
    void refreshHermesConfig(true)
    void refreshActiveProfile()
  }, [
    activeConnectionId,
    activeGatewayProfile,
    gatewayScope,
    gatewayState,
    onScopeChanged,
    refreshActiveProfile,
    refreshCurrentModel,
    refreshHermesConfig
  ])

  useEffect(() => {
    if (gatewayState === 'open' && pendingGatewayScopeRefreshRef.current) {
      const forceModelReseed = pendingForceModelReseedRef.current
      pendingGatewayScopeRefreshRef.current = false
      pendingForceModelReseedRef.current = false
      void refreshCurrentModel(forceModelReseed, true)
      void refreshHermesConfig(true)
      void refreshActiveProfile()
    }
  }, [
    gatewayState,
    refreshActiveProfile,
    refreshCurrentModel,
    refreshHermesConfig
  ])

  return {
    isPendingRefresh: () => pendingGatewayScopeRefreshRef.current
  }
}
