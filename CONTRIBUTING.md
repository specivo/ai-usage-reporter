# Contributing

Thank you for helping. Bug reports with a short, made-up log excerpt are the most useful kind:
please never attach real transcripts, they contain your prompts and code.

## Setup

```bash
uv sync
make test
make lint
```

Every change keeps `ruff check`, `ruff format --check`, `mypy --strict` and `pytest` green on
Python 3.11 to 3.13. The runtime stays standard-library only; test tools go in the `dev` group.

## Writing a new adapter

An adapter teaches the reporter one tool's log format. Everything after parsing (deduplication
across files, buckets, enrichment, privacy and sending) is shared, so an adapter is usually one
module and its fixtures. Work through this checklist.

### One tool, one adapter

- [ ] One adapter per product. A vendor's CLI and its IDE extension are two adapters, because
      their logs, versions and parser changes are independent.
- [ ] `name` is the tool slug that Specivo shows: `a-z`, `0-9` and `-`, 2 to 50 characters
      (`gemini-cli`, not `Gemini`).
- [ ] `provider` is the default model provider (`anthropic`, `openai`, `google`, ...).

### The interface

```python
class Adapter(Protocol):
    name: str
    provider: str
    parser_version: str

    def discover(self, ctx: DiscoveryContext) -> Iterable[SourceFile]: ...
    def parse(self, src: SourceFile) -> Iterator[UsageEvent]: ...
    def dedup_key(self, event: UsageEvent) -> str | None: ...
    # optional
    def hook(self) -> HookSpec: ...
    def parse_events(self, src: SourceFile) -> Iterator[UsageEvent | ThreadEvent]: ...
```

- [ ] `discover` uses `ctx.home`, `ctx.env` and `ctx.roots` only, never `Path.home()` or
      `os.environ`, so tests can point it at a fake home. Honour the tool's own environment
      variable for its data directory, and `ctx.roots` (the `[sources.<name>] roots` setting).
- [ ] When one session can exist in several files (archives, compressed copies), `discover`
      yields the one copy to read.
- [ ] `parse` yields one `UsageEvent` per model request with an aware UTC timestamp.
- [ ] Tokens are in the contract's semantics: `input` excludes cache reads and writes, `output`
      excludes reasoning when the tool reports reasoning apart. Subtract, so that each token is
      in exactly one class.
- [ ] `parse` never raises on bad data. Count unreadable lines in `src.stats.malformed_lines`
      and lines with usage that cannot be used (no timestamp) in `src.stats.skipped_events`;
      `ai-usage doctor` shows both.
- [ ] Unknown models are reported as `unknown`, never guessed.
- [ ] `dedup_key` names the request across all files of the tool, so a copied or resumed log
      counts once. Return `None` when the tool gives nothing to deduplicate on.
- [ ] Repeated records of one request (streaming updates, replays) set `is_replay` and
      `replay_key` when the format marks them; the shared deduplication drops them.
- [ ] Subagent or child sessions are reported under the parent session's id when the format
      links them, with the child's own id in `sub_session_id` (so `push --session <child>`, which a
      hook may call, selects the parent session).
- [ ] When the tool logs what a request cost, set `cost` (a decimal string) and `cost_currency`
      (ISO 4217). A bucket sends `reported_cost` only when all its requests have one.
- [ ] When the log keeps the agent's MCP tool calls with their arguments, yield a marker
      (`issue_mark` set, no tokens, `requests=0`) for each marking Specivo call, using
      `ai_usage_reporter.issue_marks.marking_call` and `created_issue`; read nothing else of the
      call. A subagent with a transcript of its own sets `thread` on its usage and markers.
- [ ] When the log has a timestamp for prompts, model output and tool calls, add
      `parse_events(src)`: it yields the same usage events as `parse` and, from the same pass,
      `ThreadEvent`s (`prompt`, `model`, `tool_start`, `tool_end`, `turn_end`; see
      `ai_usage_reporter.activity` for the definition). Give each event a `key` that is the same
      for a replayed copy of its line, the `thread_id` that matches the usage events of its
      thread, and the flags for tools that wait for a person (`human_wait`), calls that wait for a
      child thread (`subagent_wait`) and calls a person approved or rejected by hand
      (`user_decided`). Read only timestamps, ids, the tool's name and the permission decision's
      source for this, never tool input or output. Expected seconds in the fixtures are worked out
      by hand in a comment.
- [ ] When the log has times for prompts and model output but not for tool calls or turn ends,
      `parse_events` may still yield `prompt` and `model` events (coarse: only the gap rule
      applies); say so in the module docstring. When the tool keeps no time per request (running
      totals), yield none: time must land on the request it belongs to.
- [ ] An adapter whose thread events are for active time only (no `category` on its tool calls)
      sets `work_activity = False`, so no work activity records are built from them.
- [ ] For work activity, give the `tool_start`/`tool_end` pair of each tool call a `category`
      (one of `ai_usage_reporter.work_activity.CATEGORIES`; shell commands through
      `classify_command` or `classify_argv`), and on one event of the pair `failed`,
      `lines_added`, `lines_removed`, `files` (hashes from `file_identity`) and `spawns`. Read the
      tool's input and result in memory for this and keep nothing else of them: no command, path,
      patch or output may enter an event. A subagent started without a tool run is a `spawn` event
      (active time ignores it).
- [ ] For the work activity levels `names` and `commits`: only when `src.detail` is set and
      `src.detail.allows(cwd, repo_url)` is true for the session, add the allow-listed names to the
      tool call's events: `commands` from `command_names` or `argv_command_names` with
      `src.detail.commands`, `mcp_server` from `mcp_server_name`, `named_files` as (file hash,
      `src.detail.paths.relative(cwd, path)`, lines added, lines removed) for paths that resolve,
      and the thread's `agent_type` from `agent_type_name`. Never keep a raw command, path or name:
      only the values these functions return (`ai_usage_reporter.activity_names`).
- [ ] Bump `parser_version` whenever parsing changes; the reporter then parses every file of the
      adapter again.

### Databases

Some tools keep their history in SQLite (OpenCode does). Treat the database as someone else's:

- [ ] Open it read-only (`file:...?mode=ro` as a URI), run a few short `SELECT`s, close it. Never
      write, never checkpoint the write-ahead log, never keep a transaction open.
- [ ] One database is one `SourceFile`. List its `-wal` file in `companions`, so a change that is
      still only in the log makes the reporter read the database again.
- [ ] When the tool holds a lock, retry briefly and then raise `SourceBusyError`: the file is
      skipped, not cached, and read on the next run; `doctor` shows it as busy.
- [ ] Check which tables and columns exist (`PRAGMA table_info`) before you read them, and read
      the older layouts the tool migrated from when it is cheap.
- [ ] Build the fixture database in the test (see `tests/fixtures/opencode_home.py`) rather than
      committing a binary file.
- [ ] When the tool keeps running totals instead of a row per request (Hermes does), keep the
      last totals and the observed growth in the reporter's state (the adapter's `bind_run(state,
      now)` receives them; see `adapters/hermes.py`) and yield every observed growth on each parse,
      so a record always holds its bucket's complete totals.
- [ ] When the tool's schema changes often, raise `SourceSchemaError` with a message that says
      what to update, and add a fixture per schema version (`tests/fixtures/hermes_home.py`).
      `make hermes-schema-check` compares a Hermes checkout's DDL with the columns read.

### Hooks

If the tool can run a program when a session ends, add an installer under
`ai_usage_reporter/hooks/` and the tool to `HOOK_TOOLS`. Installers take every location from the
injected `home` and `env`, change only their own entry, back a file up before changing it, are
idempotent, and refuse (with `HookError`) to touch a file they cannot parse. What the tool runs
must always exit 0 and return at once; `ai-usage hook <tool>` does that for tools that pass the
session id on standard input or as an argument.

### Privacy

- [ ] `UsageEvent.cwd`, `source_path`, `git_branch` and `repo_url` are the only context an adapter
      passes on. Never put prompt text, tool input or output, or file contents anywhere in an
      event, not even in an id.
- [ ] Session ids should be the tool's opaque ids. Anything else is hashed before sending, but do
      not rely on that.

### Registration

Built-in adapters are listed in `ai_usage_reporter.adapters.builtin_adapters`. A third-party
package registers its adapter class (or instance) as an entry point:

```toml
[project.entry-points."ai_usage_reporter.adapters"]
mytool = "mytool_usage.adapter:MyToolAdapter"
```

A plugin cannot take the name of a built-in adapter.

### Tests

- [ ] Write synthetic fixtures by hand, or with a small generator script like
      `tests/fixtures/make_fixtures.py`. Invent every id, path, prompt and number; never copy
      a real log.
- [ ] Plant canary strings in prompts, tool output, paths and anything else secret-looking.
- [ ] Cover discovery (default directory, the environment variable, archives), every token
      field, a malformed line, a repeated request, and a session crossing midnight UTC.
- [ ] Subclass the conformance kit; it checks the golden records, the contract schema,
      idempotent re-parsing, duplicated files and the canaries:

```python
from ai_usage_reporter.testing import AdapterConformance

class TestMyToolConformance(AdapterConformance):
    adapter = MyToolAdapter()
    fixture_home = FIXTURES / "mytool" / "home"
    golden = FIXTURES / "mytool" / "golden.json"
    canaries = ("CANARY-PROMPT-1", "CANARY-TOOL-OUTPUT-1", "CANARY-PATH-1")
```

Write the golden file once with `AI_USAGE_UPDATE_GOLDEN=1 uv run pytest`, then read it line by
line: every number in it should be one you can explain from the fixture.

### Documentation

- [ ] Describe the log layout and every rule the adapter applies in the module docstring.
- [ ] Add the tool to the "What it reads" table and the token-class list in `docs/index.md`.
- [ ] Before opening a pull request, run `ai-usage push --dry-run` against real logs of the tool
      on your own machine and check the counts. Do not paste its output anywhere: it contains
      your session ids and branch names.

## Sinks

A sink receives wire records (already filtered by the privacy serializer) and returns one outcome
per record. Third-party sinks register under `ai_usage_reporter.sinks` with a callable that takes
a `SinkContext`. They are experimental.

## Commits

Conventional commits (`feat:`, `fix:`, `docs:`, ...). No generated co-author trailers.
