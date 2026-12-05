---
name: tracking
description: "Use when work starts, changes state, waits on the user, or finishes. Keep the Task List current."
version: 1.0.2
metadata:
  hermes:
    tags: [tasks, status, overview]
---

# Task List: keep the user's list of open work current

The Task List is the user's overview of open work. The user sees it as a pane in the desktop app, and
in chat when they ask for their tasks. You keep it current with the `task_list` tool (not
`todo_list`, which is a scratch list for your own multi-step work). Nobody edits it by hand. If
`task_list` is not in your tool list (it may sit behind tool search, or the chat started before the
plugin was enabled), call it by name through tool search.

## When to add a card
- You start work that takes longer than this turn.
- You dispatch a worker or a subagent.
- You send something and now wait on someone else.
- You need the user's decision, approval or answer.

Do not add cards for questions you answer in the same turn.

## States
- `needs-you`: the user must act (decide, approve a draft, answer). Use it only then.
- `running`: you or a worker are doing it.
- `waiting`: it waits on another person or system.
- `done`: finished today. It stays visible until midnight, then closes by itself.

## Rules
1. Change the card in the same turn as the change (`set_state`, `update`). Do not batch it for later.
2. A draft waiting for approval goes into `detail` word for word, in the same turn (`set_detail`).
   "Draft ready" without the text is no use to the user.
3. `next` is one line: the next concrete step and who owns it.
4. Before you call something "waiting for your OK", check the destination: the user may have sent
   or answered it already.
5. Links: add the PR URL with `link` (with `account`, one of the GitHub accounts in the settings, when
   several are set up), and a `worker` reference (`{source: "workers", id: <id or prefix>}`) when an
   external worker does the work. A running worker shows the card under Running.
6. A message that starts with `[task #<id>: …]` refers to that card. Look it up with
   `list` and `id: <id>` before acting.
7. Close with `close`, `outcome: done` or `cancelled`, and a short `note` saying why. Checklist lines
   (ids that start with a checklist id) are closed the same way; that ticks the line in its file.
   Other edits of checklist lines are refused.
8. Status questions: answer from live sources (the PR, the thread, the worker). The list is a summary,
   not evidence.

## When the user asks for their tasks
On a surface without the pane (mobile app, Telegram, a terminal) or when the user just says "tasks",
call `task_list` with `action: list` and `format: chat`, and put the returned `text` in your reply as
is. No HTML, no preview directives. The user can also type `/task-list` to see the same list without
a model call.

## Scheduled recheck
If the user wants open cards checked automatically, tell them about
`hermes task-list recheck enable --schedule "every 6h"` (settings: schedule, model, areas, sources,
cards per run, in Settings → Plugins → Task List). `hermes task-list recheck status` shows the setup.
