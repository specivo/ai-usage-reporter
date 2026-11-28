"""Synthetic sessions for the ``names`` and ``commits`` work activity levels, with canaries.

Everything is invented. A real (empty) directory tree stands in for the repository,
so repository-relative paths are resolved on the file system as the reporter does;
git itself is replaced by :class:`FakeGit` (no git process runs).

Two kinds of canaries:

- :data:`NEVER`: planted in prompts, command arguments, environment assignments,
  a script's name, file contents, patches, tool output, MCP arguments, URLs and
  the names of files outside the repository (or with secret-looking names). None
  may appear in any payload, console line or state row, at any level.
- :data:`PATH_CANARY` is in the name of a file inside the repository: it may be
  sent (and kept) at ``names`` and ``commits`` only. :data:`SUBJECT_CANARY` and
  :data:`BRANCH_CANARY` are in a commit's subject and branch: ``commits`` only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tests.fixtures.codex_time_home import Rollout
from tests.fixtures.work_activity_home import Session, _edit

CANARY_PROMPT = "CANARY-PROMPT-5c1e"
CANARY_OUTPUT = "CANARY-TOOL-OUTPUT-9d07"
CANARY_ARG = "CANARY-ARG-41d2"
CANARY_ENV = "CANARY-ENV-88a0"
CANARY_CONTENT = "CANARY-CONTENT-e3f9"
CANARY_PATCH = "CANARY-PATCH-7c21"
CANARY_MCP = "CANARY-MCP-2a5d"
CANARY_URL = "canary-url-6b1f.example.com"
CANARY_SCRIPT = "canary-script-3e8d"
CANARY_OUTSIDE = "CANARY-OUTSIDE-90c4"
CANARY_SECRET_FILE = "CANARY-SECRETFILE-1a7e"
CANARY_BODY = "CANARY-BODY-4b8c"
NEVER = (
    CANARY_PROMPT,
    CANARY_OUTPUT,
    CANARY_ARG,
    CANARY_ENV,
    CANARY_CONTENT,
    CANARY_PATCH,
    CANARY_MCP,
    CANARY_URL,
    CANARY_SCRIPT,
    CANARY_OUTSIDE,
    CANARY_SECRET_FILE,
    CANARY_BODY,
)
PATH_CANARY = "CANARY-REPOFILE-5d2b"
SUBJECT_CANARY = "CANARY-SUBJECT-c7a3"
BRANCH_CANARY = "canary-branch-0f9e"

SESSION = "d1d1d1d1-0000-4000-8000-000000000001"
CODEX_SESSION = "e2e2e2e2-0000-4000-8000-000000000001"
REMOTE = "https://github.com/acme/app.git"
REPO = "github.com/acme/app"
EMAIL = "dev@example.invalid"
SHA_1 = "1" * 40
SHA_2 = "2" * 40
SHA_3 = "3" * 40
SHA_4 = "4" * 40
SHA_5 = "5" * 64
SHA_6 = "6" * 40


class RepoSession(Session):
    """A Claude Code transcript whose lines name *cwd* as their working directory."""

    def __init__(self, session: str, cwd: str, *, agent: str | None = None) -> None:
        super().__init__(session, agent=agent)
        self.cwd = cwd

    def _base(self, kind: str, when: str) -> dict[str, Any]:
        line = super()._base(kind, when)
        line["cwd"] = self.cwd
        return line


def make_repo(root: Path) -> Path:
    """The repository directory (``src/``, ``docs/``), a sibling directory and a symbolic link to the repository."""
    repo = root / "work" / "app"
    (repo / "src").mkdir(parents=True)
    (repo / "docs").mkdir()
    (root / "work" / "sibling").mkdir()
    os.symlink(repo, root / "work" / "app-link")
    return repo


def claude_main(repo: Path, home: Path) -> RepoSession:
    """The main thread (2026-11-05, 10:00 .. 10:03): commands, edits inside and outside the repository, MCP.

    Commands sent at ``names``: ``cd``, ``pytest`` and ``tee`` (one failed run), ``python``, ``git commit``,
    ``other`` (the deploy script), ``git status`` (via ``git -C <path>``). Files named: ``src/<PATH_CANARY>.py``
    (2 edits, +3 -1) and ``docs/guide.md`` (1 edit, +4). Not named (``files_outside`` 5): ``/etc/hosts``,
    ``~/notes.md``, ``../sibling/file``, ``.env.local`` and ``src/<secret>.pem``.
    """
    main = RepoSession(SESSION, str(repo))
    main.prompt("2026-11-05T10:00:00.000Z", origin="human")

    def bash(when: str, end: str, call: str, command: str, *, error: bool = False) -> None:
        main.answer(when, tool="Bash", call=call, arguments={"command": command})
        main.tool_result(end, call, error=error, result=f"output {CANARY_OUTPUT}")

    def edit(when: str, end: str, call: str, path: str, lines: list[str]) -> None:
        main.answer(when, tool="Edit", call=call, arguments={"file_path": path, "new_string": CANARY_PATCH})
        main.tool_result(end, call, result=_edit(path, lines))

    bash("2026-11-05T10:00:05.000Z", "2026-11-05T10:00:20.000Z", "c1",
         f"cd x && FOO={CANARY_ENV} uv run pytest -k {CANARY_ARG} | tee log", error=True)  # fmt: skip
    bash("2026-11-05T10:00:25.000Z", "2026-11-05T10:00:26.000Z", "c2", f"python manage.py migrate {CANARY_ARG}")
    bash("2026-11-05T10:00:30.000Z", "2026-11-05T10:00:31.000Z", "c3", f'git commit -m "{CANARY_ARG}"')
    bash("2026-11-05T10:00:35.000Z", "2026-11-05T10:00:36.000Z", "c4",
         f"TOKEN={CANARY_ENV} ./scripts/{CANARY_SCRIPT}.sh --token {CANARY_ARG}")  # fmt: skip
    bash("2026-11-05T10:00:40.000Z", "2026-11-05T10:00:41.000Z", "c5",
         f"git -C /abs/{CANARY_OUTSIDE} status && curl https://{CANARY_URL}/x")  # fmt: skip
    inside = str(repo / "src" / f"{PATH_CANARY}.py")
    edit("2026-11-05T10:01:00.000Z", "2026-11-05T10:01:01.000Z", "e1", inside, ["+a", "-b"])
    edit("2026-11-05T10:01:05.000Z", "2026-11-05T10:01:06.000Z", "e2", inside, ["+c", f"+{CANARY_PATCH}"])
    guide = str(repo / "docs" / "guide.md")
    main.answer("2026-11-05T10:01:10.000Z", tool="Write", call="w1", arguments={"file_path": guide})
    created = {"type": "create", "filePath": guide, "content": f"1\n2\n3\n{CANARY_CONTENT}", "structuredPatch": []}
    main.tool_result("2026-11-05T10:01:11.000Z", "w1", result=created)
    outside = [
        f"/etc/{CANARY_OUTSIDE}-hosts",
        str(home / f"{CANARY_OUTSIDE}-notes.md"),
        str(repo.parent / "sibling" / f"{CANARY_OUTSIDE}.txt"),
        str(repo / f".env.{CANARY_SECRET_FILE}"),
        str(repo / "src" / f"{CANARY_SECRET_FILE}.pem"),
    ]
    for number, path in enumerate(outside):
        start = f"2026-11-05T10:01:{20 + 2 * number:02d}.000Z"
        end = f"2026-11-05T10:01:{21 + 2 * number:02d}.000Z"
        edit(start, end, f"o{number}", path, ["+z"])
    mcp = {"text": CANARY_MCP, "url": f"https://{CANARY_URL}"}
    main.answer("2026-11-05T10:02:00.000Z", tool="mcp__Notes__save", call="m1", arguments=mcp)
    main.tool_result("2026-11-05T10:02:03.000Z", "m1")
    main.answer("2026-11-05T10:02:05.000Z", tool="mcp__bad/name__x", call="m2", arguments=mcp)
    main.tool_result("2026-11-05T10:02:06.000Z", "m2")
    main.answer("2026-11-05T10:02:10.000Z")
    main.turn_end("2026-11-05T10:02:11.000Z")
    return main


def claude_subagent(cwd: str) -> RepoSession:
    """A subagent (type ``Python-Dev:Fastapi-Pro`` in its meta file): one ``ls`` and an edit through a symlinked cwd."""
    sub = RepoSession(SESSION, cwd, agent="sub0001")
    sub.prompt("2026-11-05T10:01:30.000Z")
    sub.answer("2026-11-05T10:01:31.000Z", tool="Bash", call="s1", arguments={"command": f"ls {CANARY_ARG}"})
    sub.tool_result("2026-11-05T10:01:32.000Z", "s1")
    path = f"{cwd}/src/linked.py"
    sub.answer("2026-11-05T10:01:33.000Z", tool="Edit", call="s2", arguments={"file_path": path})
    sub.tool_result("2026-11-05T10:01:34.000Z", "s2", result=_edit(path, ["+q"]))
    sub.answer("2026-11-05T10:01:35.000Z")
    return sub


def build_claude(home: Path, repo: Path) -> Path:
    claude_main(repo, home).write(home)
    sub = claude_subagent(str(repo.parent / "app-link"))
    target = sub.write(home)
    meta = {"agentType": "Python-Dev:Fastapi-Pro", "description": f"do {CANARY_PROMPT}", "toolUseId": "x"}
    target.with_name(target.name.split(".", 1)[0] + ".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return home


def codex_rollout(repo: Path) -> Rollout:
    """A Codex session in *repo*: an argv command, an MCP call and a FileChange inside and outside the repository."""
    r = Rollout(CODEX_SESSION).meta("13:59:59")
    r.prompt("14:00:00")
    script = f"cd x && CI={CANARY_ENV} npm test -- {CANARY_ARG}"
    r.command("14:00:10", "14:00:20", command=["/bin/zsh", "-lc", script], parsed_cmd=[{"type": "unknown"}],
              exit_code=1, status="failed", cwd=str(repo))  # fmt: skip
    r.item("14:00:30", "14:00:34", "McpToolCall", server="Specivo", tool="x", arguments={"q": CANARY_MCP},
           status="completed", result={"content": [{"text": CANARY_OUTPUT}]})  # fmt: skip
    diff = f"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-{CANARY_PATCH}\n+one\n"
    changes = {
        str(repo / "src" / f"{PATH_CANARY}-codex.py"): {"type": "update", "unified_diff": diff},
        f"/tmp/{CANARY_OUTSIDE}.txt": {"type": "add", "content": f"{CANARY_CONTENT}\n"},
    }
    r.item("14:01:00", "14:01:01", "FileChange", changes=changes, status="completed")
    r.reasoning("14:01:01", "14:01:10").usage("14:01:11").end("14:01:12")
    for line in r.lines:
        payload = line["payload"]
        if isinstance(payload, dict) and "cwd" in payload:
            payload["cwd"] = str(repo)
        if isinstance(payload, dict) and isinstance(payload.get("git"), dict):
            payload["git"] = {"branch": "main", "repository_url": REMOTE}
    return r


def build_codex(home: Path, repo: Path) -> Path:
    codex_rollout(repo).write(home)
    return home


def commit_log_lines() -> str:
    """What ``git log --source --format=%H%x1f%S%x1f%cI%x1f%s`` answers for the session's window."""
    rows = [
        (SHA_1, f"refs/heads/feat/{BRANCH_CANARY}", "2026-11-05T17:00:30+07:00", f"feat: add {SUBJECT_CANARY}"),
        (SHA_2, "refs/tags/v1.0.0", "2026-11-05T10:00:40Z", "fix:\x1b[31m colour\x07 and ‮text"),
        (SHA_3, "refs/heads/main", "2026-11-05T10:01:00Z", "x" * 300),
        (SHA_4, "refs/heads/main", "2026-11-05T10:01:10Z", ""),
        (SHA_5, "refs/heads/main", "2026-11-05T10:01:20Z", "rotate token=ghp_abcdefghijklmnopqrstuvwxyz0123456789"),
        ("not-a-sha", "refs/heads/main", "2026-11-05T10:01:30Z", "dropped"),
    ]
    rows.append((SHA_6, "refs/heads/main", "2026-11-05T10:01:40Z", f"Fix login\nthe {CANARY_BODY} is in the body"))
    return "".join("\x1f".join(row) + "\x1e\n" for row in rows)


class FakeGit:
    """Answers the read-only git commands the reporter runs, for *repo* only (no git process runs)."""

    def __init__(self, repo: Path, *, remote: str | None = REMOTE, others: dict[Path, str] | None = None) -> None:
        self.repo = repo
        self.remote = remote
        #: Further repositories (path -> remote URL), for sessions that move between repositories.
        self.others = others or {}
        self.calls: list[list[str]] = []

    def _top(self, cwd: str) -> tuple[Path, str | None] | None:
        real = os.path.realpath(cwd)
        candidates = [(self.repo, self.remote), *self.others.items()]
        # The innermost repository containing cwd.
        for path, remote in sorted(candidates, key=lambda item: -len(str(item[0]))):
            top = os.path.realpath(path)
            if real == top or real.startswith(top + os.sep):
                return path, remote
        return None

    def inside(self, cwd: str) -> bool:
        return self._top(cwd) is not None

    def __call__(self, args: Sequence[str], cwd: str) -> str | None:
        self.calls.append(list(args))
        found = self._top(cwd)
        if found is None:
            return None
        top, remote = found
        if list(args[:2]) == ["remote", "get-url"]:
            return f"{remote}\n" if remote else None
        if list(args[:2]) == ["rev-parse", "--show-toplevel"]:
            return f"{os.path.realpath(top)}\n"
        if list(args[:2]) == ["config", "user.email"]:
            return f"{EMAIL}\n"
        if args and args[0] == "log":
            if "--source" in args:
                return commit_log_lines()
            return f"{SHA_1}\n{SHA_2}\n"
        return None
