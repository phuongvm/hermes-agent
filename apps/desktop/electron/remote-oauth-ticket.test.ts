import { describe, expect, it } from 'vitest'

import { isReauthRequiredError } from './backend-health'
import { cloudSignInRequiredError } from './cloud-auth-errors'
import { oauthTicketFailureAuthMessage } from './native-auth-decisions'
import { resolveRemoteOauthTicket, rosterSourceEnumerationTimeoutMs } from './remote-oauth-ticket'

describe('resolveRemoteOauthTicket', () => {
  it('reserves a larger bounded roster dial budget only for OAuth remote sources', () => {
    const defaultBudget = rosterSourceEnumerationTimeoutMs({ kind: 'local' })

    for (const kind of ['remote', 'cloud']) {
      expect(rosterSourceEnumerationTimeoutMs({ kind, authMode: 'oauth' })).toBeGreaterThan(defaultBudget)
      expect(rosterSourceEnumerationTimeoutMs({ kind, authMode: 'token' })).toBe(defaultBudget)
    }

    expect(rosterSourceEnumerationTimeoutMs({ kind: 'ssh', authMode: 'oauth' })).toBe(defaultBudget)
    expect(rosterSourceEnumerationTimeoutMs({ kind: 'remote', authMode: 'oauth' })).toBeLessThanOrEqual(30_000)
    expect(defaultBudget).toBeGreaterThan(0)
  })

  it('mints a fresh ticket on every dial even without a preflight native session', async () => {
    let mints = 0

    const deps = {
      hasNativeSession: () => false,
      mintGatewayWsTicket: async (baseUrl: string, headers: Record<string, string>) => {
        expect(baseUrl).toBe('https://gateway.example.com')
        expect(headers).toEqual({ 'X-Access': 'proxy-token' })

        return `ticket-${++mints}`
      }
    }

    const first = await resolveRemoteOauthTicket('https://gateway.example.com', { 'X-Access': 'proxy-token' }, deps)
    const second = await resolveRemoteOauthTicket('https://gateway.example.com', { 'X-Access': 'proxy-token' }, deps)
    expect(first).not.toBe(second)
    expect(mints).toBe(2)
  })

  it('classifies only confirmed auth rejection as reauth and retains the pre-mint session copy', async () => {
    for (const baseUrl of ['https://gateway.example.com', 'https://lab.agents.nousresearch.com']) {
      for (const hadNativeSession of [false, true]) {
        for (const statusCode of [401, 403, 500, 502, 503, 504, undefined]) {
          let nativeSession = hadNativeSession
          const cause = Object.assign(new Error('ticket request failed'), { statusCode })

          const error = await resolveRemoteOauthTicket(
            baseUrl,
            {},
            {
              hasNativeSession: () => nativeSession,
              mintGatewayWsTicket: async () => {
                nativeSession = false
                throw cause
              }
            }
          ).catch((failure: Error & { isCloudBackendDown?: boolean; statusCode?: number }) => failure)

          expect(error).toBeInstanceOf(Error)

          if (!(error instanceof Error)) {
            throw new Error('Expected ticket rejection')
          }

          expect(error.cause).toBe(cause)
          expect(error.statusCode).toBe(statusCode)
          const authRejected = statusCode === 401 || statusCode === 403
          expect(isReauthRequiredError(error)).toBe(authRejected)
          expect(error.isCloudBackendDown === true).toBe(
            baseUrl.includes('.agents.nousresearch.com') && [502, 503, 504].includes(statusCode ?? 0)
          )

          if (authRejected) {
            expect(error.message).toBe(oauthTicketFailureAuthMessage(hadNativeSession))
          }
        }
      }
    }
  })

  it('distinguishes transport failure classes in user-facing copy (timeout vs refused vs other)', async () => {
    const mintThrowing = (cause: unknown) =>
      resolveRemoteOauthTicket(
        'https://gateway.example.com',
        {},
        {
          hasNativeSession: () => false,
          mintGatewayWsTicket: async () => {
            throw cause
          }
        }
      ).catch((failure: Error) => failure)

    const timeout = await mintThrowing(Object.assign(new Error('timeout of 8000ms exceeded'), { code: 'ETIMEDOUT' }))

    const refused = await mintThrowing(
      Object.assign(new Error('connect ECONNREFUSED 10.0.0.5:8446'), { code: 'ECONNREFUSED' })
    )

    const dns = await mintThrowing(
      Object.assign(new Error('getaddrinfo ENOTFOUND gw.example.com'), { code: 'ENOTFOUND' })
    )

    const ambiguous = await mintThrowing(new Error('socket hang up'))
    const http500 = await mintThrowing(Object.assign(new Error('500: upstream'), { statusCode: 500 }))
    const http502 = await mintThrowing(Object.assign(new Error('502: Bad Gateway'), { statusCode: 502 }))
    const http503NotReady = await mintThrowing(
      Object.assign(new Error('503: {"error":"gateway_not_ready","state":"starting"}'), { statusCode: 503 })
    )
    const http530 = await mintThrowing(Object.assign(new Error('530: Argo Tunnel error'), { statusCode: 530 }))

    expect(timeout).toBeInstanceOf(Error)
    expect(refused).toBeInstanceOf(Error)
    expect(dns).toBeInstanceOf(Error)
    expect(ambiguous).toBeInstanceOf(Error)
    expect(http500).toBeInstanceOf(Error)
    expect(http502).toBeInstanceOf(Error)
    expect(http503NotReady).toBeInstanceOf(Error)
    expect(http530).toBeInstanceOf(Error)

    if (
      !(
        timeout instanceof Error &&
        refused instanceof Error &&
        dns instanceof Error &&
        ambiguous instanceof Error &&
        http500 instanceof Error &&
        http502 instanceof Error &&
        http503NotReady instanceof Error &&
        http530 instanceof Error
      )
    ) {
      throw new Error('Expected transport rejections')
    }

    // Timeout / DNS / unreachable all name the network path.
    expect(timeout.message).toContain('timed out or the host could not be resolved')
    expect(dns.message).toContain('timed out or the host could not be resolved')
    // Refused names the stopped-gateway case.
    expect(refused.message).toContain('connection was refused')
    expect(refused.message).not.toContain('timed out')
    // Ambiguous / unknown transport without HTTP status keeps the legacy one-liner.
    expect(ambiguous.message).toBe(
      'Could not reach the remote Hermes gateway while refreshing its WebSocket ticket. Try reconnecting.'
    )
    // HTTP 5xx faults surface exact status and structured cause while preserving statusCode.
    expect(http500.message).toContain('(HTTP 500)')
    expect((http500 as Error & { statusCode?: number }).statusCode).toBe(500)
    expect(http502.message).toContain('(HTTP 502 Bad Gateway)')
    expect((http502 as Error & { statusCode?: number }).statusCode).toBe(502)
    expect(http503NotReady.message).toContain('(HTTP 503 gateway_not_ready)')
    expect(http503NotReady.message.toLowerCase()).toContain('starting')
    expect((http503NotReady as Error & { statusCode?: number }).statusCode).toBe(503)
    expect(http530.message).toContain('(HTTP 530 tunnel offline)')
    expect((http530 as Error & { statusCode?: number }).statusCode).toBe(530)

    // None of the transport classes may ever read as an auth failure.
    for (const err of [timeout, refused, dns, ambiguous, http500, http502, http503NotReady, http530]) {
      expect(isReauthRequiredError(err)).toBe(false)
      expect((err as Error & { needsOauthLogin?: boolean }).needsOauthLogin).toBeUndefined()
    }
  })

  it("hands a Cloud machine's refused Nous login back as itself, never as the remote gateway's OAuth copy", async () => {
    const refusal = cloudSignInRequiredError('night-owl', 'insufficient_scope', 'Token lacks cloud_agents:manage')

    const error = await resolveRemoteOauthTicket(
      'https://m1.cloud.example.test',
      {},
      {
        hasNativeSession: () => false,
        mintGatewayWsTicket: async () => {
          throw refusal
        }
      }
    ).catch((e: unknown) => e)

    expect(error).toBe(refusal)
    expect((error as Error).message).not.toContain(oauthTicketFailureAuthMessage(false))
  })
})
