import type { HermesGateway } from '@/hermes'
import { translateNow } from '@/i18n'
import { $gatewayActivationEpoch } from '@/store/gateway-activation-epoch'
import { isTerminalSignedOut, normalizeBaseUrl } from '@/store/auth-terminal-state'

export interface ReconnectOwnerKey {
  connectionId?: string | null
  basePath?: string | null
  profile?: string | null
  windowId?: string | null
  logicalOwner?: string | null
}

export function buildReconnectOwnerKey(key: ReconnectOwnerKey): string {
  const conn = key.connectionId || 'default'
  const endpoint = key.basePath ? normalizeBaseUrl(key.basePath) : 'default'
  const prof = key.profile || 'default'
  const win = key.windowId || 'main'
  const owner = key.logicalOwner || 'primary'
  return `${conn}::${endpoint}::${prof}::${win}::${owner}`
}

export type GatewayReconnectSource = 'manual' | 'restart-followthrough'

export interface PrimaryGatewayRecoveryResult {
  gateway: HermesGateway | null
  reauthError: unknown
}

type PrimaryGatewayRecoveryHandler = () => Promise<PrimaryGatewayRecoveryResult>

const primaryRecoveryHandlers = new WeakMap<HermesGateway, PrimaryGatewayRecoveryHandler>()

export function registerPrimaryGatewayRecovery(
  gateway: HermesGateway,
  handler: PrimaryGatewayRecoveryHandler
): () => void {
  primaryRecoveryHandlers.set(gateway, handler)

  return () => {
    if (primaryRecoveryHandlers.get(gateway) === handler) {
      primaryRecoveryHandlers.delete(gateway)
    }
  }
}

export function recoverRegisteredPrimaryGateway(
  gateway: HermesGateway
): Promise<PrimaryGatewayRecoveryResult> | null {
  const handler = primaryRecoveryHandlers.get(gateway)

  return handler ? handler() : null
}

export interface GatewayReconnectOptions {
  /**
   * Drop any cached remote backend descriptor before re-dialing instead of
   * trusting the public `/api/status` liveness probe (used by explicit 401/403
   * auth-failure recovery).
   */
  forceRevalidate?: boolean
  /**
   * Why the reconnect is running. `'manual'` (default) is an explicit user
   * recovery — the handler may unconditionally re-dial, including retrying a
   * credential that requires sign-in. `'restart-followthrough'` is the
   * automatic hand-off after a gateway restart: the socket often SURVIVED
   * (the restart targets the messaging gateway, not this client's backend),
   * so the handler probes first instead of force-closing a healthy socket.
   */
  source?: GatewayReconnectSource
}

type GatewayReconnectHandler = (options?: GatewayReconnectOptions) => Promise<void> | void

const activeHandlers = new Map<string, GatewayReconnectHandler>()
const inFlightPromises = new Map<string, { promise: Promise<void>; forced: boolean }>()

export function registerGatewayReconnect(
  handler: GatewayReconnectHandler,
  key: ReconnectOwnerKey = {}
): () => void {
  const ownerKey = buildReconnectOwnerKey(key)
  activeHandlers.set(ownerKey, handler)

  return () => {
    if (activeHandlers.get(ownerKey) === handler) {
      activeHandlers.delete(ownerKey)
    }
  }
}

export function reconnectGateway(options: GatewayReconnectOptions & ReconnectOwnerKey = {}): Promise<void> {
  const key = options
  if (isTerminalSignedOut(key.basePath)) {
    const err = new Error('Authentication required (signed-out)')
    Object.assign(err, { statusCode: 401, code: 'ERR_SIGNED_OUT' })
    return Promise.reject(err)
  }

  const ownerKey = buildReconnectOwnerKey(key)
  const existing = inFlightPromises.get(ownerKey)
  if (existing) {
    if (!options.forceRevalidate || existing.forced) return existing.promise
    const epoch = $gatewayActivationEpoch.get()
    const owner = activeHandlers.get(ownerKey)
    return existing.promise.catch(() => undefined).then(() =>
      activeHandlers.get(ownerKey) === owner && $gatewayActivationEpoch.get() === epoch
        ? reconnectGateway(options) : undefined
    )
  }

  const handler = activeHandlers.get(ownerKey)
  if (!handler) {
    return Promise.reject(new Error(`Gateway reconnect is unavailable for ${ownerKey}`))
  }

  const promise = Promise.resolve()
    .then(() => handler({ source: options.source, forceRevalidate: options.forceRevalidate }))
    .finally(() => {
      if (inFlightPromises.get(ownerKey)?.promise === promise) {
        inFlightPromises.delete(ownerKey)
      }
    })

  inFlightPromises.set(ownerKey, { promise, forced: options.forceRevalidate === true })
  return promise
}

/** Toast button that re-dials the active connection — attached wherever a
 *  send fails because Hermes is offline (sudo/secret/approval prompts …). */
export function reconnectAction(): { label: string; onClick: () => void } {
  return {
    label: translateNow('prompts.reconnect'),
    onClick: () => void reconnectGateway().catch(() => undefined)
  }
}
