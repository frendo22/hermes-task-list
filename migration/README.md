# Migrating from a hand-maintained status list

For setups that kept a status list in an `items.json` file that the agent edited by hand (the format
the `status-panel` scripts used) and a skill telling the agent how to edit it.

## Steps

1. Install and enable the plugin on the gateway machine, but do not restart the gateway yet.
2. Write the settings (Settings → Plugins → Task List, or `hermes plugins config task-list`): areas and
   their colours, GitHub accounts, checklist files, the worker command.
3. Dry run the import with the Python that runs Hermes and check the list:

   ```bash
   HERMES_HOME=<profile home> <hermes python> migration/import_items_json.py --items <path to items.json>
   ```

   It only reads `items.json` and creates nothing. Then run it again with `--apply`. Cards that already
   exist are skipped, so running it twice is safe.

   | items.json | Task List card |
   |---|---|
   | `id`, `title`, `area`, `next`, `detail`, `links` | same fields |
   | `state` `waiting-you` / `waiting-others` | `needs-you` / `waiting` |
   | `paseo: <prefix>` | `worker: {source: workers, id: <prefix>}` |
   | `pr: owner/repo#N` and `gh_user` | link `https://github.com/owner/repo/pull/N` with `account` |
   | `closed: "<outcome> via Task List <date>"` | closed card (history) with that outcome, note and date |

4. Replace the agent's old status skill with `status-panel-SKILL.md` from this folder (add your own
   rules to it), so the agent stops editing `items.json` and uses the `task_list` tool.
5. Restart the gateway. Check: the pane loads with the same cards, a card the agent adds shows up, Mark
   as done works on an agent card and on a checklist line.
6. Keep the old `items.json` as a read-only backup for a while, then delete it.
