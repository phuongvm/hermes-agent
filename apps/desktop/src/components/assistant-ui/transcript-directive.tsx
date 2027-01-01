import { useStore } from '@nanostores/react'
import { atom } from 'nanostores'
import type { FC, ReactNode } from 'react'
import { useId, useLayoutEffect, useMemo, useRef } from 'react'

import { useComposerScope, useComposerSurfaceId } from '@/app/chat/composer/scope'
import { useSessionView } from '@/app/chat/session-view'
import { usePaneVisible } from '@/components/pane-shell/pane-visibility'
import { type Contribution, useContributions } from '@/contrib'
import { $diskPluginsScanPending } from '@/contrib/plugins-store'
import { ContribBoundary } from '@/contrib/react/boundary'
import {
  type ParsedTranscriptDirective,
  type ReviewDirectiveOrigin,
  segmentTranscriptDirectives,
  TRANSCRIPT_DIRECTIVE_AREA,
  type TranscriptDirectiveContribution,
  type TranscriptParagraphSegment
} from '@/lib/transcript-directives'
import { createReviewDirectiveOrigin, type ReviewOriginController } from '@/store/review-binding'

const NULL_SESSION_ATOM = atom<null | string>(null)

function pluginIdFromContribution(contribution: Contribution): string {
  const source = contribution.source ?? ''

  if (source.startsWith('plugin:')) {
    return source.slice('plugin:'.length)
  }

  return contribution.id.split(':', 1)[0] || source || 'unknown'
}

/**
 * The transcript's directive slot. Given text, renders the plugin component
 * for every claimed `::name{...}` in it, in order — several, because models
 * merge lines under formatting pressure. Nothing renders for a name no plugin
 * claimed; that text stays the prose it always was.
 *
 * Resolution is registry-backed (`transcript.directives`), so hot-loading a
 * plugin upgrades already-rendered paragraphs in place, exactly like every
 * other contribution area.
 */

/** Extract the paragraph's text when it is text-only — directives never carry
 *  inline markup, so any non-string child disqualifies the paragraph. */
export function paragraphPlainText(children: ReactNode): string | null {
  if (typeof children === 'string') {
    return children
  }

  if (Array.isArray(children) && children.length > 0 && children.every(child => typeof child === 'string')) {
    return children.join('')
  }

  return null
}

/** The contribution claiming `name`, if any. First registration wins. */
function claimFor(contributions: readonly Contribution[], name: string) {
  return contributions.find(c => (c.data as TranscriptDirectiveContribution | undefined)?.name === name)
}

const DirectiveEntry: FC<{
  contribution: Contribution
  parsed: ParsedTranscriptDirective
  streaming: boolean
}> = ({ contribution, parsed, streaming }) => {
  const render = (contribution.data as TranscriptDirectiveContribution).render
  // The surface this transcript renders in (primary pane or a tile) names the
  // chat that owns the card, so its actions can address that chat's composer.
  const view = useSessionView()
  const storedId = useStore(view.$storedId ?? NULL_SESSION_ATOM)
  const runtimeId = useStore(view.$runtimeId ?? NULL_SESSION_ATOM)
  const transcriptStoredId = useStore(view.$transcriptStoredId ?? NULL_SESSION_ATOM)
  const composerScope = useComposerScope()
  const composerSurfaceId = useComposerSurfaceId()
  const paneVisible = usePaneVisible()
  const fallbackSurfaceId = useId()
  const sessionId = storedId || runtimeId || null
  const pluginId = pluginIdFromContribution(contribution)

  const originRef = useRef<{
    controller: ReviewOriginController
    pluginId: string
    view: typeof view
  } | null>(null)

  if (!originRef.current || originRef.current.pluginId !== pluginId || originRef.current.view !== view) {
    originRef.current?.controller.setMounted(false)
    originRef.current = {
      controller: createReviewDirectiveOrigin({
        composerScope,
        composerSurfaceId,
        fallbackSurfaceId,
        paneVisible,
        pluginId,
        runtimeId,
        storedId,
        transcriptStoredId,
        view
      }),
      pluginId,
      view
    }
  } else {
    originRef.current.controller.update({
      composerScope,
      composerSurfaceId,
      fallbackSurfaceId,
      paneVisible,
      runtimeId,
      storedId,
      transcriptStoredId
    })
  }

  const originController = originRef.current.controller

  useLayoutEffect(() => {
    originController.setMounted(true)

    return () => {
      originController.setMounted(false)
    }
  }, [originController])

  // Stable component IDENTITY per (render, parsed) — a fresh type per parent
  // render would remount the widget (card-sized jump). Streaming and the owning
  // session arrive as real props on that stable type, so the settle flip
  // re-renders the same mount instead of being memo-skipped (ref-only reads
  // were exactly that).
  const Leaf = useMemo(
    () =>
      function DirectiveLeafHost({
        origin,
        sessionId: owner,
        streaming: live
      }: {
        origin: ReviewDirectiveOrigin
        sessionId: null | string
        streaming: boolean
      }) {
        return (
          <>{render({ attrs: parsed.attrs, origin, sessionId: owner, source: parsed.source, streaming: live })}</>
        )
      },
    [render, parsed]
  )

  return (
    <ContribBoundary id={contribution.id} variant="chip">
      <Leaf origin={originController.origin} sessionId={sessionId} streaming={streaming} />
    </ContribBoundary>
  )
}

export const TranscriptDirectiveLeaf: FC<{ text: string; streaming?: boolean }> = ({ text, streaming }) => {
  const contributions = useContributions(TRANSCRIPT_DIRECTIVE_AREA)

  const segments = useMemo<TranscriptParagraphSegment[] | null>(() => segmentTranscriptDirectives(text), [text])

  const entries = useMemo(
    () =>
      (segments ?? []).flatMap(segment => {
        if (segment.kind !== 'directive') {
          return []
        }

        const match = claimFor(contributions, segment.directive.name)

        return match ? [{ key: `${match.id}:${segment.directive.source}`, match, parsed: segment.directive }] : []
      }),
    [contributions, segments]
  )

  if (entries.length === 0) {
    return null
  }

  return (
    <>
      {entries.map(entry => (
        <DirectiveEntry
          contribution={entry.match}
          key={entry.key}
          parsed={entry.parsed}
          streaming={streaming ?? false}
        />
      ))}
    </>
  )
}

/** A directive given as data rather than text: a plugin's card row
 *  (`ctx.post_card`). Renders the same contribution an assistant's `::name{...}`
 *  would, or nothing when no plugin claims the name (the caller shows the text). */
export const ClaimedDirective: FC<{ name: string; attrs: Readonly<Record<string, string>> }> = ({ name, attrs }) => {
  const contributions = useContributions(TRANSCRIPT_DIRECTIVE_AREA)
  const match = claimFor(contributions, name)
  const parsed = useMemo<ParsedTranscriptDirective>(() => ({ attrs: { ...attrs }, name, source: '' }), [attrs, name])

  return match ? <DirectiveEntry contribution={match} parsed={parsed} streaming={false} /> : null
}

/** True when a plugin claims directive `name` right now. */
export function useDirectiveClaimed(name: string | undefined): boolean {
  const contributions = useContributions(TRANSCRIPT_DIRECTIVE_AREA)

  return name !== undefined && claimFor(contributions, name) !== undefined
}

/** A paragraph resolved against the registry: the prose to keep as prose, the
 *  claimed directives to render as cards, and the ones a plugin may still claim
 *  (`pending`), in the order they were written. */
export type ResolvedParagraphSegment =
  { kind: 'prose'; text: string } | { kind: 'directive'; source: string } | { kind: 'pending' }

/**
 * How a paragraph should render. Null means "as the plain `<p>` it always
 * was" — no directive in it, or none that anyone registered.
 *
 * A directive nobody claimed is folded back into the prose around it, which is
 * what keeps this from taking text away from the reader: the only thing that
 * can be lifted out of a sentence is markup a plugin is standing by to draw.
 *
 * At startup the transcript paints before the installed plugins have loaded, so
 * until their first scan ends an unclaimed `::name{...}` is `pending`, not
 * prose. A bare `::name` stays text: it is far more often just words.
 */
export function useResolvedParagraph(text: string | null): ResolvedParagraphSegment[] | null {
  const contributions = useContributions(TRANSCRIPT_DIRECTIVE_AREA)
  const scanPending = useStore($diskPluginsScanPending)

  return useMemo(() => {
    const segments = text === null ? null : segmentTranscriptDirectives(text)

    if (!segments) {
      return null
    }

    const out: ResolvedParagraphSegment[] = []
    let lifted = false

    for (const segment of segments) {
      const isCard = segment.kind === 'directive' && claimFor(contributions, segment.directive.name) !== undefined

      if (isCard) {
        lifted = true
        out.push({ kind: 'directive', source: segment.directive.source })

        continue
      }

      if (scanPending && segment.kind === 'directive' && segment.directive.source.endsWith('}')) {
        lifted = true
        out.push({ kind: 'pending' })

        continue
      }

      // Prose, or an unclaimed directive that is only ever text. Merge into the
      // run before it so a fold never splits one sentence across two <p>s.
      const raw = segment.kind === 'prose' ? segment.text : segment.directive.source
      const previous = out.at(-1)

      if (previous?.kind === 'prose') {
        previous.text += raw
      } else {
        out.push({ kind: 'prose', text: raw })
      }
    }

    if (!lifted) {
      return null
    }

    return out.filter(segment => segment.kind !== 'prose' || segment.text.trim() !== '')
  }, [contributions, scanPending, text])
}
