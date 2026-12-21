import { describe, expect, it } from 'vitest'

import { httpStatusError } from './api-transport'
import {
  FLEET_ROSTER_BACKOFF_JITTER_RATIO,
  FLEET_ROSTER_BACKOFF_SCHEDULE_MS,
  FleetRosterBackoff
} from './fleet-roster-backoff'

describe('FleetRosterBackoff', () => {
  it('follows the 10s -> 20s -> 40s -> 80s -> 120s cap schedule on repeated connect timeouts', () => {
    let now = 1_000
    const backoff = new FleetRosterBackoff({
      now: () => now,
      random: () => 0.5
    })

    expect(FLEET_ROSTER_BACKOFF_SCHEDULE_MS).toEqual([10_000, 20_000, 40_000, 80_000, 120_000])
    expect(FLEET_ROSTER_BACKOFF_JITTER_RATIO).toBe(0.2)
    expect(backoff.shouldSkip('wan-pi')).toBe(false)
    expect(backoff.remainingMs('wan-pi')).toBe(0)

    const timeoutErr = new Error('Timed out connecting to Hermes backend after 8000ms (phase=connect)')
    const expectedDelays = [10_000, 20_000, 40_000, 80_000, 120_000, 120_000]

    for (let i = 0; i < expectedDelays.length; i += 1) {
      const recorded = backoff.recordFailure('wan-pi', timeoutErr)
      expect(recorded).toEqual({
        consecutive: i + 1,
        delayMs: expectedDelays[i],
        blockedUntil: now + expectedDelays[i]
      })
      expect(backoff.shouldSkip('wan-pi')).toBe(true)
      expect(backoff.remainingMs('wan-pi')).toBe(expectedDelays[i])

      now += expectedDelays[i] - 1
      expect(backoff.shouldSkip('wan-pi')).toBe(true)
      expect(backoff.remainingMs('wan-pi')).toBe(1)

      now += 1
      expect(backoff.shouldSkip('wan-pi')).toBe(false)
      expect(backoff.remainingMs('wan-pi')).toBe(0)
    }
  })

  it('applies bounded +/-20% jitter and clamps out-of-range random values', () => {
    const err = Object.assign(new Error('connect ETIMEDOUT'), { code: 'ETIMEDOUT' })

    const low = new FleetRosterBackoff({ now: () => 0, random: () => 0 })
    expect(low.recordFailure('host-low', err)).toEqual({
      consecutive: 1,
      delayMs: 8_000,
      blockedUntil: 8_000
    })

    const high = new FleetRosterBackoff({ now: () => 0, random: () => 1 })
    expect(high.recordFailure('host-high', err)).toEqual({
      consecutive: 1,
      delayMs: 12_000,
      blockedUntil: 12_000
    })

    const clamped = new FleetRosterBackoff({ now: () => 0, random: () => 5 })
    expect(clamped.recordFailure('host-clamped', err)?.delayMs).toBe(12_000)
  })

  it('backs off on timeouts, roster deadlines, transient socket codes, and 5xx/530 errors while ignoring auth/local/deferred states', () => {
    const backoff = new FleetRosterBackoff({ now: () => 500, random: () => 0.5 })

    expect(backoff.recordFailure('h1', new Error('roster enumeration timed out'))).not.toBeNull()
    expect(backoff.recordFailure('h2', Object.assign(new Error('socket hang up'), { code: 'ECONNRESET' }))).not.toBeNull()
    expect(backoff.recordFailure('h3', httpStatusError(502, 'Bad Gateway'))).not.toBeNull()
    expect(backoff.recordFailure('h4', httpStatusError(530, 'Origin DNS error'))).not.toBeNull()

    expect(backoff.recordFailure('auth-401', httpStatusError(401, '{"error":"unauthenticated"}'))).toBeNull()
    expect(backoff.recordFailure('auth-403', httpStatusError(403, 'Forbidden'))).toBeNull()
    expect(
      backoff.recordFailure('auth-flag', Object.assign(new Error('Sign in required'), { needsOauthLogin: true }))
    ).toBeNull()
    expect(backoff.recordFailure('deferred', new Error('connect-on-demand'))).toBeNull()
    expect(
      backoff.recordFailure('local', new Error('Timed out connecting to Hermes backend after 8000ms'), {
        kind: 'local'
      })
    ).toBeNull()
    expect(
      backoff.recordFailure('needs-signin', new Error('Sign in to continue'), {
        needsSignIn: true
      })
    ).toBeNull()

    expect(backoff.shouldSkip('auth-401')).toBe(false)
    expect(backoff.shouldSkip('local')).toBe(false)
  })

  it('isolates hosts and resets immediately on recordSuccess, single-host reset, or global reset', () => {
    let now = 100
    const backoff = new FleetRosterBackoff({ now: () => now, random: () => 0.5 })
    const err = new Error('Timed out connecting to Hermes backend after 8000ms (phase=connect)')

    backoff.recordFailure('pi-a', err)
    backoff.recordFailure('pi-a', err)
    backoff.recordFailure('pi-b', err)

    expect(backoff.shouldSkip('pi-a')).toBe(true)
    expect(backoff.shouldSkip('pi-b')).toBe(true)
    expect(backoff.shouldSkip('pi-c')).toBe(false)

    // Recovery clears consecutive count back to rung 1 on a future outage.
    backoff.recordSuccess('pi-a')
    expect(backoff.shouldSkip('pi-a')).toBe(false)
    expect(backoff.shouldSkip('pi-b')).toBe(true)

    now = 50_000
    expect(backoff.recordFailure('pi-a', err)?.delayMs).toBe(10_000)

    // Explicit user refresh / edit resets one host or all hosts immediately.
    backoff.reset('pi-a')
    expect(backoff.shouldSkip('pi-a')).toBe(false)

    backoff.recordFailure('pi-a', err)
    backoff.recordFailure('pi-b', err)
    backoff.reset()
    expect(backoff.shouldSkip('pi-a')).toBe(false)
    expect(backoff.shouldSkip('pi-b')).toBe(false)
  })
})
