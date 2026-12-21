/**
 * Exponential-backoff circuit breaker for primary remote backend startup
 * (`startHermes` + `handleHermesApiRequest` in `main.ts`).
 *
 * Bounds transient upstream outage retry storms (HTTP 502 / 503 / 530 /
 * transport timeouts) on a `2s -> 5s -> 10s -> 30s` cap schedule with a
 * single-flight `HALF_OPEN` recovery probe and immediate reset on explicit
 * user retry, reconnect, configuration apply, or wake recovery.
 *
 * Pure-Node policy module (zero `electron` imports).
 */

import { readStatusCode } from './api-transport'

export const PRIMARY_REMOTE_BOOT_BACKOFF_MS = [2_000, 5_000, 10_000, 30_000] as const

export type PrimaryRemoteBootBreakerState = 'CLOSED' | 'COOLDOWN' | 'HALF_OPEN'

export interface PrimaryRemoteBootBreakerOptions {
  now?: () => number
  scheduleMs?: readonly number[]
}

export interface PrimaryRemoteBootFailureRecord {
  blockedUntil: number
  delayMs: number
  rung: number
}

export interface PrimaryRemoteBootBreakerSnapshot {
  remainingMs: number
  rung: number
  state: PrimaryRemoteBootBreakerState
}

export class BackendUnavailableCooldownError extends Error {
  readonly code = 'backend_unavailable' as const
  readonly retryAfterMs: number
  readonly silentCooldown = true as const
  readonly statusCode?: number

  constructor(retryAfterMs: number, lastError?: unknown) {
    const safeRetryMs = Math.max(0, Math.ceil(retryAfterMs))
    const upstreamMessage =
      lastError instanceof Error && lastError.message ? ` (${lastError.message})` : ''

    super(
      `Primary remote Hermes backend is temporarily unavailable; retrying after ${Math.max(1, Math.ceil(safeRetryMs / 1000))}s cooldown${upstreamMessage}.`,
      lastError !== undefined ? { cause: lastError } : undefined
    )
    this.name = 'BackendUnavailableCooldownError'
    this.retryAfterMs = safeRetryMs

    const sourceStatus = readStatusCode(lastError)

    if (Number.isInteger(sourceStatus) && sourceStatus > 0) {
      this.statusCode = sourceStatus
    }
  }
}

export function isSilentCooldownError(error: unknown): error is BackendUnavailableCooldownError {
  return Boolean(
    error &&
      typeof error === 'object' &&
      (error as { code?: unknown }).code === 'backend_unavailable' &&
      (error as { silentCooldown?: unknown }).silentCooldown === true
  )
}

export class PrimaryRemoteBootBreaker {
  #blockedUntil = 0
  #lastError: unknown = undefined
  readonly #now: () => number
  #rung = -1
  readonly #scheduleMs: readonly number[]
  #state: PrimaryRemoteBootBreakerState = 'CLOSED'

  constructor(options: PrimaryRemoteBootBreakerOptions = {}) {
    const schedule = options.scheduleMs ?? PRIMARY_REMOTE_BOOT_BACKOFF_MS

    if (schedule.length === 0 || schedule.some(delay => !Number.isFinite(delay) || delay <= 0)) {
      throw new Error('PrimaryRemoteBootBreaker scheduleMs must contain positive finite delays.')
    }

    this.#now = options.now ?? Date.now
    this.#scheduleMs = schedule
  }

  checkGate(
    options: { explicitUserRetry?: boolean } = {}
  ): { allowed: true } | { allowed: false; error: BackendUnavailableCooldownError } {
    if (options.explicitUserRetry === true) {
      this.reset()

      return { allowed: true }
    }

    if (this.#state === 'CLOSED') {
      return { allowed: true }
    }

    if (this.#state === 'COOLDOWN') {
      const remaining = this.#blockedUntil - this.#now()

      if (remaining > 0) {
        return { allowed: false, error: this.cooldownError(remaining) }
      }

      this.#state = 'HALF_OPEN'

      return { allowed: true }
    }

    // HALF_OPEN: single-flight recovery probe already running.
    return { allowed: false, error: this.cooldownError(0) }
  }

  assertCanBoot(options: { explicitUserRetry?: boolean } = {}): void {
    const gate = this.checkGate(options)

    if (!gate.allowed) {
      throw gate.error
    }
  }

  assertPrimaryApiAllowed(options: {
    explicitUserRetry?: boolean
    hasActivePrimaryAttempt: boolean
    routesToPrimary: boolean
  }): void {
    if (options.explicitUserRetry === true) {
      this.reset()

      return
    }

    if (options.routesToPrimary && !options.hasActivePrimaryAttempt && this.isCoolingDown()) {
      throw this.cooldownError()
    }
  }

  isCoolingDown(): boolean {
    return this.#state === 'COOLDOWN' && this.#now() < this.#blockedUntil
  }

  cooldownError(overrideRemainingMs?: number): BackendUnavailableCooldownError {
    const remaining =
      overrideRemainingMs !== undefined
        ? overrideRemainingMs
        : this.#state === 'COOLDOWN'
          ? Math.max(0, this.#blockedUntil - this.#now())
          : 0

    return new BackendUnavailableCooldownError(remaining, this.#lastError)
  }

  recordFailure(error: unknown): PrimaryRemoteBootFailureRecord {
    const currentNow = this.#now()
    const nextRung = this.#rung < 0 ? 0 : Math.min(this.#rung + 1, this.#scheduleMs.length - 1)
    const delayMs = this.#scheduleMs[nextRung]
    const blockedUntil = currentNow + delayMs

    this.#rung = nextRung
    this.#blockedUntil = blockedUntil
    this.#lastError = error
    this.#state = 'COOLDOWN'

    return { rung: nextRung, delayMs, blockedUntil }
  }

  recordBootFailure(retryable: boolean, error: unknown): PrimaryRemoteBootFailureRecord | null {
    return retryable ? this.recordFailure(error) : null
  }

  recordSuccess(): void {
    this.reset()
  }

  reset(): void {
    this.#state = 'CLOSED'
    this.#rung = -1
    this.#blockedUntil = 0
    this.#lastError = undefined
  }

  snapshot(): PrimaryRemoteBootBreakerSnapshot {
    const remainingMs = this.#state === 'COOLDOWN' ? Math.max(0, this.#blockedUntil - this.#now()) : 0

    return {
      state: this.#state,
      rung: Math.max(0, this.#rung),
      remainingMs
    }
  }
}
