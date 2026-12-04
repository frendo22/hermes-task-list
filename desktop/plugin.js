/**
 * Task List pane: open work from the task-list backend (`GET /api/plugins/task-list/items`).
 * Agent cards are grouped Needs you / Running / Waiting on others / Done today, with live PR/CI,
 * worker and subagent state; then one section per checklist and a collapsed "Older" section.
 *
 * "Chat about this" only prefills the chat the user last typed in with `[task #<id>: <title>] `
 * through `host.composer` (nothing is sent). With no chat input to address, the reference is
 * copied to the clipboard instead. "Mark as done" / "Cancel" hide the card at once and, unless
 * undone within UNDO_MS, POST `/items/<id>/close` to the backend. Cards from sources (workers,
 * subagents) are read-only.
 *
 * The pane has no close button (`hideOnly`): closing a plugin's only pane would turn the whole
 * plugin off. Hide it from the tab menu; turn the plugin off in Capabilities → Plugins.
 */

import {
  atom,
  Badge,
  Button,
  Codicon,
  cn,
  ErrorState,
  haptic,
  host,
  PALETTE_AREA,
  PANES_AREA,
  pluginSettingsHref,
  queryClient,
  ScrollArea,
  STATUSBAR_AREAS,
  Tip,
  usePluginI18n,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
import { useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'task-list'
const PANE_ID = `${ID}:list`
const QUERY_KEY = [`plugin:${ID}`, 'items']
const DEFAULT_REFRESH_MS = 60_000
const UNDO_MS = 5_000

export const MESSAGES = {
  en: {
    pane: { title: 'Task List' },
    palette: { show: 'Show task list' },
    section: {
      'needs-you': 'Needs you',
      running: 'Running',
      waiting: 'Waiting on others',
      done: 'Done today',
      older: n => `Older (${n})`
    },
    count: {
      'needs-you': n => `${n} need you`,
      running: n => `${n} running`,
      waiting: n => `${n} waiting`,
      done: n => `${n} done`,
      open: n => `${n} open items`
    },
    chip: { label: n => `👤 ${n} need you`, tip: 'Open the Task List pane' },
    card: {
      chat: 'Chat about this',
      chatTip: 'Puts a reference to this card in the chat input; nothing is sent',
      done: 'Mark as done',
      cancel: 'Cancel',
      undo: 'Undo',
      marking: 'Marking as done…',
      cancelling: 'Cancelling…',
      details: 'Details',
      copyId: 'Copy the id',
      readOnly: 'From a source; it leaves the list when the work stops'
    },
    status: {
      loading: 'Loading…',
      updated: time => `updated ${time}`,
      nothing: 'Nothing here.',
      unavailable: 'Task list unavailable',
      retry: 'Retry',
      refreshFailed: error => `Refresh failed, showing the last result: ${error}`,
      sourceError: (label, error) => `${label}: ${error}`,
      empty: 'No tasks yet. Ask your agent to track a piece of work, or add a checklist in Settings.',
      openSettings: 'Open Task List settings'
    },
    notify: {
      copied: text => `Copied ${text}`,
      noClipboard: 'Clipboard is not available.',
      copiedInstead: 'No chat input to write to. The reference is on the clipboard.',
      noInput: 'No chat input to write to, and the clipboard is not available.',
      closeFailed: (id, error) => `Could not close #${id}: ${error}`,
      unloaded: n => `Task List unloaded: ${n} card(s) were not closed`,
      notWeb: url => `Not opening a non-web link: ${url}`,
      openFailed: url => `Could not open ${url}`,
      noReveal: 'This app version cannot reveal panes. Open Task List from the layout.'
    }
  }
}

const STATE_SECTIONS = ['needs-you', 'running', 'waiting', 'done']

// Parts of the live line that get a theme colour.
const LIVE_COLORS = {
  'CI failed': 'red',
  'CI green': 'green',
  'CI running': 'yellow',
  'PR merged': 'green',
  'worker running': 'yellow',
  'subagent running': 'yellow'
}

const AREA_COLORS = new Set(['blue', 'cyan', 'green', 'orange', 'purple', 'red', 'yellow'])

const tint = (color, percent) => `color-mix(in srgb, var(--ui-${color}) ${percent}%, transparent)`

// Module-level translator for handlers (notifications, palette label); React uses usePluginI18n.
let translate = key => key

function useItems(ctx) {
  return useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => ctx.rest('/items', { timeoutMs: 90_000 }),
    refetchInterval: query => (query.state.data?.refresh_seconds ?? 0) * 1000 || DEFAULT_REFRESH_MS,
    retry: 1
  })
}

function refresh() {
  void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
}

function showPane() {
  if (typeof host.revealPane !== 'function') {
    host.notify({ kind: 'warning', message: translate('notify.noReveal') })

    return
  }

  host.revealPane(PANE_ID)
}

async function copyText(ctx, text) {
  const copied = await ctx.os.writeClipboard(text)

  if (copied) {
    host.notify({ kind: 'success', message: translate('notify.copied', text) })
  } else {
    host.notify({ kind: 'error', message: translate('notify.noClipboard') })
  }
}

async function copyInstead(ctx, text) {
  const copied = await ctx.os.writeClipboard(text)

  if (copied) {
    host.notify({ kind: 'warning', message: translate('notify.copiedInstead') })
  } else {
    host.notify({ kind: 'error', message: translate('notify.noInput') })
  }
}

// Prefill the chat the user last typed in with the card reference; never send. An empty input gets
// `<reference> ` (setDraft keeps the trailing space); typed text gets the reference appended on the
// same line (insertText trims). Both leave the caret at the end.
async function chatAbout(ctx, item) {
  haptic('tap')

  const reference = `[task #${item.id}: ${item.title}]`

  if (!host.composer) {
    await copyInstead(ctx, `${reference} `)

    return
  }

  const draft = await host.composer.getDraft(null)
  let written = false

  if (draft && draft.trim()) {
    written = await host.composer.insertText(null, reference, { mode: 'inline' })
  } else {
    written = await host.composer.setDraft(null, `${reference} `)
  }

  if (!written) {
    await copyInstead(ctx, `${reference} `)

    return
  }

  host.composer.focus(null)
}

// Closing a card: it hides at once ($pending, with Undo) and is written after UNDO_MS. A committed id
// stays hidden ($closed) until the refetched list no longer has it.
const $pending = atom({})
const $closed = atom({})
const timers = new Map()

const without = (map, id) => Object.fromEntries(Object.entries(map).filter(([key]) => key !== id))

function startClose(ctx, item, outcome) {
  haptic('tap')
  $pending.set({ ...$pending.get(), [item.id]: outcome })
  timers.set(
    item.id,
    window.setTimeout(() => void commitClose(ctx, item.id), UNDO_MS)
  )
}

function undoClose(id) {
  window.clearTimeout(timers.get(id))
  timers.delete(id)
  $pending.set(without($pending.get(), id))
}

async function commitClose(ctx, id) {
  const outcome = $pending.get()[id]

  timers.delete(id)
  $pending.set(without($pending.get(), id))

  if (!outcome) {
    return
  }

  $closed.set({ ...$closed.get(), [id]: true })

  try {
    await ctx.rest(`/items/${encodeURIComponent(id)}/close`, { method: 'POST', body: { outcome }, timeoutMs: 90_000 })
    await queryClient.invalidateQueries({ queryKey: QUERY_KEY })
  } catch (error) {
    host.notify({ kind: 'error', message: translate('notify.closeFailed', id, error?.message ?? error) })
  }

  $closed.set(without($closed.get(), id))
}

// An unloading plugin drops closes still inside their undo window: nothing was written for them yet.
function dropPendingCloses() {
  if (timers.size) {
    host.notify({ kind: 'warning', message: translate('notify.unloaded', timers.size) })
  }

  for (const timer of timers.values()) {
    window.clearTimeout(timer)
  }

  timers.clear()
  $pending.set({})
}

function openLink(ctx, url) {
  if (!/^https?:\/\//i.test(url)) {
    host.notify({ kind: 'error', message: translate('notify.notWeb', url) })

    return
  }

  void ctx.os.openExternal(url).then(opened => {
    if (!opened) {
      host.notify({ kind: 'error', message: translate('notify.openFailed', url) })
    }
  })
}

function AreaBadge({ area, color }) {
  if (!AREA_COLORS.has(color)) {
    return jsx(Badge, { className: 'mt-px', variant: 'muted', children: area })
  }

  return jsx(Badge, {
    className: 'mt-px',
    style: { background: tint(color, 16), color: `var(--ui-${color})` },
    children: area
  })
}

function LiveLine({ text }) {
  const parts = text.split(' · ')

  return jsx('div', {
    className: 'mt-0.5 text-[0.6875rem]',
    style: { color: 'var(--ui-text-tertiary)' },
    children: parts.map((part, i) => {
      let separator = null
      if (i > 0) {
        separator = ' · '
      }

      let style
      if (LIVE_COLORS[part]) {
        style = { color: `var(--ui-${LIVE_COLORS[part]})` }
      }

      return jsxs(
        'span',
        {
          children: [separator, jsx('span', { style, children: part })]
        },
        i
      )
    })
  })
}

function Details({ t, text }) {
  const [open, setOpen] = useState(false)
  let chevron = 'chevron-right'
  let body = null
  if (open) {
    chevron = 'chevron-down'
    body = jsx('div', {
      className: 'mt-1.5 rounded-md px-3 py-2 text-[0.6875rem] leading-relaxed select-text',
      style: {
        border: '1px solid var(--ui-stroke-secondary)',
        color: 'var(--ui-text-secondary)',
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word'
      },
      children: text
    })
  }

  return jsxs('div', {
    className: 'mt-1.5',
    children: [
      jsxs('button', {
        className: 'inline-flex items-center gap-1 text-[0.6875rem] hover:underline',
        onClick: () => setOpen(!open),
        style: { color: 'var(--ui-accent)' },
        type: 'button',
        children: [jsx(Codicon, { name: chevron, size: 11 }), t('card.details')]
      }),
      body
    ]
  })
}

// Bottom of a card: "Chat about this" on the left, "Mark as done" / "Cancel" on the right. While a
// close waits out its undo window the row says what will happen and offers Undo instead.
function CardFooter({ ctx, item, pending, t }) {
  if (pending) {
    let pendingText
    if (pending === 'done') {
      pendingText = t('card.marking')
    } else {
      pendingText = t('card.cancelling')
    }

    return jsxs('div', {
      className: 'mt-2 flex items-center justify-between gap-2',
      style: { color: 'var(--ui-text-secondary)' },
      children: [
        jsx('span', { children: pendingText }),
        jsx(Button, { onClick: () => undoClose(item.id), size: 'xs', variant: 'outline', children: t('card.undo') })
      ]
    })
  }

  const closable = !item.readonly && item.stored_state !== 'done'
  let actions = null
  if (closable) {
    actions = jsxs('div', {
      className: 'ml-auto flex gap-1.5',
      children: [
        jsx(Button, {
          onClick: () => startClose(ctx, item, 'done'),
          size: 'xs',
          variant: 'secondary',
          children: t('card.done')
        }),
        jsx(Button, {
          onClick: () => startClose(ctx, item, 'cancelled'),
          size: 'xs',
          variant: 'ghost',
          children: t('card.cancel')
        })
      ]
    })
  } else if (item.readonly) {
    actions = jsx('span', {
      className: 'ml-auto text-[0.625rem]',
      style: { color: 'var(--ui-text-quaternary)' },
      children: t('card.readOnly')
    })
  }

  return jsxs('div', {
    className: 'mt-2 flex flex-wrap items-center justify-between gap-1.5',
    children: [
      jsx(Tip, {
        label: t('card.chatTip'),
        children: jsx(Button, {
          onClick: () => void chatAbout(ctx, item),
          size: 'xs',
          variant: 'outline',
          children: t('card.chat')
        })
      }),
      actions
    ]
  })
}

function Card({ ctx, item, pending, t }) {
  const needsYou = item.state === 'needs-you'
  let borderColor = 'var(--ui-stroke-secondary)'
  let boxShadow
  if (needsYou) {
    borderColor = tint('purple', 45)
    boxShadow = 'inset 3px 0 0 var(--ui-purple)'
  }

  let opacity = 1
  if (item.state === 'done' || pending) {
    opacity = 0.55
  }

  let areaBadge = null
  if (item.area) {
    areaBadge = jsx(AreaBadge, { area: item.area, color: item.area_color })
  }

  let idButton = null
  let footer = null
  if (item.id) {
    idButton = jsx(Tip, {
      label: t('card.copyId'),
      children: jsx('button', {
        className: 'ml-1.5 rounded px-1.5 font-mono text-[0.625rem] font-normal',
        onClick: () => void copyText(ctx, `#${item.id}`),
        style: { border: '1px solid var(--ui-stroke-secondary)', color: 'var(--ui-text-secondary)' },
        type: 'button',
        children: `#${item.id}`
      })
    })
    footer = jsx(CardFooter, { ctx, item, pending, t })
  }

  let liveLine = null
  if (item.live) {
    liveLine = jsx(LiveLine, { text: item.live })
  }

  let nextLine = null
  if (item.next) {
    nextLine = jsx('div', { className: 'mt-1', style: { color: 'var(--ui-text-secondary)' }, children: item.next })
  }

  let links = null
  if (item.links.length) {
    links = jsx('div', {
      className: 'mt-1.5 flex flex-wrap gap-x-3 gap-y-1',
      children: item.links.map((link, index) =>
        jsx(
          'a',
          {
            className: 'hover:underline',
            href: link.url,
            onClick: event => {
              event.preventDefault()
              openLink(ctx, link.url)
            },
            style: { color: 'var(--ui-accent)' },
            children: `${link.label} ↗`
          },
          `${index}:${link.url}`
        )
      )
    })
  }

  let details = null
  if (item.detail) {
    details = jsx(Details, { t, text: item.detail })
  }

  return jsx('div', {
    className: 'mb-2 rounded-md px-3 py-2.5',
    'data-task-card': item.id,
    style: {
      border: `1px solid ${borderColor}`,
      boxShadow,
      opacity
    },
    children: jsxs('div', {
      className: 'flex items-start gap-2',
      children: [
        areaBadge,
        jsxs('div', {
          className: 'min-w-0 flex-1',
          children: [
            jsxs('div', {
              className: 'font-medium leading-snug',
              style: { color: 'var(--ui-text-primary)' },
              children: [item.title, idButton]
            }),
            liveLine,
            nextLine,
            links,
            details,
            footer
          ]
        })
      ]
    })
  })
}

function Cards({ ctx, items, pending, t }) {
  if (!items.length) {
    return jsx('div', { className: 'px-0.5', style: { color: 'var(--ui-text-quaternary)' }, children: t('status.nothing') })
  }

  return items.map((item, index) =>
    jsx(Card, { ctx, item, pending: pending[item.id], t }, item.id || `${index}:${item.title}`)
  )
}

const SECTION_LABEL = 'mt-4 mb-2 text-[0.625rem] font-medium tracking-wider uppercase'

function Section({ ctx, items, label, pending, t }) {
  return jsxs('div', {
    children: [
      jsx('div', { className: SECTION_LABEL, style: { color: 'var(--ui-text-tertiary)' }, children: label }),
      jsx(Cards, { ctx, items, pending, t })
    ]
  })
}

// Checklist lines past the age limit, collapsed by default so the list isn't flooded.
function OlderSection({ ctx, items, pending, t }) {
  const [open, setOpen] = useState(false)

  if (!items.length) {
    return null
  }

  let chevron = 'chevron-right'
  let cards = null
  if (open) {
    chevron = 'chevron-down'
    cards = jsx(Cards, { ctx, items, pending, t })
  }

  return jsxs('div', {
    children: [
      jsxs('button', {
        className: cn(SECTION_LABEL, 'inline-flex items-center gap-1 hover:underline'),
        onClick: () => setOpen(!open),
        style: { color: 'var(--ui-text-tertiary)' },
        type: 'button',
        children: [jsx(Codicon, { name: chevron, size: 11 }), t('section.older', items.length)]
      }),
      cards
    ]
  })
}

function EmptyState({ t }) {
  return jsxs('div', {
    className: 'mt-4 px-0.5 leading-relaxed',
    style: { color: 'var(--ui-text-tertiary)' },
    children: [
      jsx('div', { children: t('status.empty') }),
      jsx('button', {
        className: 'mt-2 hover:underline',
        onClick: () => host.navigate(pluginSettingsHref(ID)),
        style: { color: 'var(--ui-accent)' },
        type: 'button',
        children: t('status.openSettings')
      })
    ]
  })
}

function SourceProblems({ sources, t }) {
  const failing = (sources || []).filter(source => !source.ok)

  if (!failing.length) {
    return null
  }

  return jsx('div', {
    className: 'mt-2 flex flex-col gap-0.5 text-[0.6875rem]',
    style: { color: 'var(--ui-text-tertiary)' },
    children: failing.map(source =>
      jsx('div', { 'data-source-error': source.id, children: t('status.sourceError', source.label, source.error) }, source.id)
    )
  })
}

function TaskPane({ ctx }) {
  const t = usePluginI18n(ID)
  const query = useItems(ctx)
  const pending = useValue($pending)
  const closed = useValue($closed)

  if (query.isPending) {
    return jsx('div', { className: 'p-3 text-xs', style: { color: 'var(--ui-text-tertiary)' }, children: t('status.loading') })
  }

  if (!query.data) {
    return jsx(ErrorState, {
      className: 'p-6',
      description: String(query.error?.message ?? query.error),
      title: t('status.unavailable'),
      children: jsx(Button, { onClick: () => void query.refetch(), size: 'sm', variant: 'outline', children: t('status.retry') })
    })
  }

  const items = query.data.items.filter(item => !closed[item.id])
  // A failed refetch keeps the last good list on screen, with the error above it.
  let refreshError = ''
  if (query.isError) {
    refreshError = String(query.error?.message ?? query.error)
  }

  const byState = state => items.filter(item => item.state === state)
  const open = byState('open')
  const sections = query.data.sections || []
  const known = new Set(sections.map(section => section.id))
  // Checklist groups in settings order; a group missing from the settings goes last.
  const groups = [
    ...sections,
    ...[...new Set(open.map(item => item.group))].filter(id => !known.has(id)).map(id => ({ id, label: id }))
  ]

  const updated = new Date(query.data.generated_at * 1000).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit'
  })

  let refreshLine = null
  if (refreshError) {
    refreshLine = jsx('div', {
      className: 'mt-2 rounded-md px-2 py-1.5 text-[0.6875rem]',
      style: { border: `1px solid ${tint('red', 45)}`, color: 'var(--ui-red)' },
      children: t('status.refreshFailed', refreshError)
    })
  }

  let summary
  let sectionList = []
  if (items.length) {
    summary = jsx('div', {
      className: 'mt-2 flex flex-wrap gap-1.5',
      children: [...STATE_SECTIONS, 'open'].map(state =>
        jsx(Badge, { variant: 'outline', children: t(`count.${state}`, byState(state).length) }, state)
      )
    })
    sectionList = [
      ...STATE_SECTIONS.map(state =>
        jsx(Section, { ctx, items: byState(state), label: t(`section.${state}`), pending, t }, state)
      ),
      ...groups.map(group =>
        jsx(
          Section,
          {
            ctx,
            items: open.filter(item => item.group === group.id && !item.older),
            label: group.label,
            pending,
            t
          },
          `group:${group.id}`
        )
      ),
      jsx(OlderSection, { ctx, items: open.filter(item => item.older), pending, t }, 'older')
    ]
  } else {
    summary = jsx(EmptyState, { t })
  }

  return jsx(ScrollArea, {
    className: 'h-full',
    children: jsxs('div', {
      className: 'p-3 pb-6 text-xs',
      children: [
        jsxs('div', {
          className: 'flex items-baseline justify-between',
          children: [
            jsx('div', { className: 'text-sm font-semibold', children: t('pane.title') }),
            jsx('div', {
              className: 'text-[0.6875rem]',
              style: { color: 'var(--ui-text-tertiary)' },
              children: t('status.updated', updated)
            })
          ]
        }),
        refreshLine,
        jsx(SourceProblems, { sources: query.data.sources, t }),
        summary,
        ...sectionList
      ]
    })
  })
}

function NeedsYouChip({ ctx }) {
  const t = usePluginI18n(ID)
  const { data } = useItems(ctx)
  let count = 0
  if (data) {
    count = data.items.filter(item => item.state === 'needs-you').length
  }

  if (!count) {
    return null
  }

  return jsx(Tip, {
    label: t('chip.tip'),
    children: jsx('button', {
      className: cn(
        'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] transition-colors',
        'text-(--ui-text-tertiary) hover:text-(--ui-text-secondary)'
      ),
      onClick: () => {
        haptic('tap')
        showPane()
      },
      type: 'button',
      children: t('chip.label', count)
    })
  })
}

export default {
  id: ID,
  name: 'Task List',
  register(ctx) {
    ctx.i18n.register(MESSAGES)
    translate = ctx.i18n.t
    ctx.onDispose(dropPendingCloses)
    // The tool and the pane's own closes broadcast this, so the list refreshes at once.
    ctx.onEvent(`plugin.${ID}.changed`, refresh)
    ctx.onEvent(`plugin.${ID}.settings.changed`, refresh)
    ctx.registerMany([
      {
        id: 'list',
        area: PANES_AREA,
        title: ctx.i18n.t('pane.title'),
        // No close button: closing a plugin's only pane turns the plugin off.
        data: { placement: 'right', width: '360px', hideOnly: true },
        render: () => jsx(TaskPane, { ctx })
      },
      {
        id: 'show',
        area: PALETTE_AREA,
        data: {
          id: `${ID}.show`,
          label: ctx.i18n.t('palette.show'),
          keywords: ['task list', 'tasks', 'status', 'needs you'],
          run: showPane
        }
      },
      {
        id: 'needs-you',
        area: STATUSBAR_AREAS.right,
        order: 125,
        render: () => jsx(NeedsYouChip, { ctx })
      }
    ])
  }
}
