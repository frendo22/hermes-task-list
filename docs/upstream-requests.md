# Upstream requests

Requests for Hermes Agent that this plugin would use. Not filed yet.

## Background processes visible to plugins

**Problem.** A plugin cannot see the background processes an agent starts (the terminal tool's
background mode, long builds, watchers). Task List wants to show them under Running, the same way it
shows subagents, so the user sees all running work in one place. For subagents the public
`subagent_start` / `subagent_stop` hooks are enough. For background processes there is no hook and no
public read API; the only list is the in-process registry, which is private (importing it makes
`hermes plugins validate` warn) and empty in a different process, such as a dashboard backend or a plugin
host.

**Request.** Either of:

1. Lifecycle hooks `process_start` and `process_exit`, fired where background processes are registered
   and reaped, with: `process_id`, `session_id` (owner), `command` (already redacted the way tool output
   is), `cwd`, `started_at`, and for exit `exit_code` and `duration_ms`. Plugins that need a list across
   processes can store it themselves, as Task List does for subagents.
2. Or a read-only public function, for example `list_background_processes(session_id=None)`, returning
   the same fields for processes that are still running, that works from any process of the profile
   (dashboard backends included).

The hooks (option 1) fit the existing hook model and cover the cross-process case. Either way, the
plugin would show each running process as a read-only card ("Process: <command first 80 chars>") and
drop it on exit.

**Workaround in Task List 1.0.** None: there is no process source. Agents can still add a card for a
long-running job with the `task_list` tool.
