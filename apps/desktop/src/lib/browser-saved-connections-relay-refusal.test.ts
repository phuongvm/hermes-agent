// @vitest-environment jsdom
import { GatewayReauthRequiredError } from '@hermes/shared'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createPrimaryReauthState } from '@/app/gateway/hooks/primary-reauth-notice'
import type { DesktopConnectionsRegistry, DesktopRegistryConnection } from '@/global'
import { $defaultProfileRoute } from '@/store/default-profile'
import { $notifications } from '@/store/notifications'
import { $connection } from '@/store/session'
import { providePortalPresentation } from '@/store/shell-presentation'
import { clearWebappSession, seedWebappSession } from '@/test/webapp-session'

import { installBrowserDesktopBridge } from './browser-desktop-bridge'
import { WEBAPP_LAUNCH_REQUIRED } from './browser-launch-session'
import { resolveDesktopGatewayWsUrl } from './gateway-ws-url'

type RelayWindow = Window & {
  __HERMES_AUTH_REQUIRED__?: boolean
  __HERMES_BASE_PATH__?: boolean | string
  __HERMES_UI_SURFACE__?: string
  hermesDesktop?: Window['hermesDesktop']
}

const win = window as unknown as RelayWindow

const LOCAL: DesktopRegistryConnection = {
  id: 'local',
  kind: 'local',
  label: 'Hub',
  tokenPreview: null,
  tokenSet: false
}

const MINI: DesktopRegistryConnection = {
  authMode: 'token',
  headerNames: [],
  id: 'mini',
  kind: 'remote',
  label: 'Mini',
  tokenPreview: '...abcdef',
  tokenSet: true,
  url: 'https://mini.example.ts.net'
}

const registryWith = (rows: DesktopRegistryConnection[]): DesktopConnectionsRegistry => ({
  connections: [LOCAL, ...rows],
  lastUsed: 'local',
  launchMode: 'primary',
  primary: 'local',
  secureTokenStorage: true,
  version: 2
})

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { headers: { 'content-type': 'application/json' }, status })

function install({ surface = 'webapp' } = {}) {
  win.__HERMES_AUTH_REQUIRED__ = true
  win.__HERMES_BASE_PATH__ = '/hermes'
  win.__HERMES_UI_SURFACE__ = surface

  expect(installBrowserDesktopBridge()).toBe(true)

  return win.hermesDesktop!
}

beforeEach(() => {
  providePortalPresentation(atom(false))
})

afterEach(() => {
  delete win.__HERMES_AUTH_REQUIRED__
  delete win.__HERMES_BASE_PATH__
  delete win.__HERMES_UI_SURFACE__
  clearWebappSession()
  Reflect.deleteProperty(win, 'hermesDesktop')
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  window.localStorage.clear()
  window.history.replaceState(null, '', '/#/')
  $connection.set(null)
  $defaultProfileRoute.set(null)
  $notifications.set([])
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('pre-dial relay socket-ticket refusals in the Webapp', () => {
  it('routes pre-dial 401 X-Hermes-Relay-Refusal to remote gateway sign-in prompt without logging out local loopback or gated Webapp', async () => {
    const oauthMini: DesktopRegistryConnection = {
      ...MINI,
      authMode: 'oauth',
      tokenPreview: null,
      tokenSet: false
    }
    const lockedTokenRow: DesktopRegistryConnection = {
      ...MINI,
      authMode: 'token',
      id: 'locked-tok',
      label: 'Locked Token',
      tokenPreview: null,
      tokenSet: false
    }

    let localTicket401 = false
    const seenTicketSearches: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: URL) => {
        if (url.pathname === '/hermes/api/gateway-connections') {
          return json(registryWith([oauthMini, lockedTokenRow]))
        }
        if (url.pathname === '/hermes/api/profiles') {
          return json({ profiles: [{ name: 'default' }] })
        }
        if (url.pathname.endsWith('/api/profiles')) {
          return json({ profiles: [{ name: 'default' }] })
        }
        if (url.pathname.endsWith('/api/profiles/active')) {
          return json({ active: 'default', current: 'default' })
        }
        if (url.pathname.endsWith('/api/status')) {
          return json({})
        }
        if (url.pathname === '/hermes/api/webapp/socket-ticket') {
          seenTicketSearches.push(url.search)
          if (localTicket401) {
            return json({ detail: 'Session expired', error: 'session_expired', login_url: '/hermes/login' }, 401)
          }
          const cid = url.searchParams.get('connection_id')
          if (url.searchParams.get('socket') === 'relay' && cid === 'mini') {
            return new Response(
              JSON.stringify({
                connection_id: 'mini',
                detail: 'Sign in to this gateway first.',
                error: 'relay_signin_required',
                reason: 'not_signed_in'
              }),
              {
                headers: {
                  'Cache-Control': 'no-store',
                  'Content-Type': 'application/json',
                  'X-Hermes-Relay-Refusal': 'relay_signin_required'
                },
                status: 401
              }
            )
          }
          if (url.searchParams.get('socket') === 'relay' && cid === 'locked-tok') {
            return new Response(
              JSON.stringify({
                connection_id: 'locked-tok',
                detail: 'Locked Token has no saved credential. Edit it in Settings → Gateways.',
                error: 'relay_signin_required',
                reason: 'missing_credential'
              }),
              {
                headers: {
                  'Cache-Control': 'no-store',
                  'Content-Type': 'application/json',
                  'X-Hermes-Relay-Refusal': 'relay_signin_required'
                },
                status: 401
              }
            )
          }
          return json({ ticket: 'local-gw-ticket', ttl_seconds: 30 })
        }
        return json({})
      })
    )

    const reauthListener = vi.fn((event: Event) => event.preventDefault())
    window.addEventListener('hermes:browser-reauth-required', reauthListener)

    try {
      // (1) Loopback Webapp (authRequired: false): remote 401 + X-Hermes-Relay-Refusal never throws
      // webappSignInRequired, never fires REAUTH_EVENT, and routes to Settings -> Gateways sign-in prompt.
      win.__HERMES_AUTH_REQUIRED__ = false
      win.__HERMES_BASE_PATH__ = '/hermes'
      win.__HERMES_UI_SURFACE__ = 'webapp'
      seedWebappSession('loopback-valid-token')
      expect(installBrowserDesktopBridge()).toBe(true)
      const loopbackDesktop = win.hermesDesktop!

      const dialResult = await loopbackDesktop.getGatewayWsUrlFor!({ connectionId: 'mini', profile: 'default' })
      expect(seenTicketSearches).toContain('?socket=relay&connection_id=mini')
      expect(dialResult).toEqual({
        error: 'Sign in to this gateway first.',
        needsOauthLogin: true,
        ok: false
      })
      expect(reauthListener).not.toHaveBeenCalled()

      const conn = await loopbackDesktop.getConnectionFor!({ connectionId: 'mini', profile: 'default' })
      const wsErr = await resolveDesktopGatewayWsUrl(loopbackDesktop, conn).catch(e => e)
      expect(wsErr).toBeInstanceOf(GatewayReauthRequiredError)
      expect((wsErr as Error).message).not.toBe(WEBAPP_LAUNCH_REQUIRED)

      $notifications.set([])
      const primaryReauth = createPrimaryReauthState({
        isBootCompleted: () => false,
        isCancelled: () => false,
        markBootCompleted: () => {}
      })
      primaryReauth.recordFailure(wsErr)
      expect($notifications.get().length).toBeGreaterThan(0)
      expect($notifications.get()[0]?.detail).not.toBe(WEBAPP_LAUNCH_REQUIRED)

      // Token-mode missing_credential surfaces needsOauthLogin: false instead of blind WS dial.
      const tokResult = await loopbackDesktop.getGatewayWsUrlFor!({ connectionId: 'locked-tok', profile: 'default' })
      expect(tokResult).toEqual({
        error: 'Locked Token has no saved credential. Edit it in Settings → Gateways.',
        needsOauthLogin: false,
        ok: false
      })

      // Local Webapp gateway ticket still works (session was not invalidated).
      await expect(loopbackDesktop.getGatewayWsUrl!()).resolves.toMatchObject({ ok: true })

      // (2) Gated Webapp (authRequired: true): same remote 401 + header triggers zero local redirect.
      Reflect.deleteProperty(win, 'hermesDesktop')
      clearWebappSession()
      const gatedDesktop = install()
      const gatedDial = await gatedDesktop.getGatewayWsUrlFor!({ connectionId: 'mini', profile: 'default' })
      expect(gatedDial).toEqual({
        error: 'Sign in to this gateway first.',
        needsOauthLogin: true,
        ok: false
      })
      expect(reauthListener).not.toHaveBeenCalled()

      // (3) 401 WITHOUT X-Hermes-Relay-Refusal keeps legacy local reauth redirect unchanged.
      localTicket401 = true
      const localExpired = await gatedDesktop.getGatewayWsUrl!()
      expect(localExpired).toMatchObject({ needsOauthLogin: true, ok: false })
      expect(reauthListener).toHaveBeenCalledTimes(1)
    } finally {
      $notifications.set([])
      window.removeEventListener('hermes:browser-reauth-required', reauthListener)
    }
  })
})
