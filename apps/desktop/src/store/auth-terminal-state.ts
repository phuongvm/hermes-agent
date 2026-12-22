import { atom } from 'nanostores'

import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $connection } from '@/store/session'

export function createTerminalSignedOutError(): Error & { code: 'ERR_SIGNED_OUT'; statusCode: 401 } {
  const err = new Error('Authentication required (signed-out)')

  return Object.assign(err, { statusCode: 401 as const, code: 'ERR_SIGNED_OUT' as const })
}

export function isSignedOutAuthError(error: unknown): boolean {
  if (error && typeof error === 'object' && 'code' in error && (error as { code?: unknown }).code === 'ERR_SIGNED_OUT') {
    return true
  }

  const message = error instanceof Error ? error.message : String(error ?? '')

  return /Authentication required \(signed-out\)/i.test(message)
}

export function normalizeBaseUrl(url: string): string {
  const trimmed = String(url || '').trim()
  if (!trimmed) {
    return ''
  }

  try {
    const parsed = new URL(trimmed)
    return `${parsed.protocol}//${parsed.host.toLowerCase()}${parsed.pathname}`.replace(/\/+$/, '')
  } catch {
    return trimmed.replace(/\/+$/, '')
  }
}

export const $terminalSignedOutUrls = atom<string[]>([])

const resumeSyncHandlers = new Set<(baseUrl: string) => void | Promise<void>>()

export function isTerminalSignedOut(url?: string | null): boolean {
  const target = url !== undefined && url !== null ? url : $connection.get()?.baseUrl
  if (!target) {
    return false
  }

  const normalized = normalizeBaseUrl(target)
  return $terminalSignedOutUrls.get().includes(normalized)
}

export function isConnectionTerminalSignedOut(
  connectionId?: null | string,
  options?: { authHost?: boolean }
): boolean {
  if (options?.authHost) {
    return false
  }

  const id = String(connectionId ?? '').trim()
  if (id === 'local') {
    return false
  }

  if (id) {
    const registry = $connectionsRegistry.get()
    const row = registry?.connections.find(entry => entry.id === id)
    if (row) {
      if (row.kind === 'local' || row.kind === 'ssh' || row.authMode === 'token') {
        return false
      }

      return Boolean(row.url) && isTerminalSignedOut(row.url)
    }

    const active = $connection.get()
    if (active?.connectionId?.trim() === id) {
      return active.mode === 'remote' && Boolean(active.baseUrl) && isTerminalSignedOut(active.baseUrl)
    }

    return false
  }

  const active = $connection.get()
  if (active?.mode === 'local' || active?.connectionId?.trim() === 'local') {
    return false
  }

  return isTerminalSignedOut()
}

export function setTerminalSignedOut(url: string, signedOut: boolean, reason?: string): void {
  const normalized = normalizeBaseUrl(url)
  if (!normalized) {
    return
  }

  const current = $terminalSignedOutUrls.get()
  const exists = current.includes(normalized)

  if (signedOut) {
    if (!exists) {
      $terminalSignedOutUrls.set([...current, normalized])
    }
  } else {
    if (exists) {
      $terminalSignedOutUrls.set(current.filter(item => item !== normalized))
      resumeDeferredSync(normalized)
    }
  }
}

export function registerResumeSyncHandler(handler: (baseUrl: string) => void | Promise<void>): () => void {
  resumeSyncHandlers.add(handler)

  return () => {
    resumeSyncHandlers.delete(handler)
  }
}

export function resumeDeferredSync(baseUrl: string): void {
  for (const handler of Array.from(resumeSyncHandlers)) {
    try {
      void handler(baseUrl)
    } catch (error) {
      console.warn(`[auth-terminal-state] resumeSyncHandler failed for ${baseUrl}:`, error)
    }
  }
}

export function resetAuthTerminalState(): void {
  $terminalSignedOutUrls.set([])
  resumeSyncHandlers.clear()
}

export function initAuthTerminalStateListener(): () => void {
  const desktop = (typeof window !== 'undefined' ? (window as any).hermesDesktop : undefined)
  if (!desktop?.auth?.onTerminalStateChanged) {
    return () => {}
  }

  return desktop.auth.onTerminalStateChanged((payload: { baseUrl: string; signedOut: boolean; reason?: string }) => {
    if (payload && payload.baseUrl) {
      setTerminalSignedOut(payload.baseUrl, payload.signedOut, payload.reason)
    }
  })
}

// Auto-initialize when running in browser / electron window
if (typeof window !== 'undefined') {
  initAuthTerminalStateListener()
}
