import { NO_PROJECT_ID } from '@/app/chat/sidebar/projects/workspace-groups'
import { hostHas } from '@/lib/host-capabilities'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { activeGatewayConnectionId } from '@/store/gateway'
import { type AgentProfileRoute, resolveNewChatOwnerRoute } from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import { $projectTree, projectRootCwd, resolveNewSessionCwd } from '@/store/projects'
import {
  $connection,
  $currentCwd,
  $newChatWorkspaceTarget,
  type NewChatWorkspaceTarget,
  setCurrentCwdExplicit
} from '@/store/session'

import { runtimeOwnerProfile } from './runtime-owner'
import { isCrossConnectionCreateRoute } from './session-create-request'

export function normalizeNewChatWorkspaceTarget(target: NewChatWorkspaceTarget): NewChatWorkspaceTarget {
  return typeof target === 'string' ? target.trim() || null : target
}

function routeUsesRemoteRegistryBackend(route: Pick<AgentProfileRoute, 'connectionId'> | null | undefined): boolean {
  if (hostHas('originScopedPrefs')) {
    return false
  }

  const targetId = route?.connectionId?.trim() || activeGatewayConnectionId()?.trim() || ''

  if (!targetId || targetId === 'local') {
    return false
  }

  const registered = $connectionsRegistry.get()?.connections.find(conn => conn.id === targetId)

  if (registered) {
    return registered.kind !== 'local'
  }

  const live = $connection.get()

  return live?.connectionId === targetId && live.registryScoped === true && live.mode === 'remote'
}

/** Resolve the default new-session `cwd` for `route` without leaking another connection's
 *  project scope or Electron's local-host Default Project Dir onto a remote gateway. */
export function resolveNewSessionCwdForRoute(
  route: Pick<AgentProfileRoute, 'connectionId'> | null | undefined = resolveNewChatOwnerRoute(),
  profile?: string
): string {
  if (isCrossConnectionCreateRoute(route)) {
    return ''
  }

  if (routeUsesRemoteRegistryBackend(route)) {
    const scope = $projectScope.get()

    if (scope === NO_PROJECT_ID || scope === ALL_PROJECTS) {
      return ''
    }

    return projectRootCwd($projectTree.get().find(node => node.id === scope))
  }

  return resolveNewSessionCwd(profile)
}

/** Resolve the `cwd` (and stamp `#52589` explicit provenance) for first-send `session.create`. */
export function resolveSendSessionCwd(capturedRoute: AgentProfileRoute | null): string {
  const crossConnection = isCrossConnectionCreateRoute(capturedRoute)
  const workspaceTarget = $newChatWorkspaceTarget.get()
  const explicit = typeof workspaceTarget === 'string'
  setCurrentCwdExplicit(explicit)

  if (workspaceTarget === null) {
    return ''
  }

  if (explicit) {
    return workspaceTarget.trim()
  }

  if (crossConnection || $projectScope.get() === NO_PROJECT_ID) {
    return ''
  }

  return $currentCwd.get().trim() || resolveNewSessionCwdForRoute(capturedRoute)
}

/** Resolve the `cwd` (and stamp `#52589` explicit provenance) for a fresh session tile. */
export function resolveTileSessionCwd(
  optionCwd: null | string | undefined,
  capturedRoute: AgentProfileRoute | null,
  requestedProfile: string
): string {
  const explicit = typeof optionCwd === 'string'
  setCurrentCwdExplicit(explicit)

  if (optionCwd === null) {
    return ''
  }

  if (explicit) {
    return optionCwd.trim()
  }

  return resolveNewSessionCwdForRoute(capturedRoute, runtimeOwnerProfile(capturedRoute, requestedProfile))
}
