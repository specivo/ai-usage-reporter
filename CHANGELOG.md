# Changelog

Release notes of `specivo-ai-usage-reporter`. Install a release with
`uv tool install git+https://github.com/specivo/ai-usage-reporter@vX.Y.Z` (or `pipx install`).

## 0.10.2

Work activity the server refuses as too old is settled, not sent again.

- A work-activity record the server answers with `expired` (older than its agent activity
  retention) is now marked as sent and counted as a warning in the push summary, instead of
  being retried on every push.

## 0.10.1

Records are kept when the server refuses the API key.

- On `401` or `403` (for example `on_behalf_of_inactive`, when the person an agent works for is
  deactivated or locked, or `invalid_api_key`), the records of the push stay in the retry queue as
  pending with the server's error code, instead of being lost once the tool deletes its logs. The
  first push after the key works again sends each of them once. The push stops at the first
  refusal, with no retry in the run, exits with status 2 and says what to do; it never prints the
  key. `ai-usage status` lists the waiting records with the code.
- `push` and `status` warn when the retry queue holds more than 5,000 records.
- Work activity is not queued: it is built again from the tool's logs, as before.

## 0.10.0

Thread time, parent and usage on work activity, and pushes that open no agent session.

- Every request to Specivo carries `X-Agent-Background: 1`, so the reporter's pushes no longer
  open agent sessions.
- Work activity records gain three optional fields, sent only to a server that lists them
  (Specivo 0.16.0 and later): the thread's `active_seconds` (each usage record's seconds shared
  out among its threads, so a group's threads add up to its usage records exactly), its `models`
  (requests and tokens by model, at most 20, sorted, never above the usage records), and for a
  subagent started by another subagent its `parent_thread` (that subagent's thread hash). Claude
  Code finds the parent from the `Agent`/`Task` result that names the subagent, else from the
  subagent's `.meta.json`; Codex from `parent_thread_id`. Nothing else new leaves the machine.
- A server that lists none of them gets exactly the records it got before. When a server starts
  listing them, the next push sends the records again with them. `show-payload` and
  `push --dry-run` leave out the fields the server did not list at the last push; `doctor` shows
  which it lists.
- A record the server refuses for its `models` is sent again at once without them (warning
  `models_dropped`).

## 0.9.0

Work activity levels `names` and `commits`, for the repositories you opt in.

- **`names`** adds, per work activity record: MCP server names (runs and seconds), command names
  (runs and failures), edited files by repository-relative path (edits, lines added and removed;
  at most 200), the number of edited files not named (`files_outside`), and a subagent's type.
  A command name is the program's base name only when it is on a built-in list of common
  developer tools or in `[activity] extra_commands`, else `other`; `git` adds a known verb
  (`git commit`). Arguments, option values, environment assignments and script paths are never
  sent. A path is named only when it lies inside the working directory's own repository (not in
  a nested repository or an excluded directory), has no `..`, `:`, backslash or control
  character, and no secret-looking name (`.env*`, `*.pem`, `*.key`, `id_*`, `*secret*` and the
  like); every other edited file is only counted.
- **`commits`** adds the commits you made in the session's time (main thread record): SHA, local
  branch, commit time and the first line of the message (cleaned, at most 200 characters; a
  subject or branch that looks like a credential is left out).
- Set per repository pattern in `[activity.repos]` or globally in `[activity] level`; a session
  whose repository is unknown never gets more than `counts`, a group spanning several
  repositories takes the lowest level, and the level follows the repository the session is in
  when it moves. Both levels need git. A `counts` record is unchanged.
- Names are kept in the local parse cache only for sessions of repositories granted them; changing
  the levels, `extra_commands` or `exclude_paths` parses the logs again and drops the old parses.
- A server that takes fewer levels gets each record at the highest one it takes; `show-payload`
  and `push --dry-run` show the records lowered the same way.
- `ai-usage doctor` prints each repository pattern's level, warns about a pattern that grants more
  than the global level, and counts the records per level.

## 0.8.0

A local view of the measured time, and active time for OpenCode and Gemini CLI.

- **`ai-usage time`** prints the measured agent time from your logs per issue, or with `--by` per
  UTC day, session or tool, without sending anything or asking the server. Each row shows the
  wall clock (the union of the agents' active intervals), the agent time (their sum), the sessions
  and the records that are not measured; the total's wall clock is the union of everything.
  `--since` (default: the last 7 days), `--until`, `--source` and `--json` (seconds). It collects
  as a push does and reads the records a push would send, so the numbers are the ones Specivo
  gets; with `active_time = false` it still measures and says the values would not be sent.
- **Active time** (OpenCode): OpenCode 2 databases are measured like Claude Code and Codex, main
  session and child sessions. Prompts, idle rows (turn ends), each message's start, streaming
  and end, and each tool call from the moment it began to run are read; `question` counts nothing,
  `subagent` waits for its child, and a refused call counts only through the 10 minute rule.
  OpenCode 1 tables and the older JSON files are not measured.
- **Active time** (Gemini CLI, coarse): the recordings have times for prompts, answers and thought
  summaries but not for tool calls or turn ends, so only the 10 minute rule applies; a tool that
  runs longer than 10 minutes counts nothing.
- Hermes stays unmeasured: it keeps running token totals rather than a row per request, so time
  could not land on the request its tokens belong to (see the adapter's notes).
- After upgrading, the next push reads every OpenCode database and Gemini CLI recording again
  (parser versions changed); their records gain the active time fields, tokens are unchanged.

## 0.7.0

Work activity summaries: what the agent did on your machine, as counts and durations.

- **Work activity** (Claude Code and Codex): per session, thread (main or subagent), UTC day and
  issue segment, the reporter summarises the agent's tool runs by category (`read`, `search`,
  `edit`, `shell`, `test`, `git`, `web`, `subagent`, `mcp`, `other`) with their seconds, the
  files changed, lines added and removed, test runs and failures, subagents started, and a
  category-labelled timeline. It comes from the same pass over the transcript as active time, so a
  run lands on the same day and issue as the request that owns it. Shell commands are classified
  (test, git or shell) in memory and dropped.
- Sent as `specivo.agent-activity.v1` records (contract vendored) to their own endpoint, after the
  usage and with the same API key, anchored to the usage record of their group. **Nothing is sent
  unless the server answers the activity endpoint** (Specivo 0.16.0 or later); a server without it
  gets none and the usage push is unaffected.
- **Privacy levels**: `[activity] level` is `counts` by default (counts, durations and times only,
  never a name, command, path or content), or `off` (nothing). `[activity.repos]` sets a level per
  repository pattern, the first match winning. A session whose repository is unknown gets the
  lowest of the global level, `counts` and every pattern's level. `names` and `commits` are
  accepted but send `counts` for now.
- `show-payload` and `push --dry-run` print the activity records a push would send after the usage
  batch, in their own envelope (standard output now holds two JSON documents when there is
  activity); `doctor` shows the levels, the records per source and whether the server takes
  activity. Records waiting for their usage record, or refused with `usage_not_found` or
  `internal_error`, are sent again on the next push.
- After upgrading, the next push reads every Claude Code transcript and Codex rollout again
  (parser versions changed); usage records are unchanged, so nothing is resent for them.

## 0.6.0

Active time for Codex, Codex subagents under their parent session, and a fix to `doctor`'s count.

- **Active time** (Codex): rollouts written since September 2026 are measured with the same
  definition as Claude Code. Turn starts and ends are prompts and turn ends, reasoning steps and
  messages are model output, and commands, MCP calls, file changes, image views, extensions and
  collaboration calls are tool runs paired by item id. A collaboration `wait` counts nothing as a
  tool run (the subagent counts its own time), and a user-input request counts nothing. Only
  timestamps, ids and item types are read. Older rollouts carry no active time.
- **Codex subagents**: a subagent's rollout is a thread of its parent session (`sub_session_id`
  is its own id, so `push --session <subagent>` selects the parent). Its usage and time take the
  issue it marked, or the parent's issue at its start. The copy of the parent's history at the start
  of its rollout is skipped. Before this, its usage was counted as the parent's main thread, so a
  subagent's mark moved the parent's later usage to that issue.
- After upgrading, the next push reads every Codex rollout again. Against a server that takes the
  fields, it resends past records with their time, and segments whose issue split changed are
  updated or cleared to zero.
- Fixed: `doctor` collected without the session and git hints a push uses, so it kept counting
  records as "would send" that a push found unchanged. `doctor`, `show-payload` and
  `push --dry-run` now build the records exactly as a push does.

## 0.5.0

Measured active time, and Codex issue marks from current rollouts.

- **Active time** (Claude Code): the reporter measures how long the agent actually worked from the
  transcript's timestamps (definition version 1: tool runs paired by call id up to 60 minutes, gaps
  between events up to 10 minutes, nothing across a turn boundary, no time waiting for a person,
  a background job or a subagent's hand-back). Each record gets `active_time_version`,
  `active_seconds` and `active_spans`, sent only to servers that list all three; the time follows
  the record's tokens, so it lands on the same issue, day and model. `active_time = false` in the
  config sends none of it. `doctor` shows the hours measured in the last 7 days per source.
- After upgrading, the next push reads every Claude Code transcript again and, against a server
  that takes the fields, resends past records with their time. If a server refuses the time, the
  record's tokens are sent without it.
- Fixed: Codex rollouts written since September log MCP calls as `item_completed` /
  `McpToolCall` items, so their issue marks were missed. They are read now (older rollouts as
  before); the next push re-reads Codex rollouts and resends sessions whose issue split changed.

## 0.4.1

Documentation: keeping other work out of Specivo issues.

- New section "Keep other work out of Specivo issues" in the docs: usage of a session that names no
  issue or project can be counted for whatever issue another of your agent sessions worked on at the
  same time. Map every repository in `[projects]` (patterns match `host/owner/repo`, `*` also
  matches `/`, the first match wins), set `[sources.<tool>] project` for sessions outside git, or
  list folders in `exclude_paths`. Check the result with `ai-usage show-payload`.

## 0.4.0

Routes, billing accounts, Hermes Agent, and a preview that matches the push.

- **Hermes Agent** (`hermes` source): reads `state.db` in the Hermes home and in each profile. Hermes
  keeps running totals per session and model, so the reporter sends their growth since its last
  read and never counts twice. Child sessions count in their root session; the agent profile, the
  unattended flag (cron runs) and the route are sent.
- **Route** of each record, the backend the requests went through: Codex's `model_provider`,
  OpenCode's `providerID` (its maker is sent as the provider only when the route names it, so a
  gateway's usage is still priced), and for Claude Code the gateway host from
  `ANTHROPIC_BASE_URL` (recorded by a new SessionStart hook or read from the settings) or the
  claude.ai login.
- **`[[cost_rules]]`** can match the route and the working folder, and set `billing_account`.
- The optional record fields `route`, `billing_account`, `parent_session_id`, `unattended` and
  `profile` are sent only to servers that list them; a record sent without them goes again once
  the server does.
- `show-payload` and `push --dry-run` print exactly what a push would send now (records unchanged
  since the last push or refused for good are left out, and stderr says how many); `--all` prints
  every collected record. `doctor` reports both counts.
- Fixed: records sent without their agent_log issue to an older server go again with it once the
  server takes it; billing account slugs may contain `_` and `.`, as the server allows.

## 0.3.0

- **Issue segments**: Claude Code, Codex and OpenCode 2 transcripts keep the agent's Specivo tool
  calls, so a session's usage is split by the issue the agent was working on (status or assignee
  changes, timer starts, created issues mark an issue), sent with `issue_ref_source: agent_log`.
- A default project per source for sessions that no repository pattern maps.
- Fixed: Windows file ids that do not fit in 64 bits; `init` replacing the key with the URL already
  in the config, refusing what is not an API key, and explaining `--key-stdin` without a terminal.

## 0.2.0

New sources, and pushing without thinking about it.

- **Gemini CLI**: reads the chat recordings in `~/.gemini/tmp/*/chats/`, both the older JSON files
  and the current JSONL ones. Cached prompt tokens are reported as cache reads, thoughts as
  reasoning, and subagent sessions count in their parent.
- **OpenCode**: reads `opencode.db` (OpenCode 1 and 2 tables) in `~/.local/share/opencode`, read-only
  and without ever locking it, and the older `storage/` JSON files. Child sessions count in their
  root session, and OpenCode's per-message cost is sent as `reported_cost`.
- **`ai-usage import ccusage`**: sends the day totals of `ccusage daily --by-agent --json` for the
  tools the reporter does not read itself. `[sources.<tool>] via = "ccusage"` picks the import over
  the native adapter for a tool, so a tool is never counted twice.
- **`ai-usage hooks install|uninstall --tool ...`**: Claude Code (`SessionEnd`, `Stop`), Codex
  (`notify`, keeping an existing program), Gemini CLI (`SessionEnd`, `AfterAgent`) and OpenCode
  (a plugin on `session.idle`) push each session themselves. Hooks return at once, always exit 0,
  are debounced, and every edited file is backed up first.
- **`ai-usage schedule install|remove`**: a launchd agent, a systemd user timer or a Task Scheduler
  task runs `ai-usage push` every 30 minutes (`--every` changes it).
- `push --session` with a subagent's session id selects its parent session.
- `doctor` reports databases a tool held locked, and the tools counted through the import.
- A file whose parse failed is no longer cached as empty; it is read again on the next run.

## 0.1.0

First release: Claude Code and Codex CLI adapters, the `specivo` and `json` sinks, the conformance
kit for adapters, and `init`, `push`, `status`, `doctor` and `show-payload`. Speaks the Specivo AI
usage ingest contract `specivo.ai-usage.v1`.
