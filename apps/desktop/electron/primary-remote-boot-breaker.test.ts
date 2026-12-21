import { describe, expect, it } from 'vitest'

import { httpStatusError } from './api-transport'
import {
  BackendUnavailableCooldownError,
  isSilentCooldownError,
  PRIMARY_REMOTE_BOOT_BACKOFF_MS,
  PrimaryRemoteBootBreaker
} from './primary-remote-boot-breaker'

describe('PrimaryRemoteBootBreaker', () => {
  it('follows the 2s -> 5s -> 10s -> 30s cap schedule across CLOSED -> COOLDOWN -> HALF_OPEN transitions', () => {
    let now = 10_000
    const breaker = new PrimaryRemoteBootBreaker({ now: () => now })

    expect(PRIMARY_REMOTE_BOOT_BACKOFF_MS).toEqual([2_000, 5_000, 10_000, 30_000])
    expect(breaker.snapshot()).toEqual({ state: 'CLOSED', rung: 0, remainingMs: 0 })
    expect(breaker.isCoolingDown()).toBe(false)
    expect(breaker.checkGate()).toEqual({ allowed: true })

    const expectedDelays = [2_000, 5_000, 10_000, 30_000, 30_000]
    const expectedRungs = [0, 1, 2, 3, 3]

    for (let i = 0; i < expectedDelays.length; i += 1) {
      const upstreamError = httpStatusError(530, 'Origin DNS error')
      const failure = breaker.recordFailure(upstreamError)

      expect(failure).toEqual({
        rung: expectedRungs[i],
        delayMs: expectedDelays[i],
        blockedUntil: now + expectedDelays[i]
      })
      expect(breaker.isCoolingDown()).toBe(true)
      expect(breaker.snapshot()).toEqual({
        state: 'COOLDOWN',
        rung: expectedRungs[i],
        remainingMs: expectedDelays[i]
      })

      // Background callers during cooldown fast-fail with BackendUnavailableCooldownError.
      now += expectedDelays[i] - 250
      const blocked = breaker.checkGate()
      expect(blocked.allowed).toBe(false)
      if (!blocked.allowed) {
        expect(blocked.error).toBeInstanceOf(BackendUnavailableCooldownError)
        expect(blocked.error.code).toBe('backend_unavailable')
        expect(blocked.error.silentCooldown).toBe(true)
        expect(blocked.error.retryAfterMs).toBe(250)
        expect(blocked.error.statusCode).toBe(530)
        expect(blocked.error.cause).toBe(upstreamError)
        expect(isSilentCooldownError(blocked.error)).toBe(true)
      }

      // Expiry permits exactly ONE single-flight HALF_OPEN probe; concurrent callers still fast-fail.
      now += 250
      expect(breaker.isCoolingDown()).toBe(false)
      expect(breaker.checkGate()).toEqual({ allowed: true })
      expect(breaker.snapshot()).toEqual({
        state: 'HALF_OPEN',
        rung: expectedRungs[i],
        remainingMs: 0
      })

      const concurrent = breaker.checkGate()
      expect(concurrent.allowed).toBe(false)
      if (!concurrent.allowed) {
        expect(concurrent.error).toBeInstanceOf(BackendUnavailableCooldownError)
        expect(concurrent.error.silentCooldown).toBe(true)
      }
    }
  })

  it('resets to CLOSED with rung 0 on recordSuccess() after a half-open probe succeeds', () => {
    let now = 1_000
    const breaker = new PrimaryRemoteBootBreaker({ now: () => now })

    breaker.recordFailure(httpStatusError(502, 'Bad Gateway'))
    now += 2_000
    expect(breaker.checkGate()).toEqual({ allowed: true })
    breaker.recordFailure(httpStatusError(503, '{"error":"gateway_not_ready"}'))
    expect(breaker.snapshot().rung).toBe(1)

    now += 5_000
    expect(breaker.checkGate()).toEqual({ allowed: true })
    expect(breaker.snapshot().state).toBe('HALF_OPEN')

    breaker.recordSuccess()
    expect(breaker.snapshot()).toEqual({ state: 'CLOSED', rung: 0, remainingMs: 0 })
    expect(breaker.isCoolingDown()).toBe(false)

    // A future outage starts back at rung 0 (2_000ms).
    expect(breaker.recordFailure(new Error('Timed out connecting to Hermes backend after 10000ms'))).toEqual({
      rung: 0,
      delayMs: 2_000,
      blockedUntil: now + 2_000
    })
  })

  it('bypasses cooldown immediately on explicit user retry or reset()', () => {
    let now = 5_000
    const breaker = new PrimaryRemoteBootBreaker({ now: () => now })

    breaker.recordFailure(httpStatusError(503, 'Service Unavailable'))
    now += 2_000
    breaker.checkGate()
    breaker.recordFailure(httpStatusError(503, 'Service Unavailable'))
    expect(breaker.isCoolingDown()).toBe(true)
    expect(breaker.snapshot().rung).toBe(1)

    // Explicit user retry resets immediately without waiting for remaining 5s.
    expect(breaker.checkGate({ explicitUserRetry: true })).toEqual({ allowed: true })
    expect(breaker.snapshot()).toEqual({ state: 'CLOSED', rung: 0, remainingMs: 0 })
    expect(breaker.isCoolingDown()).toBe(false)

    breaker.recordFailure(httpStatusError(530, 'tunnel offline'))
    expect(breaker.isCoolingDown()).toBe(true)
    breaker.reset()
    expect(breaker.isCoolingDown()).toBe(false)
    expect(breaker.snapshot()).toEqual({ state: 'CLOSED', rung: 0, remainingMs: 0 })
  })

  it('fast-fails primary-routed background hermes:api polls during cooldown while allowing non-primary routes, active boot attempts, and explicit user resets', () => {
    let now = 20_000
    const breaker = new PrimaryRemoteBootBreaker({ now: () => now })

    // Non-retryable boot failure (e.g. confirmed reauth) does NOT trip the transient boot breaker.
    expect(breaker.recordBootFailure(false, httpStatusError(401, 'Unauthorized'))).toBeNull()
    expect(breaker.isCoolingDown()).toBe(false)

    // Retryable 503 outage trips cooldown for 2s.
    expect(breaker.recordBootFailure(true, httpStatusError(503, '{"error":"gateway_not_ready"}'))).toEqual({
      rung: 0,
      delayMs: 2_000,
      blockedUntil: 22_000
    })

    // Primary-routed background IPC poll with no active boot attempt fast-fails locally with silentCooldown.
    expect(() =>
      breaker.assertPrimaryApiAllowed({
        hasActivePrimaryAttempt: false,
        routesToPrimary: true
      })
    ).toThrow(BackendUnavailableCooldownError)

    try {
      breaker.assertPrimaryApiAllowed({
        hasActivePrimaryAttempt: false,
        routesToPrimary: true
      })
    } catch (err) {
      expect(isSilentCooldownError(err)).toBe(true)
      expect((err as BackendUnavailableCooldownError).statusCode).toBe(503)
    }

    // Secondary / pooled routes and requests joining an active boot attempt are never blocked by primary cooldown.
    expect(() =>
      breaker.assertPrimaryApiAllowed({
        hasActivePrimaryAttempt: false,
        routesToPrimary: false
      })
    ).not.toThrow()
    expect(() =>
      breaker.assertPrimaryApiAllowed({
        hasActivePrimaryAttempt: true,
        routesToPrimary: true
      })
    ).not.toThrow()

    // Stage 1C hardening: explicit user retry/reconnect resets cooldown before primary hermes:api polling resumes.
    expect(() =>
      breaker.assertPrimaryApiAllowed({
        explicitUserRetry: true,
        hasActivePrimaryAttempt: false,
        routesToPrimary: true
      })
    ).not.toThrow()
    expect(breaker.isCoolingDown()).toBe(false)
  })
})
