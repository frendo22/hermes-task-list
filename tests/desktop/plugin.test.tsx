/**
 * Render tests for desktop/plugin.js against the desktop app's real SDK. They run inside the app's
 * vitest setup (a Hermes source checkout with apps/desktop dependencies installed):
 *   T=<hermes-agent>/apps/desktop/src/plugins/__task_list_tmp; mkdir -p $T
 *   cp desktop/plugin.js tests/desktop/plugin.test.tsx tests/desktop/items.json $T/
 *   (cd <hermes-agent>/apps/desktop && ./node_modules/.bin/vitest run --project ui src/plugins/__task_list_tmp/)
 *   rm -r $T
 */
import { QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { host, queryClient } from '@hermes/plugin-sdk'
import { createPluginI18n } from '@/i18n'

import data from './items.json'
import plugin, { MESSAGES } from './plugin.js'

function setup(response: any = data) {
  const contributions: any[] = []
  const events: Record<string, () => void> = {}
  const ctx: any = {
    registerMany: (cs: any[]) => {
      contributions.push(...cs)

      return () => {}
    },
    onDispose: vi.fn(),
    onEvent: vi.fn((type: string, listener: () => void) => {
      events[type] = listener

      return () => {}
    }),
    i18n: createPluginI18n('task-list', dispose => dispose),
    rest: vi.fn(async (path: string) => (path === '/items' ? response : { ok: true })),
    os: { writeClipboard: vi.fn(async () => true), openExternal: vi.fn(async () => true) }
  }
  plugin.register(ctx)
  const wrap = (node: any) => render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>)

  return { contributions, ctx, events, wrap }
}

const pane = (contributions: any[]) => contributions.find(c => c.id === 'list')
const cardOf = (id: string) => document.querySelector(`[data-task-card="${id}"]`) as HTMLElement

function flatKeys(tree: any, prefix = ''): string[] {
  return Object.entries(tree).flatMap(([key, value]) =>
    value && typeof value === 'object' ? flatKeys(value, `${prefix}${key}.`) : [`${prefix}${key}`]
  )
}

describe('task-list plugin', () => {
  afterEach(() => {
    queryClient.clear()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('registers a pane without a close button, the palette command and the chip', () => {
    const { contributions, ctx } = setup()
    expect(plugin.id).toBe('task-list')
    expect(contributions.map(c => [c.id, c.area])).toEqual([
      ['list', 'panes'],
      ['show', 'palette'],
      ['needs-you', 'statusBar.right']
    ])
    expect(pane(contributions).title).toBe('Task List')
    expect(pane(contributions).data).toMatchObject({ placement: 'right', hideOnly: true })
    expect(contributions[1].data.label).toBe('Show task list')
    expect(ctx.onDispose).toHaveBeenCalled()
    expect(ctx.onEvent.mock.calls.map((c: any[]) => c[0])).toEqual([
      'plugin.task-list.changed',
      'plugin.task-list.settings.changed'
    ])
  })

  it('shows state sections, then checklist sections in settings order, then a collapsed Older', async () => {
    const { contributions, wrap } = setup()
    wrap(pane(contributions).render())
    await screen.findByText('Approve the reply to the vendor')
    const labels = Array.from(document.querySelectorAll('.uppercase')).map(e => e.textContent)
    expect(labels).toEqual(['Needs you', 'Running', 'Waiting on others', 'Done today', 'Inbox', 'Home', 'Older (1)'])
    expect(screen.queryByText('Old question about invoices')).toBeNull()
    fireEvent.click(screen.getByText('Older (1)'))
    expect(screen.getByText('Old question about invoices')).toBeTruthy()
    expect(screen.getByText('1 need you')).toBeTruthy()
    expect(screen.getByText('3 open items')).toBeTruthy()
  })

  it('shows effective state, live colours and the source problem line', async () => {
    const { contributions, wrap } = setup()
    wrap(pane(contributions).render())
    await screen.findByText('Fix the login bug')
    expect(screen.getByText('CI failed').getAttribute('style')).toContain('var(--ui-red)')
    expect(screen.getByText('PR merged').getAttribute('style')).toContain('var(--ui-green)')
    expect(screen.getByText('GitHub: gh is not signed in for account octo-work')).toBeTruthy()
    // Running because its worker runs, though stored as waiting: it can still be closed.
    expect(within(cardOf('fix-login')).getByText('Mark as done')).toBeTruthy()
    // Done through a merged PR but not stored as done: it can be closed.
    expect(within(cardOf('ship-release')).getByText('Mark as done')).toBeTruthy()
  })

  it('gives source cards no close buttons', async () => {
    const { contributions, wrap } = setup()
    wrap(pane(contributions).render())
    await screen.findByText('Refactor the importer')
    const card = cardOf('worker-abc123')
    expect(within(card).queryByText('Mark as done')).toBeNull()
    expect(within(card).getByText('Chat about this')).toBeTruthy()
    expect(within(card).getByText('From a source; it leaves the list when the work stops')).toBeTruthy()
  })

  it('shows an empty state that opens the settings page', async () => {
    const navigate = vi.spyOn(host, 'navigate').mockImplementation(() => {})
    const { contributions, wrap } = setup({ ...data, items: [], sources: [] })
    wrap(pane(contributions).render())
    await screen.findByText(/No tasks yet/)
    fireEvent.click(screen.getByText('Open Task List settings'))
    expect(navigate).toHaveBeenCalledTimes(1)
    expect(String(navigate.mock.calls[0][0])).toContain('task-list')
  })

  it('closes after the undo window, and Undo cancels', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const { contributions, ctx, wrap } = setup()
    wrap(pane(contributions).render())
    await screen.findByText('Book the dentist')
    fireEvent.click(within(cardOf('book-dentist')).getByText('Mark as done'))
    expect(within(cardOf('book-dentist')).getByText('Marking as done…')).toBeTruthy()
    await act(async () => {
      vi.advanceTimersByTime(5_100)
    })
    await waitFor(() =>
      expect(ctx.rest).toHaveBeenCalledWith('/items/book-dentist/close', expect.objectContaining({ method: 'POST', body: { outcome: 'done' } }))
    )

    fireEvent.click(within(cardOf('inbox-1a2b3c4d')).getByText('Cancel'))
    fireEvent.click(within(cardOf('inbox-1a2b3c4d')).getByText('Undo'))
    await act(async () => {
      vi.advanceTimersByTime(5_100)
    })
    expect(ctx.rest.mock.calls.filter((c: any[]) => String(c[0]).includes('inbox-1a2b3c4d'))).toEqual([])
  })

  it('prefills the chat with a card reference and never sends', async () => {
    const setDraft = vi.fn(async () => true)
    const submit = vi.fn()
    vi.spyOn(host, 'composer', 'get').mockReturnValue({
      getDraft: vi.fn(async () => ''),
      setDraft,
      insertText: vi.fn(async () => true),
      focus: vi.fn(),
      submit
    } as any)
    const { contributions, wrap } = setup()
    wrap(pane(contributions).render())
    await screen.findByText('Approve the reply to the vendor')
    fireEvent.click(within(cardOf('approve-reply')).getByText('Chat about this'))
    await waitFor(() => expect(setDraft).toHaveBeenCalledWith(null, '[task #approve-reply: Approve the reply to the vendor] '))
    expect(submit).not.toHaveBeenCalled()
  })

  it('refreshes when the tool reports a change', async () => {
    const { contributions, ctx, events, wrap } = setup()
    wrap(pane(contributions).render())
    await screen.findByText('Approve the reply to the vendor')
    const before = ctx.rest.mock.calls.length
    await act(async () => {
      events['plugin.task-list.changed']()
    })
    await waitFor(() => expect(ctx.rest.mock.calls.length).toBeGreaterThan(before))
  })

  it('chip counts needs-you cards and reveals the pane', async () => {
    const reveal = vi.spyOn(host, 'revealPane').mockImplementation(() => {})
    const { contributions, wrap } = setup()
    wrap(contributions[2].render())
    fireEvent.click(await screen.findByText('👤 1 need you'))
    expect(reveal).toHaveBeenCalledWith('task-list:list')
    contributions[1].data.run()
    expect(reveal).toHaveBeenCalledTimes(2)
  })

  it('renders no raw message keys', async () => {
    const { contributions, wrap } = setup()
    const { container } = wrap(pane(contributions).render())
    await screen.findByText('Approve the reply to the vendor')
    fireEvent.click(screen.getByText('Older (1)'))
    fireEvent.click(within(cardOf('approve-reply')).getByText('Details'))
    const text = container.textContent || ''
    for (const key of flatKeys(MESSAGES.en)) {
      expect(text).not.toContain(key)
    }
  })
})
