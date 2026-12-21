/**
 * Per-(partition, origin) confirmed-reauth latch for secondary and registry
 * OAuth connections (`oauth-session-recovery.ts` + `main.ts`).
 *
 * Engages only after a confirmed HTTP 401 and a failed silent re-login attempt,
 * short-circuiting concurrent/subsequent background requests until interactive
 * OAuth sign-in completion or explicit user reconnect/config update clears it.
 *
 * Pure-Node policy module (zero `electron` imports).
 */

import { readStatusCode } from './api-transport'
import { loginFlightKey } from './oauth-login-flights'
import { originKeyFor } from './remote-session-cookies'

export interface LatchedReauthError extends Error {
  isReauthRequired: true
  needsOauthLogin: true
  reauthLatched: true
  statusCode: number
}

export function isLatchedReauthError(error: unknown): error is LatchedReauthError {
  return Boolean(error && typeof error === 'object' && (error as { reauthLatched?: unknown }).reauthLatched === true)
}

function normalizeOrigin(origin: string): string {
  const trimmed = String(origin || '').trim()

  return originKeyFor(trimmed) ?? trimmed.replace(/\/+$/, '')
}

function keyFor(partition: string, origin: string): { key: string; normalizedOrigin: string } {
  const normalizedOrigin = normalizeOrigin(origin)

  return {
    key: loginFlightKey(String(partition || ''), normalizedOrigin),
    normalizedOrigin
  }
}

function toLatchedReauthError(error: unknown, cause?: unknown): LatchedReauthError {
  const message =
    error instanceof Error && error.message
      ? error.message
      : typeof error === 'string' && error.trim()
        ? error
        : '401: Remote gateway session requires interactive sign-in.'
  const sourceStatus = readStatusCode(error)
  const statusCode = Number.isInteger(sourceStatus) && sourceStatus > 0 ? sourceStatus : 401
  const wrapped = new Error(message, { cause: cause ?? error }) as LatchedReauthError

  wrapped.needsOauthLogin = true
  wrapped.isReauthRequired = true
  wrapped.reauthLatched = true
  wrapped.statusCode = statusCode

  return wrapped
}

export class RemoteReauthLatch {
  readonly #entries = new Map<string, { error: LatchedReauthError; normalizedOrigin: string }>()

  isLatched(partition: string, origin: string): boolean {
    return this.#entries.has(keyFor(partition, origin).key)
  }

  getLatchedError(partition: string, origin: string): LatchedReauthError | null {
    return this.#entries.get(keyFor(partition, origin).key)?.error ?? null
  }

  latch(partition: string, origin: string, error: unknown, cause?: unknown): LatchedReauthError {
    const { key, normalizedOrigin } = keyFor(partition, origin)
    const latchedError = toLatchedReauthError(error, cause)

    this.#entries.set(key, { error: latchedError, normalizedOrigin })

    return latchedError
  }

  clear(partition: string, origin: string): boolean {
    return this.#entries.delete(keyFor(partition, origin).key)
  }

  clearOrigin(origin: string): number {
    const targetOrigin = normalizeOrigin(origin)

    if (!targetOrigin) {
      return 0
    }

    let removed = 0

    for (const [key, entry] of this.#entries) {
      if (entry.normalizedOrigin === targetOrigin) {
        this.#entries.delete(key)
        removed += 1
      }
    }

    return removed
  }

  clearAll(): void {
    this.#entries.clear()
  }
}
