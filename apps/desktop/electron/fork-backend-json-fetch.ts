import type { BackendFetchOptions } from './api-transport'
import { joinBackendApiUrl } from './backend-api-url'
import { type BackendJsonTransportDeps, createBackendJsonFetcher } from './backend-json-fetch'
import { executeWithNativeBearerSingleReplay } from './native-auth-decisions'

export interface ForkNativeAccessTokenProvider {
  (
    baseUrl: string,
    options?: {
      forceRefresh?: boolean
      rejectedAccessToken?: string
    }
  ): Promise<null | string>
  isTerminalSignedOut?: (baseUrl: string) => boolean
}

export interface ForkBackendJsonTransportDeps extends Omit<BackendJsonTransportDeps, 'ensureNativeAccessToken'> {
  ensureNativeAccessToken: ForkNativeAccessTokenProvider
}

function createSignedOutError(): Error & { code: string; reauthLatched: true; statusCode: number } {
  const err = new Error('Authentication required (signed-out)')

  return Object.assign(err, { statusCode: 401, code: 'ERR_SIGNED_OUT', reauthLatched: true as const })
}

/**
 * Fork wrapper around upstream's untouched `createBackendJsonFetcher`.
 * Preserves INV-3 (`isTerminalSignedOut` pre-I/O refusal and single-replay
 * native bearer rotation) and backward-compatible 404 capability fallbacks.
 */
export function createForkBackendJsonFetcher(deps: ForkBackendJsonTransportDeps) {
  return async function fetchJsonForBackend(
    descriptor: any,
    path: string,
    opts: BackendFetchOptions = {}
  ): Promise<any> {
    joinBackendApiUrl(descriptor.baseUrl, path)

    if (descriptor.authMode === 'oauth' && deps.ensureNativeAccessToken.isTerminalSignedOut?.(descriptor.baseUrl)) {
      throw createSignedOutError()
    }

    const baseFetch = createBackendJsonFetcher({
      ensureNativeAccessToken: baseUrl => deps.ensureNativeAccessToken(baseUrl),
      fetchJson: (url, token, fetchOpts) => {
        if (descriptor.authMode === 'oauth' && fetchOpts.bearer) {
          return executeWithNativeBearerSingleReplay(
            descriptor.baseUrl,
            fetchOpts.bearer,
            activeBearer => deps.fetchJson(url, token, { ...fetchOpts, bearer: activeBearer }),
            (rejectedBaseUrl, rejectedBearer) =>
              deps.ensureNativeAccessToken(rejectedBaseUrl, {
                forceRefresh: true,
                rejectedAccessToken: rejectedBearer
              })
          )
        }

        return deps.fetchJson(url, token, fetchOpts)
      },
      fetchJsonViaOauthSession: deps.fetchJsonViaOauthSession
    })

    try {
      return await baseFetch(descriptor, path, opts)
    } catch (error: any) {
      // Graceful backward-compatibility fallback for optional capability probe endpoints
      // on older remote backends that return 404 "No such API endpoint" (e.g. 0.21.1 backends).
      if (
        error?.statusCode === 404 &&
        typeof error?.message === 'string' &&
        error.message.includes('No such API endpoint')
      ) {
        if (path.startsWith('/api/audio/voice-live/status')) {
          return { ok: true, available: false, mode: 'chained', reason: 'Endpoint not supported on remote backend' }
        }

        if (path.includes('/timeline')) {
          return {
            session_id: '',
            profile: '',
            entries: [],
            pagination: { limit: 500, offset: 0, has_more: false, next_cursor: null }
          }
        }
      }

      throw error
    }
  }
}
