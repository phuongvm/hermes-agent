import { atom, type ReadableAtom } from 'nanostores'

import {
  isReviewBindingRevokedError,
  pluginRestBound,
  type PluginRestOptions,
  REVIEW_BINDING_REVOKED_CODE,
  ReviewBindingRevokedError
} from '@/api/plugins'
import {
  type ComposerTarget,
  getVisibleComposerSurfaceId,
  requestComposerSubmitVerified
} from '@/app/chat/composer/focus'
import type { ComposerScope } from '@/app/chat/composer/scope'
import type { SessionView } from '@/app/chat/session-view'
import { $layoutTree } from '@/components/pane-shell/tree/store'
import type { DesktopRegistryConnection, HermesConnection } from '@/global'
import { sshTargetKey } from '@/lib/connection-scoped'
import { $connectionsRegistry, hasRegistryTopology, sshRemoteProfile } from '@/store/connection-registry-state'
import { $connectionSockets, type ConnectionSocketState } from '@/store/connection-sockets'
import { $activeGatewayProfile, $profiles, normalizeProfileKey } from '@/store/profile'
import {
  $activeSessionId,
  $connection,
  $cronSessions,
  $gatewayState,
  $messagingSessions,
  $selectedStoredSessionId,
  $sessionOwnerHintsVersion,
  $sessions,
  $unlistedSessionOwnerRows,
  getSessionOwnerHints
} from '@/store/session'
import { $focusedStoredSessionId, $focusedTreePaneId, TILE_PANE_PREFIX } from '@/store/session-focus'
import type { SessionOwnerRoute } from '@/store/session-request-router'
import { $focusedRuntimeId, $sessionStates, $sessionTiles } from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

export { isReviewBindingRevokedError, REVIEW_BINDING_REVOKED_CODE, ReviewBindingRevokedError }

export interface ReviewAuthorityIdentity {
  authorityIncarnation: string
  connectionId: string
  profile: string
  displayedProfile: string
  canonicalSessionId: string
  surfaceKind: 'primary' | 'tile'
  surfaceId: string
}

declare const REVIEW_ORIGIN_BRAND: unique symbol

/** Opaque mount-bound handle minted strictly by Desktop's transcript directive renderer. */
export interface ReviewDirectiveOrigin {
  readonly [REVIEW_ORIGIN_BRAND]?: true
}

export type ReviewBindingSnapshot =
  | { status: 'unavailable'; reason: string; revision: string }
  | { status: 'ambiguous'; reason: string; revision: string }
  | {
      status: 'verified'
      identity: ReviewAuthorityIdentity
      revision: string
      rest: <T>(path: string, opts?: PluginRestOptions) => Promise<T>
      submit: (text: string) => boolean
    }

export interface PluginReviewBinding {
  observe: (origin: ReviewDirectiveOrigin) => ReadableAtom<ReviewBindingSnapshot>
  observeFocused: () => ReadableAtom<ReviewBindingSnapshot>
}

export interface ReviewPinnedRoute {
  authorityIncarnation: string
  connectionId: string
  profile: string
}

export type ReviewBoundRestDispatcher = <T>(
  pluginId: string,
  checkCurrent: () => void,
  pinnedRoute: ReviewPinnedRoute,
  revision: string,
  path: string,
  opts?: PluginRestOptions
) => Promise<T>

export type ReviewBoundSubmitDispatcher = (
  text: string,
  params: {
    expectedIdentity: Pick<
      ReviewAuthorityIdentity,
      'authorityIncarnation' | 'canonicalSessionId' | 'connectionId' | 'profile'
    >
    surfaceId: string
    target: ComposerTarget
  }
) => boolean

let boundRestDispatcher: ReviewBoundRestDispatcher = pluginRestBound

let boundSubmitDispatcher: ReviewBoundSubmitDispatcher = requestComposerSubmitVerified

export function configureReviewBindingDispatchers(hooks: {
  rest?: ReviewBoundRestDispatcher
  submit?: ReviewBoundSubmitDispatcher
}): void {
  if (hooks.rest) {
    boundRestDispatcher = hooks.rest
  }

  if (hooks.submit) {
    boundSubmitDispatcher = hooks.submit
  }
}

const RESERVED_SESSION_IDS = new Set(['', 'new', 'active', '_'])

function isValidSessionCandidateId(value: null | string | undefined): value is string {
  if (typeof value !== 'string') {
    return false
  }

  const trimmed = value.trim()

  return Boolean(trimmed) && !RESERVED_SESSION_IDS.has(trimmed) && !/[\s\0]/.test(trimmed)
}

function normalizeEndpointUrl(url: null | string | undefined): string {
  return (url ?? '').trim().replace(/\/+$/, '')
}

function registrySshTarget(entry: DesktopRegistryConnection): string {
  const host = (entry.host ?? '').trim()

  if (!host) {
    return ''
  }

  const user = (entry.user ?? '').trim()
  const base = user ? `${user}@${host}` : host
  const port = entry.port

  return port && port !== 22 ? `${base}#${port}` : base
}

function connectionDescriptorSignature(conn: HermesConnection): string {
  if (conn.remoteKind === 'ssh') {
    // SSH tunnels pick a fresh local loopback port on every launch (HADESK-478 / Reviewer N2).
    // Pin the configured SSH target + remote identity + auth + profile instead of loopback URLs.
    return [
      'ssh',
      sshTargetKey(conn),
      conn.authMode ?? '',
      conn.remoteIdentity ?? '',
      conn.profile ?? ''
    ].join('|')
  }

  return [
    conn.mode ?? 'local',
    conn.remoteKind ?? '',
    normalizeEndpointUrl(conn.baseUrl),
    normalizeEndpointUrl(conn.wsUrl),
    conn.authMode ?? '',
    conn.remoteIdentity ?? '',
    conn.profile ?? ''
  ].join('|')
}

function registryEntrySignature(entry: DesktopRegistryConnection): string {
  const endpoint = entry.kind === 'ssh' ? `ssh:${registrySshTarget(entry)}` : normalizeEndpointUrl(entry.url)

  return [
    entry.kind,
    endpoint,
    entry.authMode ?? '',
    entry.org ?? '',
    entry.remoteProfile ?? '',
    entry.remoteHermesPath ?? '',
    entry.installId ?? ''
  ].join('|')
}

const $authorityEpochs = atom<Readonly<Record<string, number>>>({})
const $originSignal = atom<number>(0)

let watchersInstalled = false
let lastActiveConnectionId: string | null = null
let lastActiveConnSignature: string | null = null
let lastGatewayWasOpen = false
let lastRegistryByConn = new Map<string, string>()
let lastSocketStates: Record<string, ConnectionSocketState> = {}
let nextRevisionCounter = 0

function mintRevision(): string {
  nextRevisionCounter += 1

  return `rbv:${nextRevisionCounter}`
}

function notifyOriginListeners(): void {
  $originSignal.set($originSignal.get() + 1)
}

function deriveActiveConnectionId(conn: HermesConnection | null = $connection.get()): string {
  const explicit = conn?.connectionId?.trim()

  if (explicit) {
    return explicit
  }

  if (conn?.mode === 'remote') {
    return ''
  }

  const reg = $connectionsRegistry.get()

  if (!reg) {
    return 'local'
  }

  const primary = reg.primary?.trim() || ''

  return primary || 'local'
}

export function bumpReviewAuthorityEpoch(connectionId?: string): void {
  const id = (connectionId ?? (deriveActiveConnectionId() || lastActiveConnectionId || '')).trim()

  if (!id) {
    return
  }

  const current = $authorityEpochs.get()
  $authorityEpochs.set({ ...current, [id]: (current[id] ?? 0) + 1 })
}

function syncConnectionSnapshot(conn: HermesConnection | null): void {
  if (!conn) {
    if (lastActiveConnectionId && lastGatewayWasOpen) {
      bumpReviewAuthorityEpoch(lastActiveConnectionId)
    }

    lastActiveConnectionId = null
    lastActiveConnSignature = null

    return
  }

  const connId = conn.connectionId?.trim() || (conn.mode === 'remote' ? '' : 'local')
  const sig = connectionDescriptorSignature(conn)

  if (connId && lastActiveConnectionId === connId && lastActiveConnSignature !== null && lastActiveConnSignature !== sig) {
    bumpReviewAuthorityEpoch(connId)
  }

  lastActiveConnectionId = connId || null
  lastActiveConnSignature = sig
}

function syncGatewayStateSnapshot(state: ReturnType<typeof $gatewayState.get>): void {
  const activeId = deriveActiveConnectionId() || lastActiveConnectionId

  if (state === 'open') {
    lastGatewayWasOpen = true

    return
  }

  if (state === 'idle') {
    lastGatewayWasOpen = false

    return
  }

  if (lastGatewayWasOpen && activeId) {
    bumpReviewAuthorityEpoch(activeId)
  }

  lastGatewayWasOpen = false
}

function syncRegistrySnapshot(reg: ReturnType<typeof $connectionsRegistry.get>): void {
  if (!reg) {
    lastRegistryByConn.clear()

    return
  }

  const nextMap = new Map<string, string>()

  for (const entry of reg.connections) {
    const id = entry.id.trim()

    if (!id) {
      continue
    }

    const sig = registryEntrySignature(entry)
    nextMap.set(id, sig)
    const prev = lastRegistryByConn.get(id)

    if (prev !== undefined && prev !== sig) {
      bumpReviewAuthorityEpoch(id)
    }
  }

  for (const [oldId] of lastRegistryByConn) {
    if (!nextMap.has(oldId)) {
      bumpReviewAuthorityEpoch(oldId)
    }
  }

  lastRegistryByConn = nextMap
}

function syncSocketSnapshot(sockets: Readonly<Record<string, ConnectionSocketState>>): void {
  for (const [id, state] of Object.entries(sockets)) {
    const prev = lastSocketStates[id]

    if (prev === 'open' && state !== 'open') {
      bumpReviewAuthorityEpoch(id)
    }
  }

  lastSocketStates = { ...sockets }
}

function ensureAuthorityWatchers(): void {
  if (watchersInstalled) {
    return
  }

  watchersInstalled = true

  // Seed initial baseline without bumping, then react to all subsequent mutations.
  const initialConn = $connection.get()

  if (initialConn) {
    lastActiveConnectionId = initialConn.connectionId?.trim() || (initialConn.mode === 'remote' ? null : 'local')
    lastActiveConnSignature = connectionDescriptorSignature(initialConn)
  }

  lastGatewayWasOpen = $gatewayState.get() === 'open'
  const initialReg = $connectionsRegistry.get()

  if (initialReg) {
    for (const entry of initialReg.connections) {
      if (entry.id.trim()) {
        lastRegistryByConn.set(entry.id.trim(), registryEntrySignature(entry))
      }
    }
  }

  lastSocketStates = { ...$connectionSockets.get() }

  $connection.listen(syncConnectionSnapshot)
  $gatewayState.listen(syncGatewayStateSnapshot)
  $connectionsRegistry.listen(syncRegistrySnapshot)
  $connectionSockets.listen(syncSocketSnapshot)
}

export function _resetReviewBindingForTests(): void {
  $authorityEpochs.set({})
  lastActiveConnectionId = null
  lastActiveConnSignature = null
  lastGatewayWasOpen = $gatewayState.get() === 'open'
  lastRegistryByConn.clear()
  lastSocketStates = {}
  nextRevisionCounter = 0
}

function doesActiveConnectionMatchId(conn: HermesConnection | null, id: string): boolean {
  if (!conn) {
    return false
  }

  const explicit = conn.connectionId?.trim()

  if (explicit) {
    return explicit === id
  }

  return conn.mode !== 'remote' && id === 'local'
}

function isMissingFromLoadedRegistry(
  id: string,
  reg: ReturnType<typeof $connectionsRegistry.get>,
  regEntry: DesktopRegistryConnection | undefined,
  connMatchesId: boolean
): boolean {
  if (reg === null || regEntry || connMatchesId) {
    return false
  }

  return id !== 'local' || (reg.connections.length > 0 && !reg.connections.some(c => c.id.trim() === 'local'))
}

function isConnectionCurrentlyDisconnected(
  id: string,
  conn: HermesConnection | null,
  connMatchesId: boolean
): boolean {
  const gwState = $gatewayState.get()
  const activeSocketDown = gwState !== 'open' && gwState !== 'idle'

  if (connMatchesId) {
    return activeSocketDown
  }

  const sockState = $connectionSockets.get()[id]

  if (sockState === 'closed' || sockState === 'connecting') {
    return true
  }

  return !conn && activeSocketDown && id === (lastActiveConnectionId ?? 'local')
}

function encodeFingerprintParts(parts: readonly string[]): string {
  return parts.map(encodeURIComponent).join('|')
}

function buildLocalIncarnationCoordinate(
  conn: HermesConnection | null,
  connMatchesId: boolean,
  regEntry: DesktopRegistryConnection | undefined
): { fingerprint: string; machineKey: string; ok: true } {
  const authMode = connMatchesId ? (conn?.authMode ?? 'native') : 'native'
  const remoteIdentity = connMatchesId ? (conn?.remoteIdentity ?? '') : ''

  return {
    fingerprint: encodeFingerprintParts(['local', authMode, regEntry?.installId ?? '', remoteIdentity]),
    machineKey: 'local',
    ok: true
  }
}

function buildSshIncarnationCoordinate(
  id: string,
  conn: HermesConnection | null,
  connMatchesId: boolean,
  regEntry: DesktopRegistryConnection | undefined
): { fingerprint: string; machineKey: string; ok: true } | { ok: false; reason: string } {
  const sshTarget = (connMatchesId ? sshTargetKey(conn) : '') || (regEntry ? registrySshTarget(regEntry) : '')

  if (!sshTarget) {
    return { ok: false, reason: 'missing-ssh-endpoint' }
  }

  const activeConn = connMatchesId ? conn : null

  return {
    fingerprint: encodeFingerprintParts([
      'ssh',
      sshTarget,
      regEntry?.authMode ?? activeConn?.authMode ?? '',
      regEntry?.remoteProfile ?? activeConn?.profile ?? '',
      regEntry?.remoteHermesPath ?? '',
      regEntry?.installId ?? '',
      activeConn?.remoteIdentity ?? ''
    ]),
    machineKey: `registry:${encodeURIComponent(id)}:${encodeURIComponent(`ssh:${sshTarget}`)}`,
    ok: true
  }
}

function buildRemoteIncarnationCoordinate(
  id: string,
  conn: HermesConnection | null,
  connMatchesId: boolean,
  regEntry: DesktopRegistryConnection | undefined
): { fingerprint: string; machineKey: string; ok: true } | { ok: false; reason: string } {
  const activeConn = connMatchesId ? conn : null
  const endpoint = normalizeEndpointUrl(regEntry?.url || activeConn?.baseUrl || '')

  if (!endpoint) {
    return { ok: false, reason: 'missing-remote-endpoint' }
  }

  const wsPart = activeConn?.wsUrl ? normalizeEndpointUrl(activeConn.wsUrl) : ''

  return {
    fingerprint: encodeFingerprintParts([
      regEntry?.kind ?? activeConn?.remoteKind ?? 'remote',
      endpoint,
      wsPart,
      regEntry?.authMode ?? activeConn?.authMode ?? '',
      regEntry?.org ?? '',
      regEntry?.remoteProfile ?? '',
      regEntry?.installId ?? '',
      activeConn?.remoteIdentity ?? ''
    ]),
    machineKey: `registry:${encodeURIComponent(id)}:${encodeURIComponent(endpoint)}`,
    ok: true
  }
}

function selectIncarnationCoordinate(
  id: string,
  conn: HermesConnection | null,
  connMatchesId: boolean,
  regEntry: DesktopRegistryConnection | undefined
): { fingerprint: string; machineKey: string; ok: true } | { ok: false; reason: string } {
  const isLocal = id === 'local' && (!regEntry || regEntry.kind === 'local') && (!connMatchesId || conn?.mode !== 'remote')

  if (isLocal) {
    return buildLocalIncarnationCoordinate(conn, connMatchesId, regEntry)
  }

  if (regEntry?.kind === 'ssh' || (connMatchesId && conn?.remoteKind === 'ssh')) {
    return buildSshIncarnationCoordinate(id, conn, connMatchesId, regEntry)
  }

  return buildRemoteIncarnationCoordinate(id, conn, connMatchesId, regEntry)
}

function resolveAuthorityIncarnation(
  connectionId: string
): { authorityIncarnation: string; ok: true } | { ok: false; reason: string } {
  ensureAuthorityWatchers()
  const id = connectionId.trim()

  if (!id) {
    return { ok: false, reason: 'missing-connection-id' }
  }

  const reg = $connectionsRegistry.get()
  const regEntry = reg?.connections.find(c => c.id.trim() === id)
  const conn = $connection.get()
  const connMatchesId = doesActiveConnectionMatchId(conn, id)

  if (isMissingFromLoadedRegistry(id, reg, regEntry, connMatchesId)) {
    return { ok: false, reason: 'connection-not-registered' }
  }

  if (isConnectionCurrentlyDisconnected(id, conn, connMatchesId)) {
    return { ok: false, reason: 'connection-disconnected' }
  }

  const coord = selectIncarnationCoordinate(id, conn, connMatchesId, regEntry)

  if (!coord.ok) {
    return coord
  }

  const epoch = $authorityEpochs.get()[id] ?? 0

  return {
    authorityIncarnation: `inc:${encodeURIComponent(coord.machineKey)}:${coord.fingerprint}:${epoch}`,
    ok: true
  }
}

interface SlicedRow {
  row: SessionInfo
  slice: 'cron' | 'messaging' | 'recents' | 'stub'
}

function collectOwnerLookupSlicedRows(): SlicedRow[] {
  const recents = $sessions.get()
  const cron = $cronSessions.get()
  const messaging = $messagingSessions.get()
  const stubs = $unlistedSessionOwnerRows.get()

  const listedIds = new Set<string>()
  const out: SlicedRow[] = []

  for (const row of recents) {
    listedIds.add(row.id)
    out.push({ row, slice: 'recents' })
  }

  for (const row of cron) {
    listedIds.add(row.id)
    out.push({ row, slice: 'cron' })
  }

  for (const row of messaging) {
    listedIds.add(row.id)
    out.push({ row, slice: 'messaging' })
  }

  for (const stub of stubs) {
    if (!listedIds.has(stub.id)) {
      out.push({ row: stub, slice: 'stub' })
    }
  }

  return out
}

function resolveEffectiveProfile(connectionId: string, rawProfile: string, explicitTarget?: string): string {
  if (explicitTarget && explicitTarget.trim()) {
    return normalizeProfileKey(explicitTarget)
  }

  const sshProf = sshRemoteProfile(connectionId)

  if (typeof sshProf === 'string' && sshProf.trim()) {
    return normalizeProfileKey(sshProf)
  }

  return normalizeProfileKey(rawProfile)
}

function rowBelongsToNamespace(
  row: SessionInfo,
  connectionId: string,
  profile: string,
  displayedProfile: string,
  activeConnId: string
): boolean {
  const rowConn = (row.connection_id ?? '').trim()
  const resolvedConn = rowConn || activeConnId

  if (!resolvedConn || resolvedConn !== connectionId) {
    return false
  }

  const rowProf = normalizeProfileKey(row.profile)

  return rowProf === profile || rowProf === displayedProfile
}

function rowIdsForLineage(row: SessionInfo): { ids: string[]; ok: true; root: string } | { ok: false; reason: string } {
  if (!isValidSessionCandidateId(row.id)) {
    return { ok: false, reason: 'malformed-row-id' }
  }

  const id = row.id.trim()
  let root = id

  if (row._lineage_root_id !== undefined && row._lineage_root_id !== null) {
    if (typeof row._lineage_root_id !== 'string' || !isValidSessionCandidateId(row._lineage_root_id)) {
      return { ok: false, reason: 'malformed-lineage-root' }
    }

    root = row._lineage_root_id.trim()
  }

  const set = new Set<string>([id, root])

  if (row._lineage_ids !== undefined && row._lineage_ids !== null) {
    if (!Array.isArray(row._lineage_ids)) {
      return { ok: false, reason: 'malformed-lineage-ids' }
    }

    for (const seg of row._lineage_ids) {
      if (typeof seg !== 'string' || !isValidSessionCandidateId(seg)) {
        return { ok: false, reason: 'malformed-lineage-ids' }
      }

      set.add(seg.trim())
    }

    if (row._lineage_ids.length > 0 && !set.has(root)) {
      return { ok: false, reason: 'inconsistent-lineage-chain' }
    }
  }

  return { ids: [...set], ok: true, root }
}

function validateSameNamespaceLineage(
  sessionId: string,
  connectionId: string,
  profile: string,
  displayedProfile: string,
  slicedRows: readonly SlicedRow[],
  activeConnId: string
):
  | { aliases: string[]; canonicalSessionId: string; ok: true }
  | { ok: false; reason: string; status: 'ambiguous' | 'unavailable' } {
  if (!isValidSessionCandidateId(sessionId)) {
    return { ok: false, reason: 'invalid-session-id', status: 'unavailable' }
  }

  const targetId = sessionId.trim()
  const nsRows = slicedRows.filter(({ row }) =>
    rowBelongsToNamespace(row, connectionId, profile, displayedProfile, activeConnId)
  )

  const parsedRows: Array<{ ids: string[]; row: SessionInfo; root: string; slice: SlicedRow['slice'] }> = []

  for (const entry of nsRows) {
    const parsed = rowIdsForLineage(entry.row)

    if (!parsed.ok) {
      // Only fail if this malformed row could touch targetId or shares its raw id/root.
      const rawTouches =
        entry.row.id === targetId ||
        entry.row._lineage_root_id === targetId ||
        (Array.isArray(entry.row._lineage_ids) && entry.row._lineage_ids.includes(targetId))

      if (rawTouches) {
        return { ok: false, reason: parsed.reason, status: 'ambiguous' }
      }

      continue
    }

    parsedRows.push({ ids: parsed.ids, row: entry.row, root: parsed.root, slice: entry.slice })
  }

  // Transitive connected component of rows in this namespace touching targetId.
  const aliasSet = new Set<string>([targetId])
  const component: typeof parsedRows = []
  let grew = true

  while (grew) {
    grew = false

    for (const candidate of parsedRows) {
      if (component.includes(candidate)) {
        continue
      }

      if (candidate.ids.some(id => aliasSet.has(id))) {
        component.push(candidate)
        for (const id of candidate.ids) {
          aliasSet.add(id)
        }
        grew = true
      }
    }
  }

  if (component.length === 0) {
    return { aliases: [targetId], canonicalSessionId: targetId, ok: true }
  }

  // 1. Duplicate rows with identical id in the same slice within the same namespace => disputed.
  const seenSliceId = new Set<string>()

  for (const item of component) {
    const key = `${item.slice}\0${item.row.id.trim()}`

    if (seenSliceId.has(key)) {
      return { ok: false, reason: 'duplicate-same-namespace-row', status: 'ambiguous' }
    }

    seenSliceId.add(key)
  }

  // 2. Every row in the connected component must agree on ONE canonical root.
  const roots = new Set(component.map(item => item.root))

  if (roots.size !== 1) {
    return { ok: false, reason: 'conflicting-lineage-roots', status: 'ambiguous' }
  }

  const canonicalRoot = [...roots][0]

  // 3. Check for divergent sibling forks: if multiple distinct row.ids exist in the component,
  // there must be a single linear chain (one tip row whose ids include every other row.id).
  const distinctRowIds = [...new Set(component.map(item => item.row.id.trim()))]

  if (distinctRowIds.length > 1) {
    const hasCoveringTip = component.some(item => distinctRowIds.every(id => item.ids.includes(id)))

    if (!hasCoveringTip) {
      return { ok: false, reason: 'divergent-same-namespace-lineage', status: 'ambiguous' }
    }
  }

  aliasSet.add(canonicalRoot)

  return {
    aliases: [...aliasSet],
    canonicalSessionId: canonicalRoot,
    ok: true
  }
}

interface CandidateNamespace {
  connectionId: string
  displayedProfile: string
  profile: string
}

function makeCandidateNamespace(connectionId: string, rawDisplayed: string, rawTarget?: string): CandidateNamespace {
  const conn = connectionId.trim()
  const displayedProfile = normalizeProfileKey(rawDisplayed)

  return {
    connectionId: conn,
    displayedProfile,
    profile: resolveEffectiveProfile(conn, displayedProfile, rawTarget)
  }
}

function resolvePinnedSurfaceNamespace(params: {
  explicitRoute?: SessionOwnerRoute
  kind: 'primary' | 'tile'
  scopeConnectionId?: null | string
  scopeProfile?: null | string
  sessionId: string
}): CandidateNamespace | null {
  if (params.explicitRoute?.connectionId.trim()) {
    return makeCandidateNamespace(
      params.explicitRoute.connectionId,
      params.explicitRoute.profile,
      params.explicitRoute.targetProfile
    )
  }

  if (params.scopeConnectionId?.trim() && params.scopeProfile?.trim()) {
    const connectionId = params.scopeConnectionId.trim()
    const displayedProfile = normalizeProfileKey(params.scopeProfile)
    const matchingHint = getSessionOwnerHints(params.sessionId).find(
      h =>
        h.connectionId.trim() === connectionId &&
        (normalizeProfileKey(h.profile) === displayedProfile ||
          (h.targetProfile ? normalizeProfileKey(h.targetProfile) === displayedProfile : false))
    )

    return makeCandidateNamespace(connectionId, displayedProfile, matchingHint?.targetProfile)
  }

  if (params.kind === 'tile') {
    const tileRoute = $sessionTiles.get().find(t => t.storedSessionId === params.sessionId)?.ownerRoute

    if (tileRoute?.connectionId?.trim()) {
      return makeCandidateNamespace(tileRoute.connectionId, tileRoute.profile, tileRoute.targetProfile)
    }
  }

  return null
}

function rowTouchesSessionId(row: SessionInfo, sessionId: string): boolean {
  return (
    row.id === sessionId ||
    row._lineage_root_id === sessionId ||
    (Array.isArray(row._lineage_ids) && row._lineage_ids.includes(sessionId))
  )
}

function collectSessionNamespaceCandidates(
  sessionId: string,
  slicedRows: readonly SlicedRow[],
  activeConnId: string
): Map<string, CandidateNamespace> {
  const candidates = new Map<string, CandidateNamespace>()
  const addCandidate = (connectionId: string, rawDisplayed: string, rawTarget?: string) => {
    if (!connectionId.trim()) {
      return
    }

    const ns = makeCandidateNamespace(connectionId, rawDisplayed, rawTarget)
    candidates.set(`${ns.connectionId}\0${ns.profile}`, ns)
  }

  for (const hint of getSessionOwnerHints(sessionId)) {
    if (hint.connectionId?.trim()) {
      addCandidate(hint.connectionId, hint.profile, hint.targetProfile)
    }
  }

  for (const { row } of slicedRows) {
    if (!rowTouchesSessionId(row, sessionId)) {
      continue
    }

    const rowConn = (row.connection_id ?? '').trim()

    if (rowConn) {
      addCandidate(rowConn, row.profile ?? 'default')
    } else if (row.profile?.trim() && activeConnId) {
      addCandidate(activeConnId, row.profile)
    }
  }

  return candidates
}

function selectFromDiscoveredNamespaces(
  candidates: ReadonlyMap<string, CandidateNamespace>,
  kind: 'primary' | 'tile',
  activeConnId: string,
  activeProfile: string
):
  | { namespace: CandidateNamespace; ok: true }
  | { ok: false; reason: string; status: 'ambiguous' | 'unavailable' } {
  if (candidates.size === 1) {
    return { namespace: [...candidates.values()][0], ok: true }
  }

  if (candidates.size > 1) {
    if (kind === 'primary' && activeConnId) {
      const activeEffective = resolveEffectiveProfile(activeConnId, activeProfile)
      const direct =
        candidates.get(`${activeConnId}\0${activeEffective}`) ??
        [...candidates.values()].find(c => c.connectionId === activeConnId && c.displayedProfile === activeProfile)

      if (direct) {
        return { namespace: direct, ok: true }
      }
    }

    return { ok: false, reason: 'unpinned-multi-namespace-session', status: 'ambiguous' }
  }

  if (!hasRegistryTopology() && $profiles.get().length <= 1 && activeConnId === 'local') {
    const displayedProfile = normalizeProfileKey(activeProfile)

    return {
      namespace: { connectionId: 'local', displayedProfile, profile: displayedProfile },
      ok: true
    }
  }

  return { ok: false, reason: 'owner-unresolved', status: 'unavailable' }
}

function resolveSurfaceNamespace(params: {
  activeConnId: string
  activeProfile: string
  explicitRoute?: SessionOwnerRoute
  kind: 'primary' | 'tile'
  scopeConnectionId?: null | string
  scopeProfile?: null | string
  sessionId: string
  slicedRows: readonly SlicedRow[]
}):
  | { namespace: CandidateNamespace; ok: true }
  | { ok: false; reason: string; status: 'ambiguous' | 'unavailable' } {
  const pinned = resolvePinnedSurfaceNamespace(params)

  if (pinned) {
    return { namespace: pinned, ok: true }
  }

  const candidates = collectSessionNamespaceCandidates(params.sessionId, params.slicedRows, params.activeConnId)

  return selectFromDiscoveredNamespaces(candidates, params.kind, params.activeConnId, params.activeProfile)
}

export function resolveLiveSurfaceAuthorityIdentity(params: {
  explicitRoute?: SessionOwnerRoute
  kind: 'primary' | 'tile'
  scopeConnectionId?: null | string
  scopeProfile?: null | string
  sessionId: null | string | undefined
  surfaceId: string
}):
  | { aliases: string[]; identity: ReviewAuthorityIdentity; status: 'verified' }
  | { reason: string; status: 'ambiguous' | 'unavailable' } {
  if (!isValidSessionCandidateId(params.sessionId)) {
    return { reason: 'invalid-session-id', status: 'unavailable' }
  }

  const sessionId = params.sessionId.trim()
  const surfaceId = params.surfaceId.trim()

  if (!surfaceId) {
    return { reason: 'missing-surface-id', status: 'unavailable' }
  }

  const activeConnId = deriveActiveConnectionId()
  const activeProfile = normalizeProfileKey($activeGatewayProfile.get())
  const slicedRows = collectOwnerLookupSlicedRows()

  const nsResult = resolveSurfaceNamespace({
    activeConnId,
    activeProfile,
    explicitRoute: params.explicitRoute,
    kind: params.kind,
    scopeConnectionId: params.scopeConnectionId,
    scopeProfile: params.scopeProfile,
    sessionId,
    slicedRows
  })

  if (!nsResult.ok) {
    return { reason: nsResult.reason, status: nsResult.status }
  }

  const { connectionId, displayedProfile, profile } = nsResult.namespace
  const incResult = resolveAuthorityIncarnation(connectionId)

  if (!incResult.ok) {
    return { reason: incResult.reason, status: 'unavailable' }
  }

  const lineageResult = validateSameNamespaceLineage(
    sessionId,
    connectionId,
    profile,
    displayedProfile,
    slicedRows,
    activeConnId
  )

  if (!lineageResult.ok) {
    return { reason: lineageResult.reason, status: lineageResult.status }
  }

  return {
    aliases: lineageResult.aliases,
    identity: {
      authorityIncarnation: incResult.authorityIncarnation,
      canonicalSessionId: lineageResult.canonicalSessionId,
      connectionId,
      displayedProfile,
      profile,
      surfaceId,
      surfaceKind: params.kind
    },
    status: 'verified'
  }
}

export interface ReviewOriginMountInput {
  composerScope: ComposerScope
  composerSurfaceId: null | string
  fallbackSurfaceId: string
  paneVisible: boolean
  pluginId: string
  runtimeId: null | string
  storedId: null | string
  transcriptStoredId: null | string
  view: SessionView
}

interface OriginRecord {
  anchoredSessionId: null | string
  composerScope: ComposerScope
  composerSurfaceId: null | string
  disposed: boolean
  fallbackSurfaceId: string
  mounted: boolean
  paneVisible: boolean
  pluginId: string
  runtimeId: null | string
  storedId: null | string
  transcriptStoredId: null | string
  view: SessionView
}

const ORIGIN_RECORDS = new WeakMap<object, OriginRecord>()
const mountedSurfaceIdsByTarget = new Map<ComposerTarget, Set<string>>()

function registerMountedSurface(target: ComposerTarget, surfaceId: string): void {
  let bucket = mountedSurfaceIdsByTarget.get(target)

  if (!bucket) {
    bucket = new Set()
    mountedSurfaceIdsByTarget.set(target, bucket)
  }

  bucket.add(surfaceId)
}

function unregisterMountedSurface(target: ComposerTarget, surfaceId: string): void {
  const bucket = mountedSurfaceIdsByTarget.get(target)

  if (!bucket) {
    return
  }

  bucket.delete(surfaceId)

  if (bucket.size === 0) {
    mountedSurfaceIdsByTarget.delete(target)
  }
}

function resolveInitialPaintedSessionId(input: {
  runtimeId: null | string
  storedId: null | string
  transcriptStoredId: null | string
}): null | string {
  if (isValidSessionCandidateId(input.transcriptStoredId)) {
    return input.transcriptStoredId.trim()
  }

  const rt = input.runtimeId?.trim() || null

  if (rt) {
    const state = $sessionStates.get()[rt]

    if (state) {
      return isValidSessionCandidateId(state.storedSessionId) ? state.storedSessionId.trim() : null
    }
  }

  if (isValidSessionCandidateId(input.storedId)) {
    return input.storedId.trim()
  }

  return null
}

function effectiveOriginTarget(record: OriginRecord, sessionId: null | string): ComposerTarget {
  if (record.view.kind === 'tile' && record.composerScope.target === 'main' && sessionId) {
    return `tile:${sessionId}`
  }

  return record.composerScope.target
}

export interface ReviewOriginController {
  origin: ReviewDirectiveOrigin
  setMounted: (mounted: boolean) => void
  update: (next: Omit<ReviewOriginMountInput, 'pluginId' | 'view'>) => void
}

export function createReviewDirectiveOrigin(initial: ReviewOriginMountInput): ReviewOriginController {
  const token: ReviewDirectiveOrigin = Object.freeze({})
  const anchored = resolveInitialPaintedSessionId(initial)

  const record: OriginRecord = {
    anchoredSessionId: anchored,
    composerScope: initial.composerScope,
    composerSurfaceId: initial.composerSurfaceId,
    disposed: false,
    fallbackSurfaceId: initial.fallbackSurfaceId,
    mounted: true,
    paneVisible: initial.paneVisible,
    pluginId: initial.pluginId,
    runtimeId: initial.runtimeId,
    storedId: initial.storedId,
    transcriptStoredId: initial.transcriptStoredId,
    view: initial.view
  }

  ORIGIN_RECORDS.set(token, record)

  let registeredTarget: ComposerTarget | null = null
  let registeredSurface: string | null = null

  const syncSurfaceRegistration = () => {
    const surface = record.composerSurfaceId || record.fallbackSurfaceId
    const target = effectiveOriginTarget(record, record.anchoredSessionId)
    const shouldRegister = record.mounted && !record.disposed && record.paneVisible && Boolean(surface)

    if (registeredTarget && registeredSurface && (registeredTarget !== target || registeredSurface !== surface || !shouldRegister)) {
      unregisterMountedSurface(registeredTarget, registeredSurface)
      registeredTarget = null
      registeredSurface = null
    }

    if (shouldRegister && (!registeredTarget || !registeredSurface)) {
      registerMountedSurface(target, surface)
      registeredTarget = target
      registeredSurface = surface
    }
  }

  syncSurfaceRegistration()

  return {
    origin: token,
    setMounted(mounted: boolean) {
      if (mounted) {
        if (!record.mounted || record.disposed) {
          record.mounted = true
          record.disposed = false
          syncSurfaceRegistration()
          notifyOriginListeners()
        }
      } else if (record.mounted || !record.disposed) {
        record.mounted = false
        record.disposed = true
        syncSurfaceRegistration()
        notifyOriginListeners()
      }
    },
    update(next) {
      let changed = false

      if (record.composerScope !== next.composerScope) {
        record.composerScope = next.composerScope
        changed = true
      }

      if (record.composerSurfaceId !== next.composerSurfaceId) {
        record.composerSurfaceId = next.composerSurfaceId
        changed = true
      }

      if (record.fallbackSurfaceId !== next.fallbackSurfaceId) {
        record.fallbackSurfaceId = next.fallbackSurfaceId
        changed = true
      }

      if (record.paneVisible !== next.paneVisible) {
        record.paneVisible = next.paneVisible
        changed = true
      }

      if (record.runtimeId !== next.runtimeId || record.storedId !== next.storedId || record.transcriptStoredId !== next.transcriptStoredId) {
        record.runtimeId = next.runtimeId
        record.storedId = next.storedId
        record.transcriptStoredId = next.transcriptStoredId

        if (!record.anchoredSessionId) {
          const resolved = resolveInitialPaintedSessionId(next)

          if (resolved) {
            record.anchoredSessionId = resolved
          }
        }

        changed = true
      }

      syncSurfaceRegistration()

      if (changed) {
        notifyOriginListeners()
      }
    }
  }
}

function isOriginSurfaceFocused(record: OriginRecord, aliases: readonly string[]): boolean {
  const focusedPane = $focusedTreePaneId.get()
  const hasTree = $layoutTree.get() !== null || focusedPane !== undefined

  if (record.view.kind === 'tile') {
    if (hasTree) {
      if (!focusedPane?.startsWith(TILE_PANE_PREFIX)) {
        return false
      }

      const focusedTileSession = focusedPane.slice(TILE_PANE_PREFIX.length)

      return aliases.includes(focusedTileSession)
    }

    // In isolated unit tests with no layout tree, a tile is focused only when primary selection is absent or matches.
    const selected = $selectedStoredSessionId.get()

    return selected === null || aliases.includes(selected)
  }

  // Primary view: unfocused whenever a session tile holds layout focus.
  if (focusedPane?.startsWith(TILE_PANE_PREFIX)) {
    return false
  }

  const focusedStored = $focusedStoredSessionId.get()

  return Boolean(focusedStored && aliases.includes(focusedStored))
}

function validateMountedOriginRecord(
  pluginId: string,
  origin: ReviewDirectiveOrigin
): { ok: true; record: OriginRecord } | { ok: false; reason: string } {
  if (!origin || typeof origin !== 'object') {
    return { ok: false, reason: 'invalid-origin' }
  }

  const record = ORIGIN_RECORDS.get(origin as object)

  if (!record) {
    return { ok: false, reason: 'forged-origin' }
  }

  if (record.pluginId !== pluginId) {
    return { ok: false, reason: 'origin-plugin-mismatch' }
  }

  if (record.disposed || !record.mounted) {
    return { ok: false, reason: 'origin-disposed' }
  }

  if (!record.paneVisible) {
    return { ok: false, reason: 'pane-hidden' }
  }

  return { ok: true, record }
}

function readOriginLiveViewIds(record: OriginRecord): {
  anchorId: null | string
  livePainted: null | string
  liveRuntime: null | string
  liveStored: null | string
} {
  const livePainted = record.view.$transcriptStoredId ? record.view.$transcriptStoredId.get() : record.transcriptStoredId
  const liveStored = record.view.$storedId ? record.view.$storedId.get() : record.storedId
  const liveRuntime = record.view.$runtimeId ? record.view.$runtimeId.get() : record.runtimeId
  const anchorId =
    record.anchoredSessionId ??
    resolveInitialPaintedSessionId({
      runtimeId: liveRuntime,
      storedId: liveStored,
      transcriptStoredId: livePainted
    })

  return { anchorId, livePainted, liveRuntime, liveStored }
}

function checkOriginAlignmentAndFocus(
  record: OriginRecord,
  aliases: readonly string[],
  target: ComposerTarget,
  ids: { livePainted: null | string; liveRuntime: null | string; liveStored: null | string }
): string | null {
  if (ids.livePainted && !aliases.includes(ids.livePainted.trim())) {
    return 'painted-transcript-rotated'
  }

  if (!ids.liveStored || !aliases.includes(ids.liveStored.trim())) {
    return 'selection-switched'
  }

  if (ids.liveRuntime) {
    const rtState = $sessionStates.get()[ids.liveRuntime]

    if (rtState && (!rtState.storedSessionId || !aliases.includes(rtState.storedSessionId.trim()))) {
      return 'runtime-session-mismatch'
    }
  }

  if (!isOriginSurfaceFocused(record, aliases)) {
    return 'surface-unfocused'
  }

  if (record.composerSurfaceId) {
    const visibleDomSurface = getVisibleComposerSurfaceId(target)

    if (visibleDomSurface !== null && visibleDomSurface !== record.composerSurfaceId) {
      return 'surface-replaced'
    }
  }

  return null
}

function evaluateOriginBinding(
  pluginId: string,
  origin: ReviewDirectiveOrigin
):
  | { identity: ReviewAuthorityIdentity; status: 'verified'; target: ComposerTarget }
  | { reason: string; status: 'ambiguous' | 'unavailable' } {
  const validated = validateMountedOriginRecord(pluginId, origin)

  if (!validated.ok) {
    return { reason: validated.reason, status: 'unavailable' }
  }

  const { record } = validated
  const ids = readOriginLiveViewIds(record)

  if (!ids.anchorId || !isValidSessionCandidateId(ids.anchorId)) {
    return { reason: 'unproven-painted-session', status: 'unavailable' }
  }

  const resolved = resolveLiveSurfaceAuthorityIdentity({
    explicitRoute: record.view.$ownerRoute?.get(),
    kind: record.view.kind,
    scopeConnectionId: record.composerScope.connectionId,
    scopeProfile: record.composerScope.profile,
    sessionId: ids.anchorId,
    surfaceId: (record.composerSurfaceId || record.fallbackSurfaceId).trim()
  })

  if (resolved.status !== 'verified') {
    return resolved
  }

  const target = effectiveOriginTarget(record, ids.anchorId)
  const mismatchReason = checkOriginAlignmentAndFocus(record, resolved.aliases, target, ids)

  if (mismatchReason) {
    return { reason: mismatchReason, status: 'unavailable' }
  }

  return {
    identity: resolved.identity,
    status: 'verified',
    target
  }
}

function resolveFocusedSurfaceId(target: ComposerTarget): string {
  const domVisible = getVisibleComposerSurfaceId(target)

  if (domVisible) {
    return domVisible
  }

  const mountedSet = mountedSurfaceIdsByTarget.get(target)

  if (mountedSet && mountedSet.size === 1) {
    return [...mountedSet][0]
  }

  return `focused:${target}`
}

function evaluateFocusedBinding():
  | { identity: ReviewAuthorityIdentity; status: 'verified'; target: ComposerTarget }
  | { reason: string; status: 'ambiguous' | 'unavailable' } {
  const focusedPane = $focusedTreePaneId.get()
  const isTile = Boolean(focusedPane?.startsWith(TILE_PANE_PREFIX))
  const focusedSessionId = isTile
    ? focusedPane!.slice(TILE_PANE_PREFIX.length)
    : ($focusedStoredSessionId.get() ?? null)

  if (!focusedSessionId) {
    // Check whether an unmapped runtime ID is active with no stored session ID -> fail closed.
    const orphanRuntime = $focusedRuntimeId.get() ?? $activeSessionId.get()

    return {
      reason: orphanRuntime ? 'unproven-runtime-session' : 'no-focused-session',
      status: 'unavailable'
    }
  }

  if (!isValidSessionCandidateId(focusedSessionId)) {
    return { reason: 'invalid-session-id', status: 'unavailable' }
  }

  const kind: 'primary' | 'tile' = isTile ? 'tile' : 'primary'
  const target: ComposerTarget = isTile ? `tile:${focusedSessionId}` : 'main'
  const surfaceId = resolveFocusedSurfaceId(target)
  const tileRoute = isTile
    ? $sessionTiles.get().find(t => t.storedSessionId === focusedSessionId)?.ownerRoute
    : undefined

  const resolved = resolveLiveSurfaceAuthorityIdentity({
    explicitRoute: tileRoute,
    kind,
    sessionId: focusedSessionId,
    surfaceId
  })

  if (resolved.status !== 'verified') {
    return resolved
  }

  return {
    identity: resolved.identity,
    status: 'verified',
    target
  }
}

function semanticKeyForEvaluation(
  result:
    | { identity: ReviewAuthorityIdentity; status: 'verified'; target: ComposerTarget }
    | { reason: string; status: 'ambiguous' | 'unavailable' }
): string {
  if (result.status !== 'verified') {
    return `${result.status}\0${result.reason}`
  }

  const id = result.identity

  return [
    'verified',
    id.authorityIncarnation,
    id.connectionId,
    id.profile,
    id.displayedProfile,
    id.canonicalSessionId,
    id.surfaceKind,
    id.surfaceId,
    result.target
  ].join('\0')
}

export function createPluginReviewBinding(
  pluginId: string,
  track: (dispose: () => void) => () => void
): PluginReviewBinding {
  ensureAuthorityWatchers()
  let pluginDisposed = false
  const disposers = new Set<() => void>()

  const buildObserverAtom = (
    evaluate: () =>
      | { identity: ReviewAuthorityIdentity; status: 'verified'; target: ComposerTarget }
      | { reason: string; status: 'ambiguous' | 'unavailable' }
  ): ReadableAtom<ReviewBindingSnapshot> => {
    let currentKey = ''
    let currentRevision = ''

    const computeNext = (): ReviewBindingSnapshot | null => {
      const outcome = pluginDisposed ? ({ reason: 'plugin-disposed', status: 'unavailable' } as const) : evaluate()
      const nextKey = semanticKeyForEvaluation(outcome)

      if (nextKey === currentKey) {
        return null
      }

      currentKey = nextKey
      const snapshotRevision = mintRevision()
      currentRevision = snapshotRevision

      if (outcome.status !== 'verified') {
        return {
          reason: outcome.reason,
          revision: snapshotRevision,
          status: outcome.status
        }
      }

      const frozenIdentity = Object.freeze({ ...outcome.identity })
      const pinnedTarget = outcome.target
      const pinnedRoute: ReviewPinnedRoute = Object.freeze({
        authorityIncarnation: frozenIdentity.authorityIncarnation,
        connectionId: frozenIdentity.connectionId,
        profile: frozenIdentity.profile
      })

      const isSnapshotStillCurrent = (): boolean => {
        if (pluginDisposed) {
          return false
        }

        // Recompute synchronously against live stores before every dispatch and after every await.
        refresh()

        return currentRevision === snapshotRevision && currentKey === nextKey
      }

      return {
        identity: frozenIdentity,
        rest: <T>(path: string, opts?: PluginRestOptions) =>
          boundRestDispatcher<T>(
            pluginId,
            () => {
              if (!isSnapshotStillCurrent()) {
                throw new ReviewBindingRevokedError()
              }
            },
            pinnedRoute,
            snapshotRevision,
            path,
            opts
          ),
        revision: snapshotRevision,
        status: 'verified',
        submit: (text: string) => {
          if (!isSnapshotStillCurrent()) {
            return false
          }

          return boundSubmitDispatcher(text, {
            expectedIdentity: {
              authorityIncarnation: frozenIdentity.authorityIncarnation,
              canonicalSessionId: frozenIdentity.canonicalSessionId,
              connectionId: frozenIdentity.connectionId,
              profile: frozenIdentity.profile
            },
            surfaceId: frozenIdentity.surfaceId,
            target: pinnedTarget
          })
        }
      }
    }

    const initialSnapshot =
      computeNext() ?? ({ reason: 'unavailable', revision: mintRevision(), status: 'unavailable' } as const)
    const $snapshot = atom<ReviewBindingSnapshot>(initialSnapshot)

    function refresh(): void {
      const next = computeNext()

      if (next) {
        $snapshot.set(next)
      }
    }

    const watchedStores: Array<{ listen: (cb: () => void) => () => void }> = [
      $authorityEpochs,
      $originSignal,
      $connection,
      $gatewayState,
      $connectionsRegistry,
      $connectionSockets,
      $activeGatewayProfile,
      $profiles,
      $sessions,
      $cronSessions,
      $messagingSessions,
      $unlistedSessionOwnerRows,
      $sessionOwnerHintsVersion,
      $selectedStoredSessionId,
      $activeSessionId,
      $focusedStoredSessionId,
      $focusedTreePaneId,
      $focusedRuntimeId,
      $sessionStates,
      $sessionTiles,
      $layoutTree
    ]

    const unsubs = watchedStores
      .filter(store => Boolean(store && typeof store.listen === 'function'))
      .map(store => store.listen(refresh))

    const stopObserver = () => {
      while (unsubs.length > 0) {
        unsubs.pop()?.()
      }

      refresh()
    }

    disposers.add(stopObserver)

    // Ensure `.get()` always reflects live synchronous store state even if read inside another listener batch.
    const rawGet = $snapshot.get.bind($snapshot)
    $snapshot.get = () => {
      refresh()

      return rawGet()
    }

    return $snapshot
  }

  track(() => {
    pluginDisposed = true

    for (const stop of [...disposers]) {
      disposers.delete(stop)
      stop()
    }
  })

  return {
    observe: (origin: ReviewDirectiveOrigin) => buildObserverAtom(() => evaluateOriginBinding(pluginId, origin)),
    observeFocused: () => buildObserverAtom(() => evaluateFocusedBinding())
  }
}
