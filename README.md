# hermes-task-list

A Hermes plugin that gives you a **Task List**: a desktop pane of your open work that your agent keeps
current with a `task_list` tool. Optional sources add live facts: GitHub PR and CI state, running
subagents, markdown checklists, and an external worker command. On surfaces without the pane (mobile
app, Telegram, a terminal) ask the agent for your tasks, or type `/task-list`.

## What it does

- **Agent tool `task_list`** with actions `add`, `update`, `set_state`, `set_detail`, `link`, `close`
  and `list`. The bundled skill `task-list:tracking` tells the agent when to use it: add a card when
  work starts, change it in the same turn as the change, put drafts waiting for approval in `detail`
  word for word, keep `next` to one line, close it when done.
- **States:** `needs-you` (you must act), `running`, `waiting` (on someone else), `done` (shown until
  midnight, then closed). The older names `waiting-you` and `waiting-others` are still accepted in 1.x.
- **Pane** on the right side of the desktop app: sections Needs you / Running / Waiting on others /
  Done today, then one section per checklist and a collapsed Older section. Area badges, live PR/CI
  line, `#id` copy pill, Details, links, **Chat about this** (puts `[task #<id>: <title>]` in the chat
  input; nothing is sent), **Mark as done** / **Cancel** with 5 seconds to undo. ⌘K "Show task list"
  and a status-bar chip "N need you". It refreshes when the agent changes a card, and every 60 seconds.
- **Chat list:** `task_list` `list` with `format: "chat"` returns a short markdown list grouped Needs
  you / Running / Waiting on others. `/task-list` prints the same list without a model call.
- **Sources** (each optional, table below) never change what the agent stored. They change what the
  pane shows: a merged PR shows the card under Done today, and a running worker or subagent shows it
  under Running.
- **Scheduled recheck** (optional): a cron job checks open cards against their links and closes or
  updates the finished ones.

| Source | What it adds |
|---|---|
| GitHub PR/CI | For cards that link a PR: `PR open · CI green · 3f2a1b0`. Uses the `gh` CLI (one login per card link if you have several), or a token when `gh` is not installed. |
| Subagents | Running subagents as read-only cards under Running, from the `subagent_start` / `subagent_stop` hooks. |
| Checklists | Every `- [ ]` line of the markdown files you list is a card. Mark as done ticks the line. |
| External workers | A command you configure prints running workers as JSON; cards linked to a worker show its status. |

Background processes started by the agent are not a source yet: Hermes has no public way for a plugin
to see them (see `docs/upstream-requests.md`).

## Install

On the machine that runs the Hermes gateway:

```bash
hermes plugins install frendo22/hermes-task-list
hermes plugins enable task-list
```

Then restart the gateway (the tool, the hooks and the pane's backend routes load at startup). Requires
Hermes Agent 0.23.6 or later. In the desktop app, turn Task List on in **Capabilities → Plugins**
(package halves are opt-in) and open the pane with ⌘K "Show task list".

Chats started after the plugin is enabled (and the gateway has reloaded its plugins, which `hermes
plugins enable` asks for) list the `task_list` tool. A chat that was already open does not list it,
not even after a restart, but the agent can still call it by name through tool search; start a new
chat to have it listed. The tool's toolset is on for every platform, cron included; no
`hermes tools enable` step is needed.

### Desktop app connected to a gateway on another machine

The desktop app loads plugin panes only from its own disk, not from the remote gateway:

1. Install the package on the machine that runs the desktop app too (Capabilities → Plugins → Install
   from Git, or `hermes plugins install frendo22/hermes-task-list` there). The app copies `desktop/`
   into its `desktop-plugins/task-list/`.
2. Without that local copy, the Plugins card shows Desktop "unavailable (remote backend)".
3. Turn Task List on in Capabilities → Plugins on each machine.
4. Search for "Task" in the plugin list: once both halves are paired the card is named "Task List",
   and the search does not match the folder name.
5. Do not keep a second standalone copy with the same id in `desktop-plugins/` (duplicate id error).
   The web version of the app (the gateway's Webapp) also loads panes from the shared
   `desktop-plugins/` folder of the Hermes root, where the first copy of an id wins: replace an older
   copy there when you upgrade.
6. The data always comes from the gateway machine. After updating the plugin there, update the local
   copy too.

### Showing and hiding the pane

The pane has no × button, because closing a plugin's only pane turns the whole plugin off. Hide it
from the tab menu of its zone (or the ⌘K toggle the app adds), show it again with ⌘K "Show task list"
or the chip, and turn the plugin off in Capabilities → Plugins.

## Settings

Settings → Plugins → Task List in the desktop app, or `hermes plugins config task-list` in a
terminal. They are stored per profile under `plugins.entries.task-list.settings` in `config.yaml`;
the GitHub token is stored in `.env`.

| Key | Default | Meaning |
|---|---|---|
| `areas` | `[]` | `[{name, color}]`; colour one of blue, cyan, green, orange, purple, red, yellow. Areas are free text; this only sets badge colours. |
| `older_days` | 14 | Checklist lines older than this go to Older. |
| `refresh_seconds` | 60 | Pane refresh and GitHub/worker cache (minimum 10). |
| `history_days` | 90 | How long closed cards and their history are kept. |
| `github_enabled` | true | GitHub PR/CI source. |
| `github_accounts` | `[]` | `gh` logins; the first one reads PR links that name no `account`. A link's `account` must be in this list. |
| `github_token` | – | Secret (`TASK_LIST_GITHUB_TOKEN`), used only when `gh` is not installed. |
| `subagents_enabled` | true | Subagent hooks and cards. |
| `checklists` | `[]` | Checklist files, see below. |
| `workers` | `{enabled: false}` | External worker command, see below. |
| `recheck_enabled` | false | Lets the recheck job run. |
| `recheck_schedule` | `every 6h` | Cron expression or interval. |
| `recheck_model`, `recheck_provider` | profile default | Model for the recheck run. |
| `recheck_deliver` | `local` | Where the recheck reply goes (`local`, `origin`, `bot-chat`, `telegram`, ...). |
| `recheck_sources` | `["cards"]` | `cards` (agent cards with links) and checklist ids. |
| `recheck_areas` | `[]` | Only these areas; empty means all. |
| `recheck_max_cards` | 10 | Cards per run; the ones unchanged longest go first. |

### Checklists

```yaml
checklists:
  - {id: inbox, label: Inbox, path: ~/notes/inbox.md, columns: "date,area,text"}
  - {id: home, label: Home, path: ~/notes/home.md, area: Home, ignore_fields: ["(?i)waiting", "(?i)reminder.*"]}
```

Each unticked `- [ ]` line is a card with id `<checklist id>-<8 hex>`, made from the task text, so
editing the notes of a line keeps its id. Fields are split on ` | `.

- With `columns` (any order of `date`, `area`, `text`) the first fields are read by position:
  `- [ ] 2026-12-01 | Work | Answer the pricing question | https://… | asked twice`.
- Without `columns`, a leading `YYYY-MM-DD` or `nudge YYYY-MM-DD` field sets the date, fields that fully
  match an `ignore_fields` pattern are never the title, the first other non-URL field is the title, and
  the rest is shown as the next step. A future date shows as "nudge <date>".
- URLs become links (up to 3). A line that links the same thing as an agent card is not shown twice.
- Mark as done turns `[ ]` into `[x]` and appends ` | done via Task List <date>`; no other byte of the
  file changes. Only regular `.md` files up to 1 MB are read.

### External workers

```yaml
workers:
  enabled: true
  command: ["my-worker-tool", "ls", "--json"]   # argv list, never a shell string
  id_field: id
  status_field: status
  name_field: name
  running_values: [running]
  area_separator: "|"     # "Work | Fix the bug" gives the card area Work
  show_unlinked: true     # running workers no card links show as read-only cards
```

The command must print a JSON list of objects (or an object with the list under `workers`, `items`,
`data` or `agents`). Cards link a worker with `task_list` `link` and `worker: {source: "workers", id: <id or prefix>}`.

## Scheduled recheck

```bash
hermes task-list recheck enable --schedule "every 6h" [--model <model>] [--provider <provider>] [--deliver bot-chat]
hermes task-list recheck status
hermes task-list recheck disable
```

`enable` saves the flags to the settings, writes a small launcher to
`<HERMES_HOME>/scripts/task_list_recheck_gate.py` (cron runs scripts only from that folder), and
creates the cron job `task-list-recheck` with the bundled skill `task-list:recheck`. Run it again after
changing the schedule, model, provider or delivery target. Before each run the gate script picks the
cards to check (sources, areas, cards per run are read from the settings every time) and skips the
model run when there is nothing to check or `recheck_enabled` is off. The agent then checks each card's
links with its own tools and closes or updates it. The gate does not remember earlier runs: while any
open card has a link, every scheduled run wakes the model (checking at most `recheck_max_cards`
cards), so pick the schedule with that in mind.

## Data and storage

One SQLite database per profile, `<HERMES_HOME>/plugin-data/task-list/tasks.db` (cards, history,
seen subagent runs). Writes are transactions, so the tool, the pane, the hooks and cron can write at the
same time. The agent changes cards through the tool; the pane only closes them. Closed cards are kept
for `history_days`.

## What it touches

- **Files read:** its database and the checklist files you list.
- **Files written:** its database; on Mark as done, the one checklist line; `recheck enable` writes
  `<HERMES_HOME>/scripts/task_list_recheck_gate.py` (removed by `recheck disable`).
- **Shell commands** (argv lists, no shell, 20 s timeout, output over 2 MB is rejected): `gh auth token --user <login>`
  and `gh pr view` when the GitHub source is on and a card links a PR; the worker command you
  configure; `hermes cron list/create/remove` from `hermes task-list recheck`. Card values that reach a
  command line (PR owner/repo/number, login) are checked against strict patterns first.
- **Network:** only GitHub (through `gh`, or `api.github.com` with your token), only for cards that link
  a PR. No telemetry.
- **Credentials:** `gh` uses its own stored logins; the plugin reads the token of the login a card names
  (only logins listed in `github_accounts`) with `gh auth token` and passes it only to that one `gh`
  child process. `gh` children get only the variables `gh` needs (`PATH`, `HOME`, user and temp dirs,
  XDG, D-Bus and `DISPLAY` for the keyring, `GH_CONFIG_DIR`, `GH_TOKEN`/`GITHUB_TOKEN`, proxy, CA and locale),
  not the rest of Hermes's environment. In token mode it reads
  `TASK_LIST_GITHUB_TOKEN` through Hermes's secret scope and sends it only to `https://api.github.com`;
  a redirect to any other address is refused. Tokens are never stored, logged or shown.
- **Hooks:** `subagent_start`, `subagent_stop` (record runs; never block or raise).
- **Untrusted text:** checklist lines, PR data and worker names are shown as plain text; links open only
  if they are `http(s)`. The recheck prompt marks card text as data, leaves out `detail` and cuts
  titles to 200 characters.

## Upgrading

The pane's backend (`dashboard/plugin_api.py`) is imported once per gateway run, so restart the gateway
after updating the plugin. Update the desktop app's local copy too if the gateway runs elsewhere.

## Tests

Python tests use Hermes's own interpreter (for FastAPI) and a temporary `HERMES_HOME`:

```bash
hermes --run-module unittest discover -s tests -t tests
hermes plugins validate .
```

Pane tests run inside the desktop app's vitest setup; see the header of `tests/desktop/plugin.test.tsx`.

## Changes

### 1.0.2

- `gh` runs with a minimal environment (what `gh` needs for its config, keyring, proxy and locale)
  instead of all of Hermes's environment.
- A PR link's `account` must be listed in `github_accounts`; other logins are refused with a
  message in the pane.

### 1.0.1

- Token mode (no `gh` CLI): requests to the GitHub API follow redirects only to
  `https://api.github.com`, so `TASK_LIST_GITHUB_TOKEN` is never sent to another host.

### 1.0.0

- First public version: `task_list` tool, per-profile SQLite store, sources (GitHub PR/CI, subagents,
  checklists, external workers), pane settings in Settings → Plugins, chat list and `/task-list`,
  optional scheduled recheck, translatable pane strings, pane without a close button.

## License

MIT
