/**
 * Regression suite for issue #95701: an expired remote OAuth session must
 * boot into ONE latched recovery overlay, not flicker between the connecting
 * state and the overlay while the renderer re-drives a rejection that can
 * never self-heal.
 *
 * The chain that broke:
 *
 *   fetchJson (native bearer)  →  bare Error("401: ...") — no statusCode
 *   withTransientRetries       →  not an auth rejection → hammered 3x
 *   gatewayTicketFailure       →  transport copy, no needsOauthLogin
 *   startHermes                →  isReauth=false → NOT latched, retryable:true
 *   renderer boot-retry loop   →  running:true hides the overlay, repeat
 *
 * Composes the REAL modules exactly the way main.ts does, so the contract is
 * proven on the code that ships rather than on a mock of it.
 */

import assert from 'node:assert/strict'

import { describe, expect, it, test } from 'vitest'

import { httpStatusError } from './api-transport'
import { isReauthRequiredError } from './backend-health'
import { isRetryableRemoteBootFailure, shouldLatchRemoteReauthFailure } from './backend-start-failure'
import { gatewayTicketFailure, isGatewayAuthRejection, withTransientRetries } from './connection-config'
import { RemoteReauthLatch } from './remote-reauth-latch'

// --- composition: the real modules, in production order ------------------

test('FIX #95701: a native-bearer 401 is a confirmed, non-retryable reauth rejection end to end', async () => {
  // What fetchJson now throws for the gate's structured session_expired 401.
  const bearerRejection = httpStatusError(401, '{"error":"session_expired","reason":"invalid_or_expired_session"}')

  assert.equal(isGatewayAuthRejection(bearerRejection), true)

  // mintGatewayWsTicket's transient-retry wrapper fails immediately: a dead
  // session is never hammered.
  let attempts = 0

  const mintError = await withTransientRetries(
    async () => {
      attempts += 1
      throw bearerRejection
    },
    { sleep: async () => {} }
  ).then(
    () => null,
    (error: unknown) => error
  )

  assert.equal(attempts, 1)
  assert.equal(mintError, bearerRejection)

  // buildRemoteConnection wraps the rejection for the boot path.
  const wrapped = gatewayTicketFailure(mintError, 'session expired — sign in', 'could not reach gateway') as any

  assert.equal(wrapped.message, 'session expired — sign in')
  assert.equal(wrapped.needsOauthLogin, true)
  assert.equal(wrapped.statusCode, 401)

  // startHermes's own composition: isReauth = isReauthRequiredError(error).
  const isReauth = isReauthRequiredError(wrapped)

  assert.equal(isReauth, true)
  assert.equal(shouldLatchRemoteReauthFailure({ attemptedRemote: true, isReauth }), true)
  assert.equal(
    isRetryableRemoteBootFailure({ attemptedRemote: true, isReauth }),
    false,
    'the boot progress must be non-retryable so the renderer never re-drives the boot'
  )
})

describe('RemoteReauthLatch', () => {
  const partitionA = 'persist:hermes-remote-oauth-conn-a'
  const partitionB = 'persist:hermes-remote-oauth-conn-b'
  const origin1 = 'https://pi183.example.com'
  const origin2 = 'https://pi120.example.com'

  it('latches per (partition, origin) and tags the latched error for auth classification and log dedup', () => {
    const latch = new RemoteReauthLatch()

    expect(latch.isLatched(partitionA, origin1)).toBe(false)
    expect(latch.getLatchedError(partitionA, origin1)).toBeNull()

    const source401 = httpStatusError(401, '{"error":"unauthenticated","reason":"no_cookie"}')
    const latched = latch.latch(partitionA, origin1, source401)

    expect(latch.isLatched(partitionA, origin1)).toBe(true)
    expect(latch.getLatchedError(partitionA, origin1)).toBe(latched)
    expect(latched).toBeInstanceOf(Error)
    expect(latched).not.toBe(source401)
    expect((source401 as { reauthLatched?: boolean }).reauthLatched).toBeUndefined()
    expect(latched.needsOauthLogin).toBe(true)
    expect(latched.isReauthRequired).toBe(true)
    expect(latched.reauthLatched).toBe(true)
    expect(latched.statusCode).toBe(401)
    expect(isGatewayAuthRejection(latched)).toBe(true)
    expect(isReauthRequiredError(latched)).toBe(true)

    // Partition and origin isolation
    expect(latch.isLatched(partitionB, origin1)).toBe(false)
    expect(latch.isLatched(partitionA, origin2)).toBe(false)
  })

  it('normalizes trailing slashes, paths, and default ports across latch, isLatched, clear, and clearOrigin', () => {
    const latch = new RemoteReauthLatch()

    latch.latch(partitionA, 'https://pi183.example.com:443/api/sessions/abc/', new Error('Silent sign-in failed'))
    latch.latch(partitionB, 'https://pi183.example.com/', new Error('Silent sign-in failed'))
    latch.latch(partitionA, 'http://10.0.0.7:80/api/status', new Error('Silent sign-in failed'))

    expect(latch.isLatched(partitionA, 'https://pi183.example.com')).toBe(true)
    expect(latch.isLatched(partitionA, 'https://pi183.example.com:443/')).toBe(true)
    expect(latch.isLatched(partitionB, 'https://pi183.example.com:443/login')).toBe(true)
    expect(latch.isLatched(partitionA, 'http://10.0.0.7/')).toBe(true)

    // Stage 1C hardening: clearOrigin normalizes via originKeyFor so trailing slashes/default ports match
    expect(latch.clearOrigin('https://pi183.example.com:443/')).toBe(2)
    expect(latch.isLatched(partitionA, 'https://pi183.example.com')).toBe(false)
    expect(latch.isLatched(partitionB, 'https://pi183.example.com')).toBe(false)
    expect(latch.isLatched(partitionA, 'http://10.0.0.7')).toBe(true)

    expect(latch.clear(partitionA, 'http://10.0.0.7:80/')).toBe(true)
    expect(latch.clear(partitionA, 'http://10.0.0.7')).toBe(false)
    expect(latch.isLatched(partitionA, 'http://10.0.0.7')).toBe(false)
  })

  it('clears all latched entries on clearAll()', () => {
    const latch = new RemoteReauthLatch()

    latch.latch(partitionA, origin1, 'Sign in required')
    latch.latch(partitionB, origin2, 'Sign in required')

    latch.clearAll()

    expect(latch.isLatched(partitionA, origin1)).toBe(false)
    expect(latch.isLatched(partitionB, origin2)).toBe(false)
  })
})
