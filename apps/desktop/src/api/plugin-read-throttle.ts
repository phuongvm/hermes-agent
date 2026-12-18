import { $apiRequestScope } from './client'

export const PLUGIN_ROUTE_BACKOFF_CODE = 'ERR_PLUGIN_ROUTE_BACKOFF'

const BASE_BACKOFF_MS = 5_000
const MAX_BACKOFF_MS = 30_000
const JITTER_MIN = 0.8
const JITTER_SPAN = 0.4
const RETRIABLE_STATUS_CODES = new Set([502, 503, 504])
const TIMEOUT_CODES = new Set(['ECONNABORTED', 'ETIMEDOUT', 'UND_ERR_CONNECT_TIMEOUT'])
const TIMEOUT_NAMES = new Set(['AbortError', 'TimeoutError'])
const TIMEOUT_MESSAGE_RE = /timed out|timeout|etimedout|aborterror/i
const GATEWAY_5XX_MESSAGE_RE = /\b(?:502|503|504)\b/

export interface PluginReadOptions {
  bypassBackoff?: boolean
  partitionKey?: string
}

export interface PluginRouteBackoffError extends Error {
  code: typeof PLUGIN_ROUTE_BACKOFF_CODE
  pluginId: string
  retryAfterMs: number
  suffix: string
}

interface RouteBackoffState {
  consecutiveFailures: number
  retryAfterMs: number
}

const inFlightByRoute = new Map<string, Promise<unknown>>()
const backoffByRoute = new Map<string, RouteBackoffState>()

const currentScopeKey = () => {
  const current = $apiRequestScope.get()

  return `${current.connectionId ?? ''}\n${current.profile ?? ''}`
}

let scopeListenerAttached = false
let observedScopeKey = ''

function ensureScopeListener(): void {
  if (scopeListenerAttached) {
    return
  }

  scopeListenerAttached = true
  observedScopeKey = currentScopeKey()
  $apiRequestScope.listen(() => {
    const next = currentScopeKey()

    if (next === observedScopeKey) {
      return
    }

    observedScopeKey = next
    backoffByRoute.clear()
  })
}

function buildRouteKey(scopeKey: string, pluginId: string, suffix: string, partitionKey?: string): string {
  return partitionKey
    ? `${scopeKey}\0${pluginId}\0${suffix}\0${partitionKey}`
    : `${scopeKey}\0${pluginId}\0${suffix}`
}

function clearPluginBackoff(scopeKey: string, pluginId: string): void {
  const prefix = `${scopeKey}\0${pluginId}\0`

  for (const key of backoffByRoute.keys()) {
    if (key.startsWith(prefix)) {
      backoffByRoute.delete(key)
    }
  }
}

function createBackoffError(pluginId: string, suffix: string, retryAfterMs: number): PluginRouteBackoffError {
  const remainingMs = Math.max(0, retryAfterMs - Date.now())
  const err = new Error(`Plugin route /api/plugins/${pluginId}${suffix} backing off (${remainingMs}ms remaining)`)

  return Object.assign(err, {
    code: PLUGIN_ROUTE_BACKOFF_CODE,
    pluginId,
    retryAfterMs,
    suffix
  }) as PluginRouteBackoffError
}

export function isPluginRouteBackoffError(error: unknown): error is PluginRouteBackoffError {
  return Boolean(
    error &&
    typeof error === 'object' &&
    (error as { code?: unknown }).code === PLUGIN_ROUTE_BACKOFF_CODE
  )
}

export function isRetriablePluginFailure(error: unknown): boolean {
  if (!error || typeof error !== 'object') {
    return false
  }

  const record = error as { code?: unknown; message?: unknown; name?: unknown; status?: unknown; statusCode?: unknown }

  const numericStatus =
    typeof record.status === 'number'
      ? record.status
      : typeof record.statusCode === 'number'
        ? record.statusCode
        : null

  if (numericStatus !== null) {
    return RETRIABLE_STATUS_CODES.has(numericStatus)
  }

  if (typeof record.code === 'string' && TIMEOUT_CODES.has(record.code)) {
    return true
  }

  if (typeof record.name === 'string' && TIMEOUT_NAMES.has(record.name)) {
    return true
  }

  const message = typeof record.message === 'string' ? record.message : ''

  return TIMEOUT_MESSAGE_RE.test(message) || GATEWAY_5XX_MESSAGE_RE.test(message)
}

function computeBackoffDelayMs(consecutiveFailures: number): number {
  const stepMs = Math.min(MAX_BACKOFF_MS, BASE_BACKOFF_MS * 2 ** Math.max(0, consecutiveFailures - 1))
  const jitter = JITTER_MIN + Math.random() * JITTER_SPAN

  return Math.min(MAX_BACKOFF_MS, Math.round(stepMs * jitter))
}

export function resetPluginReadThrottle(): void {
  ensureScopeListener()
  inFlightByRoute.clear()
  backoffByRoute.clear()
  observedScopeKey = currentScopeKey()
}

export function executePluginRead<T>(
  scopeKey: string,
  pluginId: string,
  suffix: string,
  method: string,
  run: () => Promise<T>,
  opts?: PluginReadOptions
): Promise<T> {
  ensureScopeListener()
  const normalizedMethod = String(method || 'GET').trim().toUpperCase()

  if (normalizedMethod !== 'GET') {
    clearPluginBackoff(scopeKey, pluginId)

    return run()
  }

  const routeKey = buildRouteKey(scopeKey, pluginId, suffix, opts?.partitionKey)
  const now = Date.now()
  const existingBackoff = backoffByRoute.get(routeKey)

  if (opts?.bypassBackoff) {
    if (existingBackoff) {
      existingBackoff.retryAfterMs = 0
    }
  } else if (existingBackoff && now < existingBackoff.retryAfterMs) {
    return Promise.reject(createBackoffError(pluginId, suffix, existingBackoff.retryAfterMs))
  }

  const active = inFlightByRoute.get(routeKey) as Promise<T> | undefined

  if (active) {
    return active
  }

  let pending: Promise<T> | undefined

  pending = (async () => {
    try {
      const response = await run()
      backoffByRoute.delete(routeKey)

      return response
    } catch (error) {
      if (isRetriablePluginFailure(error)) {
        const priorFailures = backoffByRoute.get(routeKey)?.consecutiveFailures ?? 0
        const nextFailures = priorFailures + 1
        const delayMs = computeBackoffDelayMs(nextFailures)

        backoffByRoute.set(routeKey, {
          consecutiveFailures: nextFailures,
          retryAfterMs: Date.now() + delayMs
        })
      }

      throw error
    } finally {
      if (inFlightByRoute.get(routeKey) === pending) {
        inFlightByRoute.delete(routeKey)
      }
    }
  })()

  inFlightByRoute.set(routeKey, pending)

  return pending
}
