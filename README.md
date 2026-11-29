# AI usage reporter for Specivo

`ai-usage` reads the logs that AI coding tools keep on your machine and reports their token usage
to [Specivo](https://specivo.io): tokens by class, requests, the model, the session and hints about
the issue the work was for. Specivo prices the usage, shows it next to the time logged on issues
and adds it to the project's spend reports.

- Reads **Claude Code**, **Codex CLI**, **Gemini CLI**, **OpenCode** and **Hermes Agent** logs, and imports the
  daily report of [ccusage](https://ccusage.com) for other tools. More tools can be added as plugins.
- Speaks the Specivo AI usage ingest contract `specivo.ai-usage.v1` (Specivo 0.13.0 or later).
- Python 3.11 or later, standard library only. macOS, Linux and Windows.
- Sends counts and ids only. Prompts, code, tool output and file paths never leave your machine
  (see [Privacy](#privacy)).

Full documentation: [`docs/index.md`](docs/index.md), shipped with the package.

Claude Code is a product of Anthropic, Codex of OpenAI, Gemini CLI of Google, Hermes Agent of Nous
Research, and OpenCode and ccusage are open-source projects. This tool is not affiliated with or endorsed by any of them; their
names only say which logs it reads.

## Install

From a release (there is no PyPI package; [CHANGELOG.md](CHANGELOG.md) lists what each one brings):

```bash
uv tool install git+https://github.com/specivo/ai-usage-reporter@vX.Y.Z
# or: pipx install git+https://github.com/specivo/ai-usage-reporter@vX.Y.Z
```

Two optional extras:

| Extra | Adds |
|---|---|
| `keyring` | Keeps the API key in the OS keychain (macOS Keychain, Windows Credential Locker, Secret Service) |
| `zstd` | Reads compressed Codex rollouts (`*.jsonl.zst`) on Python versions before 3.14 |

```bash
uv tool install "specivo-ai-usage-reporter[keyring,zstd] @ git+https://github.com/specivo/ai-usage-reporter@vX.Y.Z"
```

## Use

1. Create an API key in Specivo under **Your profile → API keys**.
2. Set up the reporter. It writes `config.toml` and stores the key in the keychain, or in a file
   only you can read:

   ```bash
   ai-usage init --url https://specivo.example.com
   ```

3. Look at what would be sent, then send it:

   ```bash
   ai-usage show-payload          # the exact JSON a push would send now; nothing is sent
   ai-usage time                  # measured agent time per issue, from the local logs; nothing is sent
   ai-usage push                  # send new and changed usage
   ai-usage status                # what was sent, what waits for a retry, what was refused
   ai-usage doctor                # sources found, malformed lines, the server, last results
   ```

`show-payload` stays offline and changes nothing: it prints, as JSON, the records the next `push`
would send (new or changed buckets, then the queue), without the optional fields the server did not
accept at the last push. `push` sends them, records what was sent and prints a summary. See
[Send usage](docs/index.md#send-usage).

`push` options:

| Option | Meaning |
|---|---|
| `--source claude-code` | Only this source (repeatable): `claude-code`, `codex`, `gemini-cli`, `opencode`, `hermes` |
| `--session ID` | Only this session. With `SPECIVO_ISSUE=ACME-12` set, the session is attributed to that issue, now and in later pushes |
| `--since 2026-10-01` | Only UTC days on or after this date |
| `--dry-run` | Print the records a push would send (new or changed since the last push, then the queue) instead of sending them; nothing is written. Add `--all` for every collected record |
| `--sink json --output usage.json` | Write the batch to a file instead of sending it |
| `--retry-rejected` | Send records again that the server refused before |
| `--no-git` | Do not run `git` for repository and commit hints |

Sending is idempotent: a bucket is sent again only when its totals or hints changed, and the
server replaces the totals of a bucket instead of adding to them, so push as often as you like.

## Push automatically

Let the tools push each session when it ends or goes idle:

```bash
ai-usage hooks install --tool claude-code   # also: codex, gemini-cli, opencode, all
ai-usage hooks uninstall --tool claude-code
```

| Tool | What is installed | When it pushes |
|---|---|---|
| Claude Code | a command hook in `~/.claude/settings.json` | `SessionEnd`, and 30 s after the last `Stop` (`SessionStart` only records the route) |
| Codex CLI | the `notify` program in `~/.codex/config.toml` (an existing one keeps running) | 30 s after the last turn |
| Gemini CLI | a command hook in `~/.gemini/settings.json` | `SessionEnd`, and 30 s after the last `AfterAgent` |
| OpenCode | a plugin file in `~/.config/opencode/plugins/` | 20 s after the session goes idle |

Hooks return at once and never fail the tool: the push runs in the background. Every file is
backed up before it is changed, and installing twice changes nothing.

And as a safety net, push on a timer (launchd on macOS, a systemd user timer on Linux, Task
Scheduler on Windows):

```bash
ai-usage schedule install            # every 30 minutes; --every 15 for another interval
ai-usage schedule remove
```

With cron instead: `*/30 * * * * ai-usage push >/dev/null 2>&1`.

A tool that runs in a container keeps its logs there, and the container usually has no timer
service. Install the reporter in the container, keep its config and state on a volume, and start it
from the host's cron:

```cron
*/30 * * * * docker exec -u agent my-agent /usr/local/bin/ai-usage push >/dev/null 2>&1
```

Or bind-mount the container's data directory read-only to the host and point
`[sources.<name>] roots` at it. See [Tools in a container](docs/index.md#tools-in-a-container) for
what each way can and cannot see.

## Hermes Agent

The `hermes` source reads Hermes's `state.db` in its home (`$HERMES_HOME`, by default `~/.hermes`)
and in every profile (`profiles/<name>/state.db`). Run the reporter on the host where Hermes runs;
it opens the databases read-only. Hermes keeps running totals per session and model rather than a
row per request, so each push records how much they grew since the last one, on the UTC day they
grew. Pushing again never counts anything twice, and a session's subagent, branch and compression
children are counted in their root session. Each record also carries:

- `route`: Hermes's billing provider as it is (`openrouter`, `nous`, `openai-codex`, `custom`), and
  `provider`: the model's maker (through OpenRouter, the model id's prefix, `local` for a local engine
  or a private endpoint);
- `cost_type = subscription` for usage Hermes marks as included in a subscription, `local` for local
  engines, and the cost OpenRouter reported when Hermes has it;
- `profile`: the Hermes profile (`default` for the home itself), and `unattended` for cron runs.

`ai-usage schedule install` pushes every 30 minutes. To push when a session ends too, add a shell
hook to Hermes's `config.yaml` (Hermes asks to approve it on first use):

```yaml
hooks:
  on_session_end:
    - command: ai-usage push --source hermes
      timeout: 60
```

Hermes in Docker: mount its data directory read-only into the reporter's environment and point the
source at it with `[sources.hermes] roots = ["/opt/data"]`. Hermes changes its database often; a
`state.db` the reporter cannot read is skipped with a message in `push` and `ai-usage doctor` (the
other sources go on), and one newer than the reporter was tested with (schema 33) is read by its
columns, with a note.

## Other tools: import ccusage

[ccusage](https://ccusage.com) reads the logs of many more tools. Its daily report can be imported
at day granularity:

```bash
ccusage daily --by-agent --json | ai-usage import ccusage
```

A tool is counted by its own adapter or by the import, never both. Rows of tools the reporter reads
itself are skipped; `[sources.<tool>] via = "ccusage"` hands a tool over to the import (and stops
`push` from reading its logs).

## What is sent

One record per **bucket**: one session of one tool, with one model, on one **UTC** day. A session
that runs past midnight UTC, or switches models, becomes several records. Each record carries:

- token counts by class (`input` without cache, `output` without reasoning, `cache_write_5m`,
  `cache_write_1h`, `cache_read`, `reasoning`) and the number of requests;
- the tool and its version, the provider and the model;
- the tool's session id (an opaque id; anything else is replaced by a hash);
- the cost the tool reported, when it reports one for every request of the bucket (OpenCode,
  Hermes through OpenRouter);
- the first and last request of the bucket, as UTC timestamps;
- attribution hints: the issue from `SPECIVO_ISSUE` or, without it, the issue the agent marked
  with its own Specivo tool calls (see below), the git branch, the repository as
  `host/owner/repo` (never a path, never credentials), SHAs of commits you made during the session,
  and a project key from your repository mapping;
- cost hints from your config (`cost_type`, `subscription_hint`, `billing_account`) and
  `on_behalf_of` for service accounts.
- when a source knows them, the `route` (the backend the requests went through, such as a gateway
  host; for Codex the session's `model_provider`, while `provider` stays `openai` for OpenAI's
  models; for OpenCode its `providerID`, while `provider` is sent only for a known model maker so
  gateway and bundle usage is priced by model name; for Claude Code the host of
  `ANTHROPIC_BASE_URL`, recorded by the `SessionStart` hook or read from the `env` of its
  settings files, else `claude.ai:org-<hash>` for a claude.ai login, never the organization id)
  and the `billing_account` that paid (set by a `[[cost_rules]]` entry); both go only to a server that lists them in its
  `optional_fields` (Specivo 0.15.0 or later), older servers get the record without them.
- when a source knows them, the session's place in the agent's work: its parent session (as an
  opaque id like the session id), whether it was an unattended run (cron, scheduled) and the agent
  profile it came from. Like `route`, they go only to servers that list them in `optional_fields`.

Subagent work (Claude Code's Task tool and sidechains, Gemini CLI subagents, OpenCode and Hermes
child sessions) is counted in its parent session, so a session's total includes what it fanned out.

A long session that works on several issues is split by the issues the agent marked: when it
changes an issue's status or assignee, starts a timer on one or creates one through Specivo's MCP
tools, its usage from then on counts for that issue, and usage before the first mark counts for the
first marked issue. Subagents count for the issue they marked, else for the one the session worked
on when they started. Only the tool name and the issue key are read from those calls. Claude Code,
Codex, OpenCode 2 and Hermes transcripts show the calls; `agent_log_issues = false` turns it off.

For Claude Code, Codex and OpenCode 2 (and, coarsely, Gemini CLI) the reporter also measures how
long the agent was active, from the timestamps of prompts, model answers and tool calls (never their
content), and sends the seconds and the spans (start and end, to the second) with each record to
servers that accept them (Specivo 0.16.0 or later). Waits for you, for background jobs and for subagents do not count; `active_time = false`
turns it off. See [Active time](docs/index.md#active-time).

## Work activity

Per session, thread, day and issue, the reporter also sends a summary of the agent's work on your
machine (tool runs by category and their seconds, files changed, lines added and removed, test runs
and failures, subagents, a labelled timeline) to Specivo servers that take it (0.16.0 or later).
Servers that list them also get each thread's active seconds, its tokens by model and, for a
subagent started by a subagent, that subagent's thread hash, so Specivo can show time, cost and
nesting per subagent.
The default level, `counts`, sends counts and durations only, never a name, command, path or
content; `[activity] level = "off"` (globally or per repository) sends nothing. Repositories you
opt in (`names`, `commits`) also send allow-listed command names, MCP servers, repository-relative
file paths and subagent types, and your commits' SHAs and subjects; never arguments, contents,
prompts or paths outside the repository. See [Work activity](docs/index.md#work-activity).

## Privacy

- **Never sent, never printed, never logged:** prompts, responses, code, tool input and output
  (of the agent's Specivo calls only the tool name and the issue key are read), absolute file
  paths, working directories, git remote credentials, and (unless a repository is set to the work
  activity level `names` or `commits`) file names, command names and commit subjects.
- The record that goes on the wire is a separate type with exactly the contract's fields. It is
  built from an allowlist, field by field, and every value is checked against the contract's
  format; anything that does not fit is left out.
- `ai-usage show-payload` and `ai-usage push --dry-run` show exactly what a push would send now, and say on stderr how many records they skip as unchanged or refused earlier; `--all` shows every collected record.
- The API key only travels over `https://` (plain `http://` only to this machine, unless you set
  `allow_insecure_http = true`), and redirects are never followed.
- `git` (for repository and commit hints) runs read-only, only in directories you own, with the
  programs a repository can configure (fsmonitor, hooks, GPG, external diff, pager) switched off.
  `git_enrichment = false` or `push --no-git` turns it off.
- For the Claude Code route, only the host of `ANTHROPIC_BASE_URL` is read from Claude Code's
  settings files and hook environment (those hold API tokens; nothing else is kept), and the
  claude.ai organization id is sent only as an 8-digit hash.
- The local state database (in your user state directory) keeps file paths, to know which logs
  changed, and the records it sent. It never leaves your machine.
- The test suite plants canary strings in prompts, tool output, paths and git credentials of the
  fixtures and checks that none of them reaches any sink, the console or the state ledger; for work
  activity also in command arguments, environment assignments, edited file paths, file contents,
  patches and MCP arguments, checked against the payloads, the console and the whole state database
  at every level; canaries in repository file names and commit subjects appear only at the level
  that sends them.

## Configuration

`config.toml` lives in the user config directory (`~/Library/Application Support/ai-usage-reporter`
on macOS, `%APPDATA%\ai-usage-reporter` on Windows, `~/.config/ai-usage-reporter` elsewhere). Every
setting is described in [docs/index.md](docs/index.md#configuration).

```toml
url = "https://specivo.example.com"
timezone = "Asia/Bangkok"          # for dates shown by "status"; buckets are always UTC days
git_commits = true
exclude_paths = ["~/private"]

# The first matching rule wins. Filters (patterns): tool, model, repo, route, cwd.
[[cost_rules]]
tool = "codex"
route = "corp-*"                     # Codex through the company gateway
billing_account = "corp-gateway"     # a Specivo billing account slug

[[cost_rules]]
cwd = "~/work/client-a"              # this folder and everything under it
billing_account = "client-a"

[[cost_rules]]
tool = "claude-code"
cost_type = "subscription"
subscription_hint = "claude-max-20x"

[projects]
"github.com/acme/*" = "ACME"

[sources.opencode]
roots = ["~/.local/share/opencode"]  # the default; XDG_DATA_HOME moves it
project = "ACME"                     # its project when no [projects] repository pattern matches

[sources.hermes]
roots = ["/opt/data"]                # a Hermes home mounted from Docker; the default is ~/.hermes

[sources.gemini-cli]
via = "ccusage"                      # count Gemini CLI through "ai-usage import ccusage" instead
```

A tool-wide rule (`tool = "codex"` → `subscription`, `tool = "opencode"` → `api`) also catches
usage that went through a corporate gateway and misreports it as your own spend. Scope such rules
by `route`, or put the gateway rule first. Matching rules are described in
[docs/index.md](docs/index.md#costs).

## Writing an adapter

An adapter reads one tool's logs. It implements a small `Protocol` and registers through the
entry-point group `ai_usage_reporter.adapters`; the conformance kit `ai_usage_reporter.testing`
checks it. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Development

```bash
uv sync
make test        # pytest
make lint        # ruff and mypy --strict
```

`tests/test_e2e.py` sends records to a real Specivo server. It runs only when
`SPECIVO_E2E_URL` and `SPECIVO_E2E_API_KEY` point at a disposable test instance.

## License

MIT, see [LICENSE](LICENSE).
