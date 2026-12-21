/**
 * Per-host exponential backoff with bounded jitter for background
 * `[fleet-roster]` enumeration (`enumerateRegistryAgentSources` in `main.ts`).
 *
 * Pure-Node policy module (zero `electron` imports) so tests drive deterministic
 * clock and jitter values directly through the production interface.
 */

import { isTransientTransportError, readStatusCode } from './api-transport'
import { isCloudMachineNotRunning, isCloudSignInRequired } from './cloud-auth-errors'
import { isGatewayAuthRejection } from './connection-config'

export const FLEET_ROSTER_BACKOFF_SCHEDULE_MS = [10_000, 20_000, 40_000, 80_000, 120_000] as const
export const FLEET_ROSTER_BACKOFF_JITTER_RATIO = 0.2

export interface FleetRosterBackoffOptions {
  jitterRatio?: number
  now?: () => number
  random?: () => number
  scheduleMs?: readonly number[]
}

export interface FleetRosterFailureContext {
  kind?: string
  needsSignIn?: boolean
}

export interface FleetRosterBackoffEntry {
  blockedUntil: number
  consecutive: number
  delayMs: number
}

function isTimeoutFailureMessage(message: string): boolean {
  return (
    message.includes('Timed out connecting to Hermes backend') ||
    message.includes('roster enumeration timed out') ||
    /\(phase=(?:queue_wait|connect|response_wait)\)/i.test(message) ||
    /\btimed?\s*out\b/i.test(message)
  )
}

function isEligibleRosterBackoffError(error: unknown, context?: FleetRosterFailureContext): boolean {
  if (!error || context?.kind === 'local' || context?.needsSignIn === true) {
    return false
  }

  if (
    isGatewayAuthRejection(error) ||
    isCloudSignInRequired(error) ||
    isCloudMachineNotRunning(error) ||
    (typeof error === 'object' &&
      ((error as { isReauthRequired?: unknown }).isReauthRequired === true ||
        (error as { reauthLatched?: unknown }).reauthLatched === true))
  ) {
    return false
  }

  const message = error instanceof Error ? error.message : String(error)

  if (message === 'connect-on-demand') {
    return false
  }

  const statusCode = readStatusCode(error)

  return (
    isTransientTransportError(error) ||
    isTimeoutFailureMessage(message) ||
    (Number.isInteger(statusCode) && statusCode >= 500) ||
    (typeof error === 'object' && (error as { isCloudBackendDown?: unknown }).isCloudBackendDown === true)
  )
}

export class FleetRosterBackoff {
  readonly #entries = new Map<string, FleetRosterBackoffEntry>()
  readonly #jitterRatio: number
  readonly #now: () => number
  readonly #random: () => number
  readonly #scheduleMs: readonly number[]

  constructor(options: FleetRosterBackoffOptions = {}) {
    const schedule = options.scheduleMs ?? FLEET_ROSTER_BACKOFF_SCHEDULE_MS

    if (schedule.length === 0 || schedule.some(delay => !Number.isFinite(delay) || delay <= 0)) {
      throw new Error('FleetRosterBackoff scheduleMs must contain positive finite delays.')
    }

    const jitterRatio = options.jitterRatio ?? FLEET_ROSTER_BACKOFF_JITTER_RATIO

    if (!Number.isFinite(jitterRatio) || jitterRatio < 0 || jitterRatio >= 1) {
      throw new Error('FleetRosterBackoff jitterRatio must be in [0, 1).')
    }

    this.#now = options.now ?? Date.now
    this.#random = options.random ?? Math.random
    this.#scheduleMs = schedule
    this.#jitterRatio = jitterRatio
  }

  shouldSkip(connectionId: string): boolean {
    return this.remainingMs(connectionId) > 0
  }

  remainingMs(connectionId: string): number {
    const key = String(connectionId || '')
    const entry = key ? this.#entries.get(key) : undefined

    if (!entry) {
      return 0
    }

    const remaining = entry.blockedUntil - this.#now()

    return remaining > 0 ? remaining : 0
  }

  recordFailure(
    connectionId: string,
    error: unknown,
    context?: FleetRosterFailureContext
  ): FleetRosterBackoffEntry | null {
    const key = String(connectionId || '')

    if (!key || !isEligibleRosterBackoffError(error, context)) {
      return null
    }

    const currentNow = this.#now()
    const consecutive = (this.#entries.get(key)?.consecutive ?? 0) + 1
    const baseMs = this.#scheduleMs[Math.min(consecutive - 1, this.#scheduleMs.length - 1)]
    const rawFactor = 1 + (this.#random() * 2 - 1) * this.#jitterRatio
    const clampedFactor = Math.min(1 + this.#jitterRatio, Math.max(1 - this.#jitterRatio, rawFactor))
    const delayMs = Math.max(1, Math.round(baseMs * clampedFactor))
    const entry: FleetRosterBackoffEntry = {
      consecutive,
      delayMs,
      blockedUntil: currentNow + delayMs
    }

    this.#entries.set(key, entry)

    return { ...entry }
  }

  recordSuccess(connectionId: string): void {
    const key = String(connectionId || '')

    if (key) {
      this.#entries.delete(key)
    }
  }

  reset(connectionId?: string): void {
    if (connectionId === undefined) {
      this.#entries.clear()

      return
    }

    const key = String(connectionId || '')

    if (key) {
      this.#entries.delete(key)
    }
  }
}
