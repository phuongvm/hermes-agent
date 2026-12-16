// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

import { deGatewayHost } from '@/i18n/de_gateway_host'
import { enGatewayHost } from '@/i18n/en_gateway_host'
import { esGatewayHost } from '@/i18n/es_gateway_host'
import { frGatewayHost } from '@/i18n/fr_gateway_host'
import { jaGatewayHost } from '@/i18n/ja_gateway_host'
import { ruGatewayHost } from '@/i18n/ru_gateway_host'
import { zhGatewayHost } from '@/i18n/zh_gateway_host'
import { createBrowserSavedConnections, type BrowserSavedConnections } from '@/lib/browser-saved-connections'
import { stubBroadcastChannels } from '@/test/webapp-windows'

import {
  $webappOauthPending,
  completeWebappOauth,
  signInSavedConnection
} from './browser-saved-connection-oauth'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  $webappOauthPending.set(null)
})

function fakeSavedConnections(id = 'conn-1', url = 'https://remote-gw.example.com'): BrowserSavedConnections {
  return {
    connections: {
      save: vi.fn()
    },
    gateways: vi.fn().mockResolvedValue([
      { authMode: 'oauth', id, kind: 'remote', label: 'Remote GW', url }
    ])
  } as unknown as BrowserSavedConnections
}

describe('browser-saved-connection-oauth', () => {
  it('wakes waitForSignIn immediately on BroadcastChannel("hermes.webapp.oauth.done") without waiting POLL_MS', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-06T10:00:00Z'))
    const channels = stubBroadcastChannels()
    const open = vi.spyOn(window, 'open').mockReturnValue(null)

    const expiresAt = Math.floor(Date.now() / 1000) + 600
    const publicRedirect = 'https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback'
    let statusCalls = 0
    const origSetTimeout = globalThis.setTimeout
    vi.spyOn(window, 'setTimeout').mockImplementation(((fn: TimerHandler, ms?: number, ...args: unknown[]) =>
      origSetTimeout(fn, ms, ...args)) as typeof window.setTimeout)
    const origClearTimeout = globalThis.clearTimeout
    vi.spyOn(window, 'clearTimeout').mockImplementation(((id?: number) =>
      origClearTimeout(id)) as typeof window.clearTimeout)

    const api = vi.fn().mockImplementation(async ({ method, path }: { method?: string; path: string }) => {
      if (method === 'POST' && path === '/api/gateway-connections/conn-1/oauth/start') {
        return {
          authorizeUrl: `https://remote-gw.example.com/auth/native/authorize?redirect_uri=${encodeURIComponent(publicRedirect)}`,
          expiresAt,
          redirectUri: publicRedirect
        }
      }

      if (path === '/api/gateway-connections/conn-1/oauth') {
        statusCalls += 1

        return statusCalls === 1
          ? { pending: true, signedIn: false }
          : { pending: false, signedIn: true }
      }

      throw new Error(`Unexpected request: ${method ?? 'GET'} ${path}`)
    })

    const loginPromise = signInSavedConnection(api, fakeSavedConnections(), 'https://remote-gw.example.com')

    // Let savedConnectionFor + /oauth/start + first /oauth poll run and park in sleep.
    await vi.advanceTimersByTimeAsync(10)
    expect(statusCalls).toBe(1)
    expect(open).toHaveBeenCalledWith(
      expect.stringContaining('/auth/native/authorize'),
      '_blank',
      'noopener,noreferrer'
    )
    expect($webappOauthPending.get()).toEqual({
      connectionId: 'conn-1',
      redirectUri: publicRedirect
    })
    expect(channels.size).toBe(1)

    // Unrelated message must not complete or leak channels; only { type: 'done' } wakes early.
    const sender = new BroadcastChannel('hermes.webapp.oauth.done')
    sender.postMessage({ type: 'ignore-me' })
    await vi.advanceTimersByTimeAsync(10)
    expect(statusCalls).toBe(1)

    // Callback tab broadcasts secret-free { type: 'done' } well before POLL_MS (1500ms).
    sender.postMessage({ type: 'done' })
    sender.close()
    await vi.advanceTimersByTimeAsync(0)

    const result = await loginPromise
    expect(result).toEqual({
      baseUrl: 'https://remote-gw.example.com',
      connected: true,
      connectionId: 'conn-1',
      ok: true
    })
    expect(statusCalls).toBe(2)
    expect(channels.size).toBe(0)
    expect($webappOauthPending.get()).toBeNull()
  })

  it('retains POLL_MS polling fallback when BroadcastChannel is unavailable and cleans up on failure', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-06T10:00:00Z'))
    vi.stubGlobal('BroadcastChannel', undefined)
    vi.spyOn(window, 'open').mockReturnValue(null)

    const expiresAt = Math.floor(Date.now() / 1000) + 600
    let statusCalls = 0
    const api = vi.fn().mockImplementation(async ({ method, path }: { method?: string; path: string }) => {
      if (method === 'POST' && path.endsWith('/oauth/start')) {
        return {
          authorizeUrl: 'https://remote-gw.example.com/auth/native/authorize',
          expiresAt,
          redirectUri: 'http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback'
        }
      }

      statusCalls += 1

      return statusCalls === 1
        ? { pending: true, signedIn: false }
        : { pending: false, signedIn: false }
    })

    const loginPromise = signInSavedConnection(api, fakeSavedConnections(), 'https://remote-gw.example.com')
    await vi.advanceTimersByTimeAsync(100)
    expect(statusCalls).toBe(1)

    await vi.advanceTimersByTimeAsync(1_500)
    const result = await loginPromise
    expect(result).toEqual({
      baseUrl: 'https://remote-gw.example.com',
      connected: false,
      connectionId: 'conn-1',
      error: 'The sign-in did not finish',
      ok: false
    })
    expect($webappOauthPending.get()).toBeNull()
  })

  it('posts pasted callback URLs to /oauth/complete and documents loopback-collision copy/paste across all 7 gateway_host locales', async () => {
    const api = vi.fn().mockResolvedValue({ ok: true })
    const pasted = 'http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback?code=c1&state=s1'
    await completeWebappOauth(api, 'conn-1', pasted)
    expect(api).toHaveBeenCalledWith({
      body: { url: pasted },
      method: 'POST',
      path: '/api/gateway-connections/conn-1/oauth/complete'
    })

    expect(enGatewayHost.webappOauthPaste.description).toContain('another local Hermes window')
    for (const hostCopy of [
      deGatewayHost,
      enGatewayHost,
      esGatewayHost,
      frGatewayHost,
      jaGatewayHost,
      ruGatewayHost,
      zhGatewayHost
    ]) {
      expect(hostCopy.webappOauthPaste.description).toMatch(/Hermes/)
    }
  })

  const url = 'https://remote.example'

  function fixture(authMode: 'oauth' | 'token') {
    const api = vi.fn().mockResolvedValueOnce({
      connections: [{ authMode, id: 'existing', kind: 'remote', label: 'Original', url }]
    })
    const saved = createBrowserSavedConnections({
      api,
      bootstrap: { authRequired: true, basePath: '', privateSession: false, token: '' }
    })

    return { api, saved }
  }

  it.each(['token', 'oauth'] as const)('does not edit or sign in to a duplicate %s row from Add', async mode => {
    const { api, saved } = fixture(mode)
    const draft = { connectionId: null, label: 'New' }

    api.mockRejectedValueOnce(new Error('Unexpected write'))
    await expect.soft(signInSavedConnection(api, saved, `${url}/`, draft)).rejects.toThrow(/already exists/)
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('returns the saved draft id for retry if starting sign-in fails', async () => {
    const { api, saved } = fixture('token')
    const draft = { connectionId: null, label: 'New' }
    const connection = { id: 'new', kind: 'remote', label: 'New', url: 'https://other.example' }

    api
      .mockResolvedValueOnce({ connection, registry: { connections: [connection] } })
      .mockRejectedValueOnce(new Error('Start failed'))
    await expect(signInSavedConnection(api, saved, connection.url, draft)).resolves.toMatchObject({
      connectionId: 'new',
      connected: false,
      ok: false,
      error: 'Start failed'
    })
  })

  it.each([true, false])('waits for older gateways to stop reporting pending (success: %s)', async success => {
    vi.useFakeTimers()
    vi.spyOn(window, 'open').mockReturnValue(null)
    const { api, saved } = fixture('oauth')
    const redirectUri = 'http://127.0.0.1:9120/callback'

    api
      .mockResolvedValueOnce({ authorizeUrl: url, expiresAt: Date.now() / 1000 + 60, redirectUri })
      .mockResolvedValueOnce({ pending: true, signedIn: true })
      .mockResolvedValueOnce({ pending: false, signedIn: success })

    const result = signInSavedConnection(api, saved, url)

    await vi.advanceTimersByTimeAsync(0)
    expect($webappOauthPending.get()).toEqual({ connectionId: 'existing', redirectUri })
    await vi.runAllTimersAsync()
    await expect(result).resolves.toMatchObject({ connected: success, ok: success })
    expect($webappOauthPending.get()).toBeNull()
  })

  it.each([true, false])('keeps the redirect field until the current attempt finishes (success: %s)', async success => {
    vi.useFakeTimers()
    vi.spyOn(window, 'open').mockReturnValue(null)
    const { api, saved } = fixture('oauth')
    const redirectUri = 'http://127.0.0.1:9120/callback'

    api
      .mockResolvedValueOnce({ attemptId: 'new', authorizeUrl: url, expiresAt: Date.now() / 1000 + 60, redirectUri })
      .mockResolvedValueOnce({
        pending: true,
        pendingAttemptIds: ['new', 'other'],
        signedIn: true,
        completedAttemptIds: ['old']
      })
      .mockResolvedValueOnce({
        pending: true,
        pendingAttemptIds: ['other'],
        signedIn: true,
        completedAttemptIds: success ? ['new', 'other-success'] : ['old']
      })

    const result = signInSavedConnection(api, saved, url)

    await vi.advanceTimersByTimeAsync(0)
    expect.soft($webappOauthPending.get()).toEqual({ connectionId: 'existing', redirectUri })
    await vi.runAllTimersAsync()
    await expect(result).resolves.toMatchObject({ connected: success, ok: success })
    expect($webappOauthPending.get()).toBeNull()
  })
})
