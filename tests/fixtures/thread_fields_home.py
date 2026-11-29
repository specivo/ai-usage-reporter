"""Synthetic sessions with subagents started by subagents, for the thread fields of work activity.

Everything is invented. The CANARY-* strings sit where a subagent's task and
results are written: the prompt of an ``Agent`` call, the ``description`` and
``prompt`` of its result, the ``description`` of a subagent's ``.meta.json``. None
may reach a payload, the console or the state database at any level.

Claude Code (session :data:`SESSION`, 2026-11-05, in the repository *repo*):

- the main thread starts ``lead01`` with an ``Agent`` call (its result names
  ``agentId`` ``lead01``);
- ``lead01`` starts ``help01`` with an ``Agent`` call (result ``agentId``
  ``help01``): ``help01``'s parent is ``lead01``, found from the call;
- ``side01`` is started by ``lead01`` too, but no call in the logs names it: only
  its ``.meta.json`` says so (``parentAgentId`` ``lead01``);
- ``help01`` works across midnight UTC, so it has a record on each day, and both
  name the same parent.

Codex (root :data:`CODEX_ROOT`): the root starts :data:`CODEX_CHILD`, which starts
:data:`CODEX_GRANDCHILD` (its ``session_meta`` names the child in
``parent_thread_id`` and the root in ``session_id``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.fixtures.activity_levels_home import REMOTE, RepoSession
from tests.fixtures.codex_time_home import Rollout

CANARY_TASK = "CANARY-TASK-61e2"
CANARY_RESULT = "CANARY-RESULT-0c5a"
CANARY_META = "CANARY-META-d4b7"
CANARIES = (CANARY_TASK, CANARY_RESULT, CANARY_META)

SESSION = "f1f1f1f1-0000-4000-8000-000000000001"
CODEX_ROOT = "f2f2f2f2-0000-4000-8000-000000000001"
CODEX_CHILD = "f2f2f2f2-0000-4000-8000-000000000002"
CODEX_GRANDCHILD = "f2f2f2f2-0000-4000-8000-000000000003"
LEAD = "agent-lead01"
HELPER = "agent-help01"
SIDE = "agent-side01"


def _launched(agent_id: str) -> dict[str, Any]:
    return {
        "status": "async_launched",
        "isAsync": True,
        "agentId": agent_id,
        "description": f"do {CANARY_RESULT}",
        "prompt": f"please {CANARY_RESULT}",
        "outputFile": f"/tmp/{CANARY_RESULT}.txt",
    }


def _meta(target: Path, **values: Any) -> None:
    meta = {"description": f"task {CANARY_META}", "toolUseId": "toolu_x", "spawnDepth": 1, **values}
    target.with_name(target.name.split(".", 1)[0] + ".meta.json").write_text(json.dumps(meta), encoding="utf-8")


def build_claude(home: Path, repo: Path) -> Path:
    cwd = str(repo)
    main = RepoSession(SESSION, cwd)
    main.prompt("2026-11-05T10:00:00.000Z", origin="human")
    main.answer("2026-11-05T10:00:05.000Z", tool="Agent", call="a1", arguments={"prompt": CANARY_TASK})
    main.tool_result("2026-11-05T10:00:06.000Z", "a1", result=_launched("lead01"))
    main.answer("2026-11-05T10:00:10.000Z")
    main.turn_end("2026-11-05T10:00:11.000Z")
    main.write(home)

    lead = RepoSession(SESSION, cwd, agent="lead01")
    lead.prompt("2026-11-05T10:00:07.000Z")
    lead.answer("2026-11-05T10:00:08.000Z", tool="Agent", call="a2", arguments={"prompt": CANARY_TASK})
    lead.tool_result("2026-11-05T10:00:09.000Z", "a2", result=_launched("help01"))
    lead.answer("2026-11-05T10:00:12.000Z", tool="Bash", call="b1", arguments={"command": f"ls {CANARY_TASK}"})
    lead.tool_result("2026-11-05T10:00:13.000Z", "b1")
    lead.answer("2026-11-05T10:00:14.000Z")
    _meta(lead.write(home), agentType="lead", spawnDepth=1)

    helper = RepoSession(SESSION, cwd, agent="help01")
    helper.prompt("2026-11-05T23:59:50.000Z")
    helper.answer("2026-11-05T23:59:55.000Z", tool="Read", call="r1", arguments={"file_path": f"{cwd}/a.py"})
    helper.tool_result("2026-11-05T23:59:56.000Z", "r1")
    helper.answer("2026-11-06T00:00:02.000Z", tool="Read", call="r2", arguments={"file_path": f"{cwd}/b.py"})
    helper.tool_result("2026-11-06T00:00:03.000Z", "r2")
    helper.answer("2026-11-06T00:00:04.000Z")
    _meta(helper.write(home), agentType="helper", parentAgentId="lead01", spawnDepth=2)

    side = RepoSession(SESSION, cwd, agent="side01")
    side.prompt("2026-11-05T10:00:20.000Z")
    side.answer("2026-11-05T10:00:21.000Z", tool="Grep", call="g1", arguments={"pattern": CANARY_TASK})
    side.tool_result("2026-11-05T10:00:22.000Z", "g1")
    side.answer("2026-11-05T10:00:25.000Z")
    _meta(side.write(home), agentType="side", parentAgentId="lead01", spawnDepth=2)
    return home


def _codex_thread(rollout: Rollout, minute: str, repo: Path) -> Rollout:
    rollout.prompt(f"14:{minute}:00")
    rollout.command(f"14:{minute}:05", f"14:{minute}:10", command=["ls", CANARY_TASK], cwd=str(repo))
    rollout.reasoning(f"14:{minute}:10", f"14:{minute}:20").usage(f"14:{minute}:21").end(f"14:{minute}:22")
    return rollout


def _in_repo(rollout: Rollout, repo: Path) -> Rollout:
    for line in rollout.lines:
        payload = line["payload"]
        if isinstance(payload, dict) and "cwd" in payload:
            payload["cwd"] = str(repo)
        if isinstance(payload, dict) and isinstance(payload.get("git"), dict):
            payload["git"] = {"branch": "main", "repository_url": REMOTE}
    return rollout


def build_codex(home: Path, repo: Path) -> Path:
    root = _codex_thread(Rollout(CODEX_ROOT).meta("13:59:59"), "00", repo)
    child = _codex_thread(Rollout(CODEX_CHILD).meta("14:00:59", parent=CODEX_ROOT), "01", repo)
    grandchild = Rollout(CODEX_GRANDCHILD).meta("14:01:59", parent=CODEX_CHILD)
    # A subagent of a subagent: the root session in session_id, its own parent in parent_thread_id.
    grandchild.lines[0]["payload"]["session_id"] = CODEX_ROOT
    _codex_thread(grandchild, "02", repo)
    for rollout in (root, child, grandchild):
        _in_repo(rollout, repo).write(home)
    return home
