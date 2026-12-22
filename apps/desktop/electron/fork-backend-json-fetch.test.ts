import { describe, expect, test, vi } from 'vitest'

import { createForkBackendJsonFetcher, type ForkNativeAccessTokenProvider } from './fork-backend-json-fetch'
import { isLatchedReauthError } from './remote-reauth-latch'

function createEnsureTokenMock(
  impl: (
    baseUrl: string,
    options?: { forceRefresh?: boolean; rejectedAccessToken?: string }
  ) => Promise<null | string>,
  isTerminalSignedOut?: (baseUrl: string) => boolean
): ForkNativeAccessTokenProvider & ReturnType<typeof vi.fn> {
  const fn = vi.fn(impl) as unknown as ForkNativeAccessTokenProvider & ReturnType<typeof vi.fn>

  if (isTerminalSignedOut) {
    fn.isTerminalSignedOut = isTerminalSignedOut
  }

  return fn
}

describe('createForkBackendJsonFetcher', () => {
  test('throws 401 ERR_SIGNED_OUT before any network I/O when OAuth host is terminally signed out', async () => {
    const ensureNativeAccessToken = createEnsureTokenMock(
      async () => 'should-not-be-called',
      baseUrl => baseUrl === 'https://signed-out.example.test'
    )
    const fetchJson = vi.fn(async () => ({ ok: true }))
    const fetchJsonViaOauthSession = vi.fn(async () => ({ ok: true }))

    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken,
      fetchJson,
      fetchJsonViaOauthSession
    })

    const caught = await fetchForBackend(
      { authMode: 'oauth', baseUrl: 'https://signed-out.example.test' },
      '/api/status'
    ).catch(err => err)

    expect(caught).toMatchObject({
      code: 'ERR_SIGNED_OUT',
      message: 'Authentication required (signed-out)',
      reauthLatched: true,
      statusCode: 401
    })
    expect(isLatchedReauthError(caught)).toBe(true)

    expect(ensureNativeAccessToken).not.toHaveBeenCalled()
    expect(fetchJson).not.toHaveBeenCalled()
    expect(fetchJsonViaOauthSession).not.toHaveBeenCalled()
  })

  test('does not block non-OAuth token or native descriptors when host is marked signed out', async () => {
    const ensureNativeAccessToken = createEnsureTokenMock(
      async () => null,
      () => true
    )
    const fetchJson = vi.fn(async () => ({ ok: true }))
    const fetchJsonViaOauthSession = vi.fn(async () => ({ ok: true }))

    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken,
      fetchJson,
      fetchJsonViaOauthSession
    })

    const result = await fetchForBackend(
      { authMode: 'token', baseUrl: 'https://signed-out.example.test', headers: { 'X-Custom': '1' }, token: 'tok-1' },
      '/api/status',
      { method: 'GET', timeoutMs: 4_000 }
    )

    expect(result).toEqual({ ok: true })
    expect(fetchJson).toHaveBeenCalledExactlyOnceWith(
      'https://signed-out.example.test/api/status',
      'tok-1',
      expect.objectContaining({
        gatewayDescriptor: undefined,
        headers: { 'X-Custom': '1' },
        method: 'GET',
        timeoutMs: 4_000
      })
    )
  })

  test('force-refreshes and replays once on OAuth bearer 401 while preserving headers and options', async () => {
    const ensureNativeAccessToken = createEnsureTokenMock(async (_baseUrl, options) =>
      options?.forceRefresh ? 'rotated-bearer' : 'stale-bearer'
    )
    const fetchJson = vi.fn(async (_url: string, _token: null | string | undefined, opts: { bearer?: string }) => {
      if (opts.bearer === 'stale-bearer') {
        throw Object.assign(new Error('401: {"error":"token_expired"}'), { statusCode: 401 })
      }

      return { ok: true, usedBearer: opts.bearer }
    })
    const fetchJsonViaOauthSession = vi.fn(async () => ({ via: 'cookie' }))

    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken,
      fetchJson,
      fetchJsonViaOauthSession
    })

    const headers = { 'CF-Access-Client-Id': 'cf-1' }
    const result = await fetchForBackend(
      { authMode: 'oauth', baseUrl: 'https://remote.example.test', headers },
      '/api/config',
      { body: { a: 1 }, freshSocket: true, method: 'POST', timeoutMs: 8_000, upload: { name: 'doc.txt' } }
    )

    expect(result).toEqual({ ok: true, usedBearer: 'rotated-bearer' })
    expect(ensureNativeAccessToken).toHaveBeenCalledTimes(2)
    expect(ensureNativeAccessToken).toHaveBeenNthCalledWith(1, 'https://remote.example.test')
    expect(ensureNativeAccessToken).toHaveBeenNthCalledWith(2, 'https://remote.example.test', {
      forceRefresh: true,
      rejectedAccessToken: 'stale-bearer'
    })
    expect(fetchJson).toHaveBeenCalledTimes(2)
    expect(fetchJson).toHaveBeenNthCalledWith(1, 'https://remote.example.test/api/config', null, {
      bearer: 'stale-bearer',
      body: { a: 1 },
      freshSocket: true,
      headers,
      method: 'POST',
      timeoutMs: 8_000,
      upload: { name: 'doc.txt' }
    })
    expect(fetchJson).toHaveBeenNthCalledWith(2, 'https://remote.example.test/api/config', null, {
      bearer: 'rotated-bearer',
      body: { a: 1 },
      freshSocket: true,
      headers,
      method: 'POST',
      timeoutMs: 8_000,
      upload: { name: 'doc.txt' }
    })
    expect(fetchJsonViaOauthSession).not.toHaveBeenCalled()
  })

  test('performs at most one bearer replay on repeated 401 and never refreshes on 403', async () => {
    const ensureNativeAccessToken = createEnsureTokenMock(async (_baseUrl, options) =>
      options?.forceRefresh ? 'rotated-bearer' : 'stale-bearer'
    )
    const fetchJson = vi.fn(async () => {
      throw Object.assign(new Error('401: unauthorized'), { statusCode: 401 })
    })
    const fetchJsonViaOauthSession = vi.fn(async () => ({ via: 'cookie' }))

    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken,
      fetchJson,
      fetchJsonViaOauthSession
    })

    await expect(
      fetchForBackend({ authMode: 'oauth', baseUrl: 'https://remote.example.test' }, '/api/status')
    ).rejects.toMatchObject({ statusCode: 401 })
    expect(fetchJson).toHaveBeenCalledTimes(2)
    expect(ensureNativeAccessToken).toHaveBeenCalledTimes(2)

    ensureNativeAccessToken.mockClear()
    fetchJson.mockReset()
    fetchJson.mockImplementation(async () => {
      throw Object.assign(new Error('403: forbidden'), { statusCode: 403 })
    })

    await expect(
      fetchForBackend({ authMode: 'oauth', baseUrl: 'https://remote.example.test' }, '/api/status')
    ).rejects.toMatchObject({ statusCode: 403 })
    expect(fetchJson).toHaveBeenCalledTimes(1)
    expect(ensureNativeAccessToken).toHaveBeenCalledTimes(1)
  })

  test('applies OAuth bearer single-replay across all-profiles fan-out calls', async () => {
    let currentToken = 'bearer-v1'
    const ensureNativeAccessToken = createEnsureTokenMock(async (_baseUrl, options) => {
      if (options?.forceRefresh) {
        currentToken = options.rejectedAccessToken === 'bearer-v1' ? 'bearer-v2' : 'bearer-v3'
      }

      return currentToken
    })

    let workRejectedOnce = false
    const fetchJson = vi.fn(async (url: string, _token: null | string | undefined, opts: { bearer?: string }) => {
      if (url.endsWith('/api/profiles')) {
        if (opts.bearer === 'bearer-v1') {
          throw Object.assign(new Error('401: expired on listing'), { statusCode: 401 })
        }

        return { profiles: [{ name: 'default' }, { name: 'work' }] }
      }

      if (url.includes('profile=work') && !workRejectedOnce) {
        workRejectedOnce = true
        throw Object.assign(new Error('401: expired mid-fan-out'), { statusCode: 401 })
      }

      const profile = url.includes('profile=work') ? 'work' : 'default'

      return {
        sessions: [{ id: `sess-${profile}`, profile }],
        total: 1
      }
    })
    const fetchJsonViaOauthSession = vi.fn(async () => ({ via: 'cookie' }))

    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken,
      fetchJson,
      fetchJsonViaOauthSession
    })

    const descriptor = {
      authMode: 'oauth',
      baseUrl: 'https://gateway.example.test',
      gatewayEndpoint: { profile_id: 'home' },
      headers: { 'X-Proxy': 'ok' }
    }

    const result = await fetchForBackend(descriptor, '/api/profiles/sessions?profile=all', {
      method: 'GET',
      timeoutMs: 5_000
    })

    expect(result.sessions.map((row: { id: string }) => row.id).sort()).toEqual(['sess-default', 'sess-work'])
    expect(ensureNativeAccessToken).toHaveBeenCalledWith('https://gateway.example.test', {
      forceRefresh: true,
      rejectedAccessToken: 'bearer-v1'
    })
    expect(ensureNativeAccessToken).toHaveBeenCalledWith('https://gateway.example.test', {
      forceRefresh: true,
      rejectedAccessToken: 'bearer-v2'
    })
    expect(fetchJsonViaOauthSession).not.toHaveBeenCalled()
  })

  test('returns backward-compatible fallbacks on 404 "No such API endpoint" for voice-live/status and /timeline', async () => {
    const missingEndpointError = () =>
      Object.assign(new Error('404: {"detail":"No such API endpoint"}'), { statusCode: 404 })

    const fetchJson = vi.fn(async () => {
      throw missingEndpointError()
    })
    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken: createEnsureTokenMock(async () => null),
      fetchJson,
      fetchJsonViaOauthSession: vi.fn(async () => {
        throw missingEndpointError()
      })
    })

    await expect(
      fetchForBackend({ authMode: 'token', baseUrl: 'https://old.example.test', token: 't' }, '/api/audio/voice-live/status?profile=work')
    ).resolves.toEqual({
      available: false,
      mode: 'chained',
      ok: true,
      reason: 'Endpoint not supported on remote backend'
    })

    await expect(
      fetchForBackend({ authMode: 'oauth', baseUrl: 'https://old.example.test' }, '/api/sessions/sess-1/timeline?limit=500')
    ).resolves.toEqual({
      entries: [],
      pagination: { has_more: false, limit: 500, next_cursor: null, offset: 0 },
      profile: '',
      session_id: ''
    })
  })

  test('rethrows 404s without "No such API endpoint", 404s on other paths, and non-404 errors', async () => {
    const fetchJson = vi.fn()
    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken: createEnsureTokenMock(async () => null),
      fetchJson,
      fetchJsonViaOauthSession: vi.fn(async () => ({}))
    })

    fetchJson.mockRejectedValueOnce(Object.assign(new Error('404: {"detail":"Session not found"}'), { statusCode: 404 }))
    await expect(
      fetchForBackend({ authMode: 'token', baseUrl: 'https://old.example.test', token: 't' }, '/api/sessions/missing/timeline')
    ).rejects.toMatchObject({ message: '404: {"detail":"Session not found"}', statusCode: 404 })

    fetchJson.mockRejectedValueOnce(Object.assign(new Error('404: {"detail":"No such API endpoint"}'), { statusCode: 404 }))
    await expect(
      fetchForBackend({ authMode: 'token', baseUrl: 'https://old.example.test', token: 't' }, '/api/unknown-capability')
    ).rejects.toMatchObject({ statusCode: 404 })

    fetchJson.mockRejectedValueOnce(Object.assign(new Error('500: No such API endpoint'), { statusCode: 500 }))
    await expect(
      fetchForBackend({ authMode: 'token', baseUrl: 'https://old.example.test', token: 't' }, '/api/audio/voice-live/status')
    ).rejects.toMatchObject({ statusCode: 500 })
  })

  test('preserves upstream cookie fallback, OAuth upload refusal, and URL origin validation', async () => {
    const fetchJson = vi.fn(async () => ({ ok: true }))
    const fetchJsonViaOauthSession = vi.fn(async () => ({ via: 'cookie' }))
    const ensureNativeAccessToken = createEnsureTokenMock(async () => null)

    const fetchForBackend = createForkBackendJsonFetcher({
      ensureNativeAccessToken,
      fetchJson,
      fetchJsonViaOauthSession
    })

    const oauthDescriptor = { authMode: 'oauth', baseUrl: 'https://remote.example.test', headers: { 'X-H': '1' } }

    await expect(fetchForBackend(oauthDescriptor, '/api/status', { method: 'GET', timeoutMs: 3_000 })).resolves.toEqual({
      via: 'cookie'
    })
    expect(fetchJsonViaOauthSession).toHaveBeenCalledExactlyOnceWith('https://remote.example.test/api/status', {
      body: undefined,
      freshSocket: undefined,
      headers: { 'X-H': '1' },
      method: 'GET',
      timeoutMs: 3_000
    })

    await expect(
      fetchForBackend(oauthDescriptor, '/api/upload', { method: 'POST', upload: { file: 'x' } })
    ).rejects.toThrow('File uploads are not supported against OAuth-gated remote backends yet.')

    await expect(fetchForBackend(oauthDescriptor, '//evil.example.test/steal')).rejects.toThrow(
      'Hermes API path must be a relative path starting with a single "/".'
    )
  })
})
