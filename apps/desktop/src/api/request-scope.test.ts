import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { afterEach, describe, expect, test } from 'vitest'

import {
  $apiRequestScope as $clientRequestScope,
  type ApiRequestScope as ClientApiRequestScope,
  connectionScoped,
  getApiRequestProfile,
  setApiRequestConnection,
  setApiRequestProfile
} from './client'
import { $apiRequestScope, type ApiRequestScope } from './request-scope'

const apiDir = dirname(fileURLToPath(import.meta.url))

afterEach(() => {
  $apiRequestScope.set({ connectionId: null, profile: null })
})

describe('$apiRequestScope leaf-atom parity', () => {
  test('re-exports the exact leaf MapStore singleton from client.ts and propagates mutations', () => {
    expect($clientRequestScope).toBe($apiRequestScope)
    expect($apiRequestScope.get()).toEqual({ connectionId: null, profile: null })

    const observed: ApiRequestScope[] = []
    const unsub = $apiRequestScope.listen(value => {
      observed.push({ ...value })
    })

    try {
      setApiRequestProfile('work')
      setApiRequestConnection('remote-1')

      const current: ClientApiRequestScope = $clientRequestScope.get()
      expect(current).toEqual({ connectionId: 'remote-1', profile: 'work' })
      expect(getApiRequestProfile()).toBe('work')
      expect(connectionScoped()).toEqual({ connectionId: 'remote-1' })
      expect(observed).toEqual([
        { connectionId: null, profile: 'work' },
        { connectionId: 'remote-1', profile: 'work' }
      ])
    } finally {
      unsub()
    }
  })

  test('keeps request-scope.ts free of internal imports and wires desktop-metrics directly to it', () => {
    const leafSource = readFileSync(resolve(apiDir, 'request-scope.ts'), 'utf8')
    const internalImports = [...leafSource.matchAll(/from\s+['"]([^'"]+)['"]/g)].map(match => match[1])

    expect(internalImports).toEqual(['nanostores'])

    const metricsSource = readFileSync(resolve(apiDir, '../store/desktop-metrics.ts'), 'utf8')
    expect(metricsSource).toContain("import { $apiRequestScope } from '@/api/request-scope'")
    expect(metricsSource).not.toContain("from '@/api/client'")
  })
})
