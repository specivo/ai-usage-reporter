"""Turning buckets into contract records: attribution hints, cost hints, privacy.

For each bucket:

- ``issue_ref``: the ``SPECIVO_ISSUE`` captured for the session (sent with
  ``issue_ref_source: "env"``); otherwise the issue of the bucket's segment,
  the one the agent marked with its own Specivo calls (sent with
  ``issue_ref_source: "agent_log"``).
- ``idempotency_key``: the contract's recommended key; a segment other than
  the session/model/day's primary one gets :func:`segment_key` of it.
- ``git_branch``: the branch the tool logged.
- ``repo``: the tool's logged repository URL, else the ``origin`` remote of the
  bucket's working directory, as ``host/owner/repo``. Never a path.
- ``commits``: SHAs of commits the local git user made in that repository
  during the bucket's time window (``git log``), when ``git_commits`` is on.
- ``project_key``: from the ``[projects]`` repository mapping.
- ``cost_type``, ``subscription_hint`` and ``billing_account``: from the
  first matching ``[[cost_rules]]`` entry. Its ``cwd`` filter sees the
  bucket's main working directory, the one the repository comes from.
- ``reported_cost``: the sum of the costs the tool logged, when it logged one
  for every request of the bucket (OpenCode does).
- ``active_time_version``, ``active_seconds`` and ``active_spans``: the
  bucket's measured active time, when its session was measured and the
  ``active_time`` setting is on.

The working directory is read here, locally, and never copied into a record.

**Running git safely.** The working directory comes from a transcript, so
its repository may be someone else's, and a repository's own config can name
programs git runs (fsmonitor, hooks, GPG, an external diff, a pager). git is
therefore only run in directories owned by the current user, git's own
``safe.directory`` ownership check is left on, and every call switches those
programs off on the command line, which overrides the repository's config
(see :data:`GIT_SAFETY_OPTIONS`). Only read-only commands are run.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ai_usage_reporter.activity import ACTIVE_TIME_VERSION, round_seconds
from ai_usage_reporter.activity_names import clean_branch, clean_subject
from ai_usage_reporter.activity_record import CommitDetail
from ai_usage_reporter.aggregate import Bucket
from ai_usage_reporter.config import Config
from ai_usage_reporter.record import (
    AGENT_LOG,
    Attribution,
    ContractRecord,
    Money,
    format_amount,
    idempotency_key,
    normalise_repo,
    opaque_session_id,
    segment_key,
)

GitRunner = Callable[[Sequence[str], str], str | None]

#: Commits shortly after the last request still belong to the session.
COMMIT_GRACE = timedelta(minutes=10)
GIT_TIMEOUT_SECONDS = 5.0


#: Put before every git subcommand. Command-line config wins over the
#: repository's, so none of the programs a repository may configure runs.
GIT_SAFETY_OPTIONS: tuple[str, ...] = (
    "-c", "core.fsmonitor=",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "gpg.program=false",
    "-c", "log.showSignature=false",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
    "--no-pager",
)  # fmt: skip

#: Added to the environment of every git call.
GIT_SAFETY_ENV: dict[str, str] = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}


def owned_by_current_user(path: str) -> bool:
    """Whether *path* is a directory owned by the user running the reporter.

    On Windows there are no POSIX owners; git's own ``safe.directory`` check
    (which this tool never overrides) does the ownership test there.
    """
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not os.path.isdir(path):
        return False
    getuid = getattr(os, "getuid", None)
    if sys.platform.startswith("win") or getuid is None:
        return True
    return bool(info.st_uid == getuid())


def git_command(git: str, cwd: str, args: Sequence[str]) -> list[str]:
    return [git, *GIT_SAFETY_OPTIONS, "-C", cwd, *args]


def run_git(args: Sequence[str], cwd: str) -> str | None:
    """Run a read-only, hardened ``git -C <cwd> <args>``; ``None`` on any failure or refusal."""
    git = shutil.which("git")
    if git is None or not owned_by_current_user(cwd):
        return None
    env = {**os.environ, **GIT_SAFETY_ENV}
    try:
        result = subprocess.run(
            git_command(git, cwd, args),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


@dataclass
class GitInfo:
    """Cached git lookups per working directory."""

    runner: GitRunner = run_git
    _remotes: dict[str, str | None] = field(default_factory=dict)
    _emails: dict[str, str | None] = field(default_factory=dict)
    _tops: dict[str, str | None] = field(default_factory=dict)

    def toplevel(self, cwd: str) -> str | None:
        """The top level of the repository *cwd* is in (``git rev-parse --show-toplevel``), or ``None``."""
        if cwd not in self._tops:
            out = self.runner(["rev-parse", "--show-toplevel"], cwd)
            line = out.strip() if out else ""
            self._tops[cwd] = line if line and "\n" not in line and os.path.isabs(line) else None
        return self._tops[cwd]

    def repo_hint(self, cwd: str) -> str | None:
        if cwd not in self._remotes:
            out = self.runner(["remote", "get-url", "origin"], cwd)
            self._remotes[cwd] = normalise_repo(out.strip()) if out else None
        return self._remotes[cwd]

    def user_email(self, cwd: str) -> str | None:
        if cwd not in self._emails:
            out = self.runner(["config", "user.email"], cwd)
            self._emails[cwd] = out.strip() if out and out.strip() else None
        return self._emails[cwd]

    def _log(self, cwd: str, start: datetime, end: datetime, fmt: str, *extra: str) -> str | None:
        """``git log`` of the commits the local git user made in *cwd* between *start* and *end* (plus grace)."""
        email = self.user_email(cwd)
        if email is None:
            return None
        return self.runner(
            [
                "log",
                "--no-show-signature",
                "--all",
                *extra,
                f"--since={start.isoformat()}",
                f"--until={(end + COMMIT_GRACE).isoformat()}",
                f"--author=<{email}>",
                "--fixed-strings",
                f"--format={fmt}",
                "-n",
                "100",
            ],
            cwd,
        )

    def commits(self, cwd: str, start: datetime, end: datetime) -> tuple[str, ...]:
        out = self._log(cwd, start, end, "%H")
        if not out:
            return ()
        return tuple(sorted({line.strip() for line in out.splitlines() if line.strip()}))

    def commit_log(self, cwd: str, start: datetime, end: datetime) -> tuple[CommitDetail, ...]:
        """The same commits as :meth:`commits`, with what level ``commits`` sends of each (already cleaned).

        Each commit's branch is the local branch it was reached from (``--source``); a commit reached only
        from another ref (a tag, a remote, the stash) has none. The subject is the first line.
        """
        # %B is the raw message: only its first line is the subject (%s would join a first paragraph that
        # runs over several lines, body text included). Records end with \x1e, fields with \x1f.
        out = self._log(cwd, start, end, "%H%x1f%S%x1f%cI%x1f%B%x1e", "--source")
        if not out:
            return ()
        found: dict[str, CommitDetail] = {}
        for entry in out.split("\x1e"):
            parts = entry.lstrip("\n").split("\x1f", 3)
            if len(parts) != 4 or not _SHA.match(parts[0]) or parts[0].lower() in found:
                continue
            sha = parts[0].lower()
            first_line = parts[3].split("\n", 1)[0]
            found[sha] = CommitDetail(
                sha=sha, branch=clean_branch(parts[1]), committed_at=_iso(parts[2]), subject=clean_subject(first_line)
            )
        return tuple(sorted(found.values(), key=lambda c: (c.committed_at or "", c.sha)))


_SHA = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


def _iso(text: str) -> str | None:
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Enricher:
    config: Config
    session_issues: Mapping[str, str] = field(default_factory=dict)
    git: GitInfo | None = None
    drop_explicit: Callable[[str], bool] = lambda key: False

    def record(self, bucket: Bucket) -> ContractRecord:
        session = opaque_session_id(bucket.session_id)
        key = idempotency_key(bucket.tool, session, bucket.model, bucket.usage_date)
        if not bucket.primary_segment:
            key = segment_key(key, bucket.segment_issue)
        cwd = bucket.cwd
        repo = normalise_repo(bucket.repo_url)
        commits: tuple[str, ...] = ()
        if self.git is not None and cwd:
            if repo is None:
                repo = self.git.repo_hint(cwd)
            if self.config.git_commits:
                commits = self.git.commits(cwd, bucket.started_at, bucket.ended_at)
        issue = self.session_issues.get(bucket.session_id)
        source = "env" if issue else None
        if issue is None and bucket.segment_issue:
            issue, source = bucket.segment_issue, AGENT_LOG
        attribution = Attribution(
            issue_ref=issue,
            issue_ref_source=source,
            project_key=self.config.project_for(repo, bucket.tool),
            git_branch=bucket.git_branch,
            repo=repo,
            commits=commits,
        )
        if self.drop_explicit(key):
            attribution = attribution.without_explicit()
        rule = self.config.cost_for(bucket.tool, bucket.model, repo, route=bucket.route, cwd=cwd)
        cost = bucket.reported_cost
        reported = Money(format_amount(cost[0]), cost[1]) if cost is not None else None
        measured = self.config.active_time and bucket.active_measured
        return ContractRecord(
            idempotency_key=key,
            tool=bucket.tool,
            model=bucket.model,
            usage_date=bucket.usage_date,
            tokens=bucket.tokens,
            long_context_tokens=None if bucket.long_tokens.is_zero() else bucket.long_tokens,
            tool_version=bucket.tool_version,
            provider=bucket.provider,
            session_id=session,
            started_at=bucket.started_at,
            ended_at=bucket.ended_at,
            request_count=bucket.request_count,
            reported_cost=reported,
            # A [[cost_rules]] entry is the person's word and wins over what the tool says.
            cost_type=rule.cost_type if rule and rule.cost_type else bucket.cost_type,
            subscription_hint=rule.subscription_hint if rule else None,
            billing_account=rule.billing_account if rule else None,
            on_behalf_of=self.config.on_behalf_of,
            attribution=attribution,
            parent_session_id=bucket.parent_session,
            unattended=bucket.unattended,
            profile=bucket.profile,
            route=bucket.route,
            active_time_version=ACTIVE_TIME_VERSION if measured else None,
            active_seconds=round_seconds(bucket.active_seconds) if measured else None,
            active_spans=tuple(
                (datetime.fromtimestamp(start, tz=UTC), datetime.fromtimestamp(end, tz=UTC))
                for start, end in bucket.active_spans
            )
            if measured
            else None,
        )
