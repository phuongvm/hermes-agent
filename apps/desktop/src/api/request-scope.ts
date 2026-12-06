import { map, type MapStore } from 'nanostores'

export interface ApiRequestScope {
  profile: string | null
  connectionId: string | null
}

// Leaf atom module so store modules (e.g. desktop-metrics) can subscribe to request-scope
// publication without forming an ESM cycle through api/client -> store/* -> desktop-metrics.
export const $apiRequestScope: MapStore<ApiRequestScope> = map<ApiRequestScope>({ profile: null, connectionId: null })
