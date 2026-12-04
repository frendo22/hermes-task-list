---
name: status-panel
description: "Use when work changes state. The Task List plugin keeps the overview; follow task-list:tracking."
version: 2.0.0
metadata:
  hermes:
    tags: [status, overview, tasks]
---

# Status overview: now the Task List plugin

The user's overview of open work is the **Task List** (plugin `task-list`). Follow the bundled skill
`task-list:tracking` for when and how to change cards. This skill only records what changed and the
user's own rules.

## What changed
- Cards live in the plugin's database. Change them only with the `task_list` tool (`add`, `update`,
  `set_state`, `set_detail`, `link`, `close`, `list`). The old `items.json` is retired: do not edit or
  recreate it.
- State names: `needs-you` (was `waiting-you`), `running`, `waiting` (was `waiting-others`), `done`.
- A worker thread is linked with `link` and `worker: {source: "workers", id: <thread id prefix>}`
  (was the `paseo` field). A PR is linked with `link` and its URL, plus `account` for the GitHub login
  (was `pr` + `gh_user`).
- Checklist lines (ids `<checklist id>-<8 hex>`) are closed with `task_list` `close`; that ticks the
  line in its file.
- When the user asks for their tasks outside the desktop pane, reply with `task_list` `list`
  `format: chat` as is. `/task-list` shows the same list without a model call.

## The user's own rules
<!-- Add rules specific to this setup here: which work never gets a card, what each checklist means,
     who owns which area. -->
