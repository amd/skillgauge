# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""`evals/hooks.py` on the engines built on inspect_ai.

A hook module holds environment plumbing that the dataset format cannot
express -- tearing down a container, clearing a stale endpoint -- so that
prompts and expectations stay readable without opening Python. The legacy
engine ran four entry points; two of them survive the move to inspect_ai
unchanged, and two do not.

**Supported.** `setup(workspace, case, ctx)` before each case and
`teardown(workspace, case, ctx)` after it. inspect already has both shapes:
`Task.setup` takes a solver that runs ahead of the agent, and `Task.cleanup`
takes a per-state callable that inspect invokes inside a `finally` under a
shielded cancel scope -- so teardown still runs when the agent raises or the
sample is cancelled, which is the property the whole hook exists for.

The three arguments keep the meanings the legacy engine gave them, which is
not where this started: `workspace` was briefly `tools.workdir()` -- `None`
off-container, the string `/workspace` on it -- and `case` was
`state.metadata`, a dict holding neither `id` nor `prompt`. Both were silent
changes to a documented contract, and both broke the example in
`docs/authoring-evals.md`. Now `workspace` is a real per-case host directory
(`case_workspace`) and `case` is the `Case` object itself.

One meaning did have to change. Legacy's `workspace` *was* the agent's room,
because legacy staged the skill into a temp directory and ran the CLI there.
Here the agent's room is inspect's -- a container under `claude-code` -- so
this is a host-side scratch directory for the hook's own use, which is what
`sources.resolve(skill, cache_dir)` wants. A hook that needs to reach the
agent's room should use inspect's sandbox API.

`ctx` is one dict per case, handed to `setup` and again to `teardown`, so a
hook can park what it changed in the first and undo it in the second. It starts
empty: it used to carry `setup_session`'s return value, and that entry point is
refused below.

A skill that defines `setup` or `teardown` runs its cases one at a time, on both
engines (`runs_one_case_at_a_time`): both run in this process, and a hook that
changes `PATH` or the environment would otherwise act on every case in flight.

**Not supported, and refused rather than approximated.**

`check(run, case, ctx)` is handed the legacy engine's `Run` object and raises
to fail a case. These engines have inspect's `TaskState`, which is a different
thing with different attributes; passing one where the other is expected would
fail inside somebody's skill with an error about their code.

`setup_session(cache_dir)` is replaced by `prerequisites:` in
`evals/machine.yml` (see `prerequisites.py`). It ran once, on the host, and
what it set reached the agent only through this process's environment, so a
skill that also ran under `claude-code` had to describe its environment again
for the container, and the two descriptions drifted. A declaration both
engines read cannot.

A `setup` that *returns* template variables is refused at runtime: prompts and
expectations are baked into the `Sample` before any solver runs, and a
docstring cannot say what a function returns.
"""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
from pathlib import Path
from types import ModuleType

from .. import datasets, deadline
from ..datasets import Case

# Entry points the legacy engine honoured that these engines cannot. Named
# rather than inferred so the refusal can list them, and so adding support
# later is a matter of removing a name.
UNSUPPORTED = ("check", "setup_session")

# Where a case's hook scratch directory is remembered. inspect's store is
# scoped to the sample, which is the scope the directory has: `setup` and
# `teardown` for one case must be handed the same path, and two cases must not
# share one.
WORKSPACE_KEY = "skillgauge_hook_workspace"

# Every scratch directory this process made, for the one caller that cannot
# reach inspect's store: the `--timeout` watchdog, which fires from a thread
# with no sample bound to it. Registered with `deadline` below so a hard exit
# removes them rather than leaving one per case on the runner.
_created_workspaces: set[str] = set()


def _discard_all_workspaces() -> None:
    """Remove every scratch directory this process made. For the watchdog."""
    for path in list(_created_workspaces):
        shutil.rmtree(path, ignore_errors=True)
    _created_workspaces.clear()


deadline.on_expire(_discard_all_workspaces)


def case_workspace() -> Path:
    """This case's scratch directory on the host, created once per sample.

    The legacy engine handed `setup`/`teardown` a real local directory and
    asserted it was not `None`. The first inspect version handed them
    `tools.workdir()`, which is `None` off-container and the *string*
    `/workspace` on it -- so the documented example,
    `sources.resolve(skill, workspace)`, raised `TypeError` on both engines,
    and any hook doing `workspace / "x"` did too.

    A host path on both engines, deliberately. `sources.resolve` names this
    parameter `cache_dir` and uses it to fetch a source tree the hook will read
    *in this process*; a path inside the guest would be useless for that, and
    `claude-code`'s guest is torn down with the case anyway. A hook that needs
    to put files where the agent will see them should use inspect's sandbox
    API, which can address the guest -- `docs/authoring-evals.md` says so.
    """
    from inspect_ai.util import store

    cached = store().get(WORKSPACE_KEY)
    if cached:
        return Path(cached)
    created = Path(tempfile.mkdtemp(prefix="skillgauge-hook-"))
    store().set(WORKSPACE_KEY, str(created))
    # Also tracked outside inspect's store, because the store is scoped to a
    # sample and the wall-clock watchdog runs in a thread that has no sample.
    # `_discard_workspace` is the ordinary path; this is what lets a hard exit
    # take the directories with it rather than leaving one per case behind.
    _created_workspaces.add(str(created))
    return created


def _discard_workspace() -> None:
    """Remove this case's scratch directory, if one was ever made.

    After `teardown`, not before: the directory is what a hook was given to
    work in, so removing it first would pull the ground out from under the
    entry point most likely to need it.
    """
    from inspect_ai.util import store

    cached = store().get(WORKSPACE_KEY)
    if not cached:
        return
    shutil.rmtree(cached, ignore_errors=True)
    _created_workspaces.discard(str(cached))
    store().set(WORKSPACE_KEY, "")


# The `ctx` dict each case's `setup` and `teardown` share, keyed by sample and
# epoch. Kept here rather than in inspect's store: the store is serialised into
# the log, and what a hook parks in `ctx` -- a temp directory, the `PATH` it is
# about to replace -- is its own business and has no place in a report.
_ctx: dict[tuple[str, int], dict] = {}


def _key(state) -> tuple[str, int]:
    return (str(getattr(state, "sample_id", "")), int(getattr(state, "epoch", 1) or 1))


def _ctx_for(state) -> dict:
    """This case's `ctx`: one dict, handed to `setup` and again to `teardown`.

    The legacy engine passed `setup`, `teardown` and `check` the same per-case
    dict, so a hook could stash what it had changed in `setup` -- the temp
    directory, the `PATH` it replaced -- and put it back in `teardown`. A fresh
    `{}` per call turns that into a `teardown` that finds nothing to undo, which
    leaves the change in place for the next case.
    """
    return _ctx.setdefault(_key(state), {})


def _discard_ctx(state) -> None:
    _ctx.pop(_key(state), None)


def _case_for(state, cases: list[Case] | None) -> Case | dict:
    """The `Case` this sample came from, for the hook's second argument.

    The object, not `state.metadata`. Legacy passed the `Case` itself, so a
    hook reading `case.id` or `case.prompt` -- both documented -- got an
    `AttributeError` against the dict that replaced it, and the two fields it
    most likely wanted were not in that dict under any spelling.

    Falls back to `state.metadata` only when a caller built a task without
    handing the cases down, which no caller in skillgauge does; a hook seeing
    a dict means a bug here rather than a skill to fix.
    """
    if not cases:
        return state.metadata
    sample_id = str(getattr(state, "sample_id", ""))
    for case in cases:
        if case.id == sample_id:
            return case
    return state.metadata


def load(skill: str) -> ModuleType | None:
    """Import `<skill>/evals/hooks.py`, or `None` when the skill ships none."""
    path = datasets.hooks_path(skill)
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(
        f"evalhooks_{skill.replace('-', '_')}", path
    )
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: could not import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def runs_one_case_at_a_time(module: ModuleType | None) -> bool:
    """Whether this skill's cases must not overlap, because its hook may share state.

    `setup` and `teardown` run in this process, whichever engine drives the
    agent, and the legacy engine ran them for one case at a time -- the only
    mode a hook author could have tested. A hook that puts a stub on `PATH`, sets
    an environment variable, or stops a container it did not name per case acts
    on the whole process or the whole machine; on the host engine each agent is
    started with a copy of `os.environ` taken when it starts, so an agent that
    starts while an earlier case's change is still in place inherits it.
    inspect runs a task's samples concurrently, so such a hook meets its
    neighbour's state, or raises because it noticed. Nothing here can tell a
    hook that touches shared state from one that does not, so a skill that ships
    `setup` or `teardown` gets one case at a time unless the caller asked for a
    positive number.
    """
    if module is None:
        return False
    return any(callable(getattr(module, name, None)) for name in ("setup", "teardown"))


def max_samples(skill: str, concurrency: int, label: str) -> int:
    """The `max_samples` to hand inspect for this skill; 0 leaves its default.

    An explicit `concurrency` wins; 0 is the "not given" default, not "no cap",
    so it does not lift the rule. Otherwise a skill whose hook runs one case
    at a time (`runs_one_case_at_a_time`) gets 1, and says so, because a run
    that quietly took `n` times longer is a surprise the output should explain.
    Both engines call this, so a skill behaves the same under either.
    """
    if concurrency or not runs_one_case_at_a_time(load(skill)):
        return concurrency
    print(
        f"[{label}] {skill}: one case at a time, because its evals/hooks.py "
        "defines setup or teardown, which run in this process and may share "
        "state between cases",
        flush=True,
    )
    return 1


def unsupported_entry_points(module: ModuleType | None) -> list[str]:
    """Which of `UNSUPPORTED` this module actually defines.

    Pure, and the whole of the refusal rule: a hook that defines neither runs
    here unchanged, and one that defines either is refused by name rather than
    by the file existing. The old guard refused any skill that shipped a hook
    at all, which grounded a skill whose hook this engine could have run.
    """
    if module is None:
        return []
    return [name for name in UNSUPPORTED if callable(getattr(module, name, None))]


def _returned_template_vars(result: object, skill: str) -> None:
    """Refuse a `setup` whose return value we would have to silently drop.

    Returning `{name: value}` is a documented use of `setup`, and those values
    are substituted into prompts that were built before this ran. Dropping them
    would leave `{placeholder}` in the prompt the agent is graded on, which
    reads as a badly written case rather than a missing feature.
    """
    if isinstance(result, dict) and result:
        raise SystemExit(
            f"error: {skill}'s evals/hooks.py setup() returned template "
            f"variables ({', '.join(sorted(result))}), which the inspect "
            "engines cannot substitute: prompts and expectations are built "
            "before any hook runs.\n"
            "    Move the value into the dataset, or compute it in the prompt "
            "itself."
        )


def setup_solver(
    module: ModuleType | None, skill: str, cases: list[Case] | None = None
):
    """`Task.setup` for this skill's hook, or `None` if it has no `setup`."""
    if module is None or not callable(getattr(module, "setup", None)):
        return None

    from inspect_ai.solver import solver

    @solver
    def _hook_setup():
        async def solve(state, generate):
            # A case starts with an empty `ctx`, even if an earlier eval in this
            # process left an entry under the same sample id.
            ctx = _ctx[_key(state)] = {}
            try:
                _returned_template_vars(
                    module.setup(case_workspace(), _case_for(state, cases), ctx),
                    skill,
                )
            except SystemExit:
                # A `SystemExit` out of the solve phase is not an `Exception`, so
                # inspect skips the scoring `finally` that runs `cleanup_fn`, and
                # nothing else would drop this entry.
                _discard_ctx(state)
                raise
            return state

        return solve

    return _hook_setup()


def cleanup_fn(
    module: ModuleType | None, skill: str, cases: list[Case] | None = None
):
    """`Task.cleanup` for this skill's hook, or `None` if it has no `teardown`.

    Returned rather than wrapped in a solver because inspect runs `cleanup` in
    a `finally` under a shielded cancel scope, and a solver would not run at
    all once the agent had raised.

    Returned whenever the skill defines `teardown`, even with no `setup`: the
    scratch directory is created on demand, so `teardown` gets a real one
    either way, and it is removed afterwards rather than left behind.

    Also returned for a hook with `setup` and no `teardown`, where it only
    removes the directory. `setup` is handed a real path now, so something has
    to delete it; without this a run of N cases left N temp directories on the
    runner, which on a shared one is a leak that outlives the job.
    """
    if module is None:
        return None
    teardown = getattr(module, "teardown", None)
    if not callable(teardown) and not callable(getattr(module, "setup", None)):
        return None

    async def _cleanup(state) -> None:
        try:
            if callable(teardown):
                teardown(case_workspace(), _case_for(state, cases), _ctx_for(state))
        finally:
            _discard_workspace()
            _discard_ctx(state)

    return _cleanup
