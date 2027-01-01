// Dial failures the secondary redial ladder (store/gateway.ts reconnectSecondary)
// treats as permanent for a scoped socket, and the stalled dials it budgets.

import {
  type ConnectionState,
  isRelayGatewayCloseCode,
  isStableOpen,
  reconnectBackoffDelayMs
} from '@hermes/shared'

import { isGatewayReauthError } from '@/lib/gateway-reauth-error'
import { errorKind } from '@/lib/identity-trace'
import { isTimeoutError } from '@/lib/with-timeout'
import { noteCloudRowDialOutcome } from '@/store/cloud-dial-failure'
import { gatewayState } from '@/store/gateway-registry-state'
import { clearTimer, isOpen, type Secondary } from '@/store/gateway-socket-entry'
import { noteGatewayStopped } from '@/store/gateway-stopped'
import { noteMachineUpdating } from '@/store/machine-updating'

export const errorText = (error: unknown): string => (error instanceof Error ? error.message : String(error ?? ''))

// Electron's getConnectionFor rejects with `No connection with id "…"` when
// the registry entry is gone. That is a permanent condition for the scoped
// socket, unlike transient transport errors.
export function isMissingConnectionError(error: unknown): boolean {
  return errorText(error).includes('No connection with id')
}

// Electron's spawn guard (assertLocalProfileCanStart) rejects with these when
// the profile's directory is gone or its DELETE is still in flight. For a
// renderer socket that condition is permanent: the backend it reconnects to
// can never come back, and every retry hammers the guard (#88769).
export function isMissingProfileError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? '')

  return message.includes('no longer exists') || message.includes('is being deleted')
}

/** The close reason when a secondary's dial failed for good, else null. The registry no longer
 *  knows its connection (removed while it backed off), or Electron's deletion guard reports the
 *  profile itself gone or mid-delete: retrying can never succeed and hammers the spawn guard every
 *  backoff tick (#88769). */
export function permanentDialLoss(entry: Pick<Secondary, 'connectionId'>, error: unknown): null | string {
  const lost = (entry.connectionId && isMissingConnectionError(error)) || isMissingProfileError(error)

  return lost ? `connection or profile gone: ${errorKind(error)}` : null
}

// Consecutive STALLED automatic dials (a pool-slot wait or the 20s dial
// timeout, never a fast transport error) before a secondary parks. A
// tile-pinned scope stays wantOpen for the tile's lifetime, so an owner
// backend that keeps losing its slot wait otherwise re-queues a background
// spawn on every backoff tick forever — the queue/timeout treadmill in
// #103375. Fast failures (a gateway restarting, ECONNREFUSED) keep the
// ordinary unbounded backoff: they cost nothing and the socket must come back
// on its own. Parking keeps the entry; an explicit open of the scope
// (openGatewayForAgent foreground, ensureGatewayForAgent,
// ensureActiveGatewayOpen) re-arms it with a fresh budget, and the keeper
// retries it slowly (reviveDueStallPark).
export const SECONDARY_STALLED_DIAL_BUDGET = 3

// A stall-parked scope (remote powered off, VPN down) gets one fresh keeper attempt
// on this doubling, capped cadence so it reconnects by itself once the host
// answers. A permanently refused start never does: that needs the user's repair.
const STALL_PARK_RETRY_BASE_MS = 60_000
const STALL_PARK_RETRY_MAX_MS = 5 * 60_000

/** True while *entry* is parked on its stalled-dial budget awaiting a slow keeper retry. */
export function isStallParked(entry: Pick<Secondary, 'stallRetryAt' | 'wantOpen'>): boolean {
  return !entry.wantOpen && entry.stallRetryAt !== null
}

/** Park a scope whose stall budget ran out, scheduling its next keeper attempt and parking closed
 *  background sibling scopes of the same saved connection onto the shared slow-retry deadline. */
export function parkStalledSecondary(entry: Secondary): void {
  const now = Date.now()
  entry.stallParks += 1
  const retryAt = now + Math.min(STALL_PARK_RETRY_MAX_MS, STALL_PARK_RETRY_BASE_MS * 2 ** (entry.stallParks - 1))
  clearTimer(entry)
  entry.stallRetryAt = retryAt
  entry.wantOpen = false
  entry.stalledDials = 0

  if (!entry.connectionId) {
    return
  }

  for (const other of gatewayState().secondaries.values()) {
    if (
      other !== entry &&
      other.connectionId === entry.connectionId &&
      !isOpen(other.gateway) &&
      !other.connectWakes &&
      !(Number.isFinite(other.activationLeaseUntil) && other.activationLeaseUntil > now)
    ) {
      clearTimer(other)
      other.wantOpen = false
      other.stalledDials = 0
      other.stallParks = Math.max(other.stallParks, entry.stallParks)
      other.stallRetryAt = retryAt
    }
  }
}

/** A fresh stall budget with no slow retry pending: an explicit re-arm or a permanent park. */
export function resetDialBudget(entry: Secondary, wantOpen: boolean): void {
  entry.wantOpen = wantOpen
  entry.stalledDials = 0
  entry.stallRetryAt = null
}

/** An open socket: the next stall parking starts the slow retry from its shortest wait. */
export function forgetStallParks(entry: Secondary): void {
  entry.stalledDials = 0
  entry.stallParks = 0
  entry.stallRetryAt = null
}

/** Keeper tick: re-arm a stall-parked scope for ONE dial once its slow retry is due. */
export function reviveDueStallPark(entry: Secondary): void {
  if (entry.wantOpen || entry.stallRetryAt === null || Date.now() < entry.stallRetryAt) {
    return
  }

  entry.stallRetryAt = null
  entry.wantOpen = true
  entry.stalledDials = SECONDARY_STALLED_DIAL_BUDGET - 1
}

const STALLED_DIAL_MESSAGES = [
  'timed out while waiting for a free slot',
  'no WebSocket open within',
  'Timed out connecting to Hermes backend',
  'Timed out connecting to profile'
] as const

// A dial that waited out its budget (or a backend slot) rather than failing fast. The secondary
// ladder parks a scope after SECONDARY_STALLED_DIAL_BUDGET of these in a row (#103375).
export function isStalledDialError(error: unknown): boolean {
  if (isTimeoutError(error)) {
    return true
  }

  const message = error instanceof Error ? error.message : String(error ?? '')

  return STALLED_DIAL_MESSAGES.some(pattern => message.includes(pattern))
}

/** Account for one failed automatic/background dial against the stalled-dial budget (shared across
 *  closed scopes of the same connection), parking when SECONDARY_STALLED_DIAL_BUDGET is reached. */
export function noteStalledDialFailure(entry: Secondary, error: unknown): boolean {
  if (!isStalledDialError(error) || isStallParked(entry)) {
    return false
  }

  const siblings: Secondary[] = []
  let maxStalls = entry.stalledDials

  if (entry.connectionId) {
    for (const other of gatewayState().secondaries.values()) {
      if (
        other !== entry &&
        other.connectionId === entry.connectionId &&
        !isOpen(other.gateway) &&
        !isStallParked(other)
      ) {
        siblings.push(other)
        maxStalls = Math.max(maxStalls, other.stalledDials)
      }
    }
  }

  const next = maxStalls + 1
  entry.stalledDials = next

  if (next >= SECONDARY_STALLED_DIAL_BUDGET) {
    parkStalledSecondary(entry)

    return true
  }

  for (const other of siblings) {
    other.stalledDials = Math.max(other.stalledDials, next)
  }

  return false
}

// What a relay says (`gateway_unavailable: <reason>`) while the gateway behind it is there but does not answer yet.
const STILL_COMING_UP = /gateway_unavailable: (dial_timeout|gateway_(draining|starting))/

/** The state to show for a socket: a relay that waits for a stuck or starting gateway closes every dial
 *  after 10 s, and the redial follows. That is one long connect, not a machine that keeps going away. */
export function shownSocketState(gateway: Secondary['gateway'], state: ConnectionState): ConnectionState {
  return state === 'closed' && STILL_COMING_UP.test(gateway.lastSocketClose?.reason ?? '') ? 'connecting' : state
}

/** Whether a request was turned away only because its machine is being redialed. */
export const isRedialingError = (error: unknown): boolean => errorText(error).includes('is reconnecting; retry after it settles')

/** Update backoff/cooldown history when a secondary socket disconnects, logging relay closes (4513/4514). */
export function recordSecondaryDisconnect(entry: Secondary): void {
  const close = entry.gateway.lastSocketClose

  if (close && isRelayGatewayCloseCode(close.code)) {
    console.warn(
      `[gateway] scope="${entry.scope}" disconnected by relay (code=${close.code}${close.reason ? `, reason=${close.reason}` : ''})`
    )
  }

  if (entry.openedAt !== null) {
    noteGatewayStopped(entry.connectionId ?? null, null)
  }

  // Same stable-open rule as the primary (#83134): an accept-then-close socket
  // is a failed attempt, so the ladder resets only after a socket that lived.
  if (isStableOpen(entry.openedAt)) {
    entry.reconnectAttempt = 0
    gatewayState().dialFailures.delete(entry.scope)
  } else if (entry.openedAt !== null) {
    recordDialFailure(entry)
  }

  entry.openedAt = null
}

export function recordDialFailure(
  entry: Pick<Secondary, 'connectionId' | 'scope'>,
  error?: unknown,
  ownerProbe = false
): void {
  // Auth rejection has its own ledger (reauthFailures) that already fails background callers fast.
  if (error !== undefined && isGatewayReauthError(error)) {
    return
  }

  const shown = gatewayState().activeKey === entry.scope

  if (shown) {
    noteMachineUpdating(error)
  }

  noteGatewayStopped(entry.connectionId ?? null, error, shown)

  const previous = gatewayState().dialFailures.get(entry.scope)

  gatewayState().dialFailures.set(entry.scope, {
    at: Date.now(),
    ownerProbe,
    streak: (previous?.streak ?? 0) + 1,
    connectionId: entry.connectionId ?? null
  })
}

/** True while a background caller must leave redialing to the ladder: the scope's last dial
 *  failed (or its socket died before RECONNECT_STABLE_OPEN_MS) inside a window that widens with
 *  the failure streak, on the same ceilings as the reconnect ladder. History clears on proof of
 *  health (a served RPC, or a socket that lived) and on a fresh start (foreground re-arm, connection
 *  removal, full teardown) — never on a bare open, so an accept-then-close backend keeps escalating. */
export function backgroundDialCoolingDown(scope: string, now = Date.now()): boolean {
  return coolingDown(gatewayState().dialFailures.get(scope), now)
}

function coolingDown(failure: undefined | { at: number; streak: number }, now: number): boolean {
  return failure !== undefined && now - failure.at < reconnectBackoffDelayMs(failure.streak - 1, { jitter: false })
}

/** True while ANOTHER scope of the same saved connection is cooling down. Every profile scope of a
 *  connection dials the same gateway, and each dial mints that gateway's one-use ws-ticket (an
 *  oauth row: a pass exchange too), so a gateway that keeps refusing or dropping sockets must back
 *  off per connection, not once per profile ladder running side by side. */
export function connectionDialCoolingDown(entry: Pick<Secondary, 'connectionId' | 'scope'>, now = Date.now()): boolean {
  if (!entry.connectionId) {
    return false
  }

  for (const [scope, failure] of gatewayState().dialFailures) {
    if (scope !== entry.scope && failure.connectionId === entry.connectionId && coolingDown(failure, now)) {
      return true
    }
  }

  return false
}

function findStallParkedSibling(entry: Pick<Secondary, 'connectionId' | 'scope'>): Secondary | undefined {
  if (!entry.connectionId) {
    return undefined
  }

  for (const other of gatewayState().secondaries.values()) {
    if (other.scope !== entry.scope && other.connectionId === entry.connectionId && isStallParked(other)) {
      return other
    }
  }

  return undefined
}

/** True while ANOTHER scope of the same saved connection is stall-parked (`!wantOpen && stallRetryAt !== null`).
 *  Every profile scope of a connection reaches the same gateway host, so once one scope exhausts its stalled-dial
 *  budget and parks for the keeper's slow retry, background sibling scopes must not each burn their own
 *  3 × 15s dial timeouts against that offline host. */
export function connectionStallParked(entry: Pick<Secondary, 'connectionId' | 'scope'>): boolean {
  return findStallParkedSibling(entry) !== undefined
}

/** Adopt an existing sibling stall-park on a newly created automatic-reconnect scope so it waits for the
 *  same keeper deadline instead of starting a fresh 3-dial ladder against an already-parked host. */
export function adoptConnectionStallPark(entry: Secondary): boolean {
  const other = findStallParkedSibling(entry)

  if (!other) {
    return false
  }

  clearTimer(entry)
  entry.wantOpen = false
  entry.stalledDials = 0
  entry.stallParks = Math.max(entry.stallParks, other.stallParks)
  entry.stallRetryAt = other.stallRetryAt

  return true
}

/** Fail background dials fast when a sibling scope of the same connection is already stall-parked. */
export function assertBackgroundDialUnparked(
  connectionId: null | string,
  profile: string,
  scope: string,
  existing: Secondary | undefined,
  foregroundAllowed: boolean
): void {
  if (!foregroundAllowed && !isOpen(existing?.gateway ?? null) && connectionStallParked({ connectionId, scope })) {
    throw new Error(`Backend for "${profile}" is parked; open it to retry.`)
  }
}

/** Re-arm *entry* on a foreground open, or fail fast when a background caller hits a parked/reauth-blocked scope. */
export function rearmSecondary(entry: Secondary, priority: 'background' | 'foreground' = 'foreground'): void {
  const g = gatewayState()
  const reauthError = g.reauthFailures.get(entry.scope)?.error

  if (priority !== 'foreground') {
    if (reauthError) {
      throw reauthError
    }

    if (!entry.wantOpen || (!isOpen(entry.gateway) && connectionStallParked(entry))) {
      throw new Error(`Backend for "${entry.profile}" is parked; open it to retry.`)
    }

    return
  }

  // Polling must not lift parking or refill the retry budget.
  g.reauthFailures.delete(entry.scope)
  g.dialFailures.delete(entry.scope)
  resetDialBudget(entry, true)
}

/** Normalize request-lease fields on older dev-HMR Secondary entries before leasing or retaining. */
export function ensureSecondaryLeaseFields(entry: Secondary): void {
  if (!Number.isFinite(entry.activeRequests)) {
    entry.activeRequests = 0
  }

  if (typeof entry.retained !== 'boolean') {
    entry.retained = true
  }
}

/** Prepare an automatic-reconnect keeper tick, adopting any sibling stall-park on a fresh entry and
 *  reviving due stall-parks; returns whether the caller should run `reconnectSecondary` now. */
export function shouldRunAutomaticReconnect(entry: Secondary, freshlyCreated: boolean): boolean {
  if (freshlyCreated) {
    adoptConnectionStallPark(entry)
  }

  reviveDueStallPark(entry)

  return !entry.connectPromise && entry.reconnectTimer === null
}

/** Record a stalled background dial error when the dial was not an explicit foreground/user action. */
export function noteBackgroundDialStall(entry: Secondary, error: unknown, foregroundAllowed: boolean): void {
  if (!foregroundAllowed) {
    noteStalledDialFailure(entry, error)
  }
}

/** Clear *entry*'s stall history on socket open and wake any stall-parked sibling scopes on its connection. */
export function noteSecondaryOpenedStallState(entry: Secondary, schedule: (other: Secondary) => void): void {
  forgetStallParks(entry)
  entry.openedAt = Date.now()
  clearTimer(entry)

  if (!entry.connectionId) {
    return
  }

  for (const other of gatewayState().secondaries.values()) {
    if (other !== entry && other.connectionId === entry.connectionId && isStallParked(other)) {
      forgetStallParks(other)
      other.reconnectAttempt = 0
      other.wantOpen = true
      schedule(other)
    }
  }
}

/** True while NO scope of the connection is open and ANOTHER scope already has an automatic reconnect dial in flight.
 *  Serializes concurrent background reconnect probes per connection while reachability is unproven so N dropped profile
 *  scopes on an offline host do not all burn 15s WebSocket open timeouts simultaneously on the same backoff rung; once
 *  one socket opens, siblings reconnect without single-file queuing. */
export function connectionReconnectInFlight(entry: Pick<Secondary, 'connectionId' | 'scope'>): boolean {
  if (!entry.connectionId) {
    return false
  }

  let reconnecting = false

  for (const other of gatewayState().secondaries.values()) {
    if (other.scope === entry.scope || other.connectionId !== entry.connectionId) {
      continue
    }

    if (isOpen(other.gateway)) {
      return false
    }

    reconnecting ||= other.reconnecting
  }

  return reconnecting
}

/** One dial of *entry* settled: its Cloud outcome (`noteCloudRowDialOutcome`) is recorded only while
 *  *entry* still owns its scope, so a replaced entry's late answer never undoes a repair. Returns
 *  whether a real failure now stands (the socket then parks until the user opens it again). */
export function noteSecondaryCloudOutcome(entry: Secondary, err: unknown): boolean {
  return gatewayState().secondaries.get(entry.scope) === entry && noteCloudRowDialOutcome(entry.connectionId, err)
}
