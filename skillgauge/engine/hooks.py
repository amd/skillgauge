# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""`evals/hooks.py` on the engines built on inspect_ai.

A hook module holds environment plumbing that the dataset format cannot
express -- tearing down a container, clearing a stale endpoint -- so that
prompts and expectations stay readable without opening Python. The legacy
engine ran four entry points; two of them survive the move to inspect_ai
unchanged, a third on the host engine only, and one does not.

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

`ctx` is one dict per case, handed to `setup`, `teardown` and `check`, so a
hook can park what it changed in the first and undo it in the second. It starts
empty: it used to carry `setup_session`'s return value, and that entry point is
refused below.

A skill that defines `setup`, `teardown` or `check` runs its cases one at a
time (`runs_one_case_at_a_time`; `check` only on the host engine): they run in this process, and
a hook that changes `PATH` or the environment would otherwise act on every case
in flight.

**Supported on the host engine only.** `check(run, case, ctx)` runs after the
agent and raises to fail a case. It is handed a `HookRun`, built from the events
the harness driver recorded and the directory the agent worked in, with the
attributes the legacy engine's `Run` gave the hooks that read it. That
directory is one this process can open on the host, and is inside a container
under `claude-code`, so there the skill is refused (`unsupported_entry_points`,
`host=False`) rather than handed a `run` with nothing in it.

**Not supported, and refused rather than approximated.**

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
import inspect
import shutil
import tempfile
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

from .. import datasets, deadline
from . import convert
from ..datasets import Case

# Entry points the legacy engine honoured that these engines cannot, or cannot
# on every engine: `check` is honoured on the host (`unsupported_entry_points`).
# Named rather than inferred so the refusal can list them, and so adding support
# later is a matter of removing a name, or of exempting it per engine as `check`
# is.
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


# The `ctx` dict each case's `setup`, `teardown` and `check` share, keyed by sample and
# epoch. Kept here rather than in inspect's store: the store is serialised into
# the log, and what a hook parks in `ctx` -- a temp directory, the `PATH` it is
# about to replace -- is its own business and has no place in a report.
_ctx: dict[tuple[str, int], dict] = {}


def _key(state) -> tuple[str, int]:
    return (str(getattr(state, "sample_id", "")), int(getattr(state, "epoch", 1) or 1))


def _ctx_for(state) -> dict:
    """This case's `ctx`: one dict, handed to `setup`, `teardown` and `check`.

    The legacy engine passed `setup`, `teardown` and `check` the same per-case
    dict, so a hook could stash what it had changed in `setup` -- the temp
    directory, the `PATH` it replaced -- and put it back in `teardown`. A fresh
    `{}` per call turns that into a `teardown` that finds nothing to undo, which
    leaves the change in place for the next case.
    """
    return _ctx.setdefault(_key(state), {})


# What the retired engine's `Run` offered a hook besides data. Named so that a
# hook ported from it is told what changed, not that an attribute is missing.
_RETIRED = (
    "evaluate", "logs_contains", "workspace_contains",
    "expects", "expects_not", "judge_model",
)


class HookRun:
    """What `check(run, case, ctx)` is handed: the agent's run.

    Built from the events the harness driver recorded and the directory the
    agent worked in. `workspace` is that directory and `result_text` is what the
    CLI printed last. `logs` is the stream, one JSON event per line; `tool_names`,
    `command_text` and `files` are what the agent called, ran and left behind.
    The last four are worked out when a hook reads one, so a `check` that reads
    none of them pays nothing for a large workspace. The dataset's
    expectations and the judge grade the same run, so there is no `evaluate`:
    `check` raises to add an expectation.
    """

    def __init__(self, events: list[dict], workspace: str) -> None:
        self._events = events
        self.workspace = Path(workspace)
        self.result_text = ""
        for event in events:
            if event.get("type") == "result":
                # The closing event decides: one that carries no answer leaves
                # none, rather than the answer an earlier result event had.
                answer = event.get("result")
                self.result_text = answer if isinstance(answer, str) else ""

    def _walked(self) -> tuple[list[tuple[str, str]], list[str]]:
        if not hasattr(self, "_walk_cache"):
            from .. import agent

            tool_uses: list[tuple[str, str]] = []
            tool_results: list[str] = []
            for event in self._events:
                agent._walk(event, tool_uses, tool_results)
            self._walk_cache = (tool_uses, tool_results)
        return self._walk_cache

    @property
    def logs(self) -> str:
        import json

        return "\n".join(json.dumps(e, ensure_ascii=False) for e in self._events)

    @property
    def tool_names(self) -> set[str]:
        return {name for name, _ in self._walked()[0] if name}

    @property
    def command_text(self) -> str:
        tool_uses, tool_results = self._walked()
        return "\n".join([inp for _, inp in tool_uses] + tool_results)

    @property
    def files(self) -> list[str]:
        return sorted(
            str(path.relative_to(self.workspace)).replace("\\", "/")
            for path in self.workspace.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and ".claude" not in path.relative_to(self.workspace).parts
        )

    def __getattr__(self, name: str):
        if name in _RETIRED:
            raise AttributeError(
                f"run.{name} belonged to the retired engine's Run and does not "
                "exist here; assert what you need in check(), or move it into "
                "the dataset (docs/authoring-evals.md#evalshookspy)"
            )
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


# The run each sample's agent produced, for `check`. Held outside inspect's
# store for the reason `_ctx` is: it is a hook's input, not part of the log.
# Recorded only for a sample whose task has a `check` (`convert.WANTS_RUN`) and
# whose run completed, so routing and a skill with no `check`
# pay for nothing and leave nothing behind. Taken by the scorer, and dropped
# again in cleanup for a case that errors before it is scored.
_runs: dict[tuple[str, int], HookRun] = {}

# How much of a raised message a report carries, so a hook that asserts with
# `run.logs` as its message does not put the whole stream in a step summary.
MAX_DETAIL = 400


class CheckOutcome(NamedTuple):
    """One `check`'s result, as the scorer reports it.

    `graded` False means nobody could tell: the hook could not be run, or broke
    for a reason that says nothing about the skill. It reads as an error on the
    attempt rather than a failed claim, as an unanswered judge does, so a hook
    bug cannot manufacture a staleness verdict.
    """

    passed: bool
    detail: str = ""
    graded: bool = True


# How long one `check` may run before it is abandoned and the case reported as
# not gradable. A thread cannot be killed, so an abandoned hook keeps running.
CHECK_TIMEOUT_S = 60

def record_run(state, events: list[dict], workspace: str) -> None:
    if not (getattr(state, "metadata", None) or {}).get(convert.WANTS_RUN):
        return
    _runs[_key(state)] = HookRun(events, workspace)


def take_run(state) -> HookRun | None:
    return _runs.pop(_key(state), None)


def check_runner(module: ModuleType | None, cases: list[Case] | None = None):
    """The skill's `check` as `(run, state) -> CheckOutcome`, or `None`.

    The scorer takes this wrapper, never the hook's own function.

    `check` fails a case by raising `AssertionError`, as it always did, and that
    is one failed expectation carrying its message rather than the end of the
    batch. Anything else it raises, and a run it was never given, is a check
    that could not be graded (`CheckOutcome.graded`): the hook has a bug, or the
    harness recorded no completed run, and passing a `check` nothing would be
    grading a run that has not been looked at.
    """
    check = getattr(module, "check", None) if module is not None else None
    if not callable(check):
        return None
    if inspect.iscoroutinefunction(check) or inspect.isgeneratorfunction(check) or (
        inspect.isasyncgenfunction(check)
    ):
        # Found here, before any agent runs, rather than once per paid case.
        raise SystemExit(
            "error: evals/hooks.py check() must be a plain `def` that returns "
            "normally; an async or generator function would never run"
        )

    def ungraded(detail: str) -> CheckOutcome:
        return CheckOutcome(False, detail, graded=False)

    def run_check(run: HookRun | None, state) -> CheckOutcome:
        if run is None:
            return ungraded(
                "no completed run was recorded for the agent, so check() was not run"
            )
        try:
            returned = check(run, _case_for(state, cases), _ctx_for(state))
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- raising is how check() fails
            message = str(exc).strip()
            if len(message) > MAX_DETAIL:
                message = message[:MAX_DETAIL] + "..."
            name = type(exc).__name__
            text = f"{name}: {message}" if message else name
            if isinstance(exc, AssertionError):
                return CheckOutcome(False, text)
            return ungraded(f"check() could not be run: {text}")
        if (
            inspect.isawaitable(returned)
            or inspect.isgenerator(returned)
            or inspect.isasyncgen(returned)
        ):
            # An `async def` or a generator behind a decorator: calling it ran
            # nothing.
            if hasattr(returned, "close"):
                returned.close()
            return ungraded(
                "check() returned an awaitable or a generator; define it with `def`"
            )
        return CheckOutcome(True)

    return run_check


async def run_check_off_loop(run_check, run: HookRun | None, state) -> CheckOutcome:
    """Call a `check_runner` result without stalling the event loop.

    A hook is arbitrary code: it may shell out to a scoring script or read a
    large tree, and inspect's time limits cannot interrupt synchronous code, so
    run in the scorer it would freeze every other case. It runs in a daemon
    thread instead and is given up on after `CHECK_TIMEOUT_S`. The executor
    behind `asyncio.to_thread` is avoided: shutting it down waits for a hung
    hook, so an abandoned one would hold the whole command open. A skill with a
    `check` runs its cases one at a time by default (`runs_one_case_at_a_time`;
    `staleness --concurrency N` overrides it), so a hook that was abandoned is
    the only one that can overlap the next case.
    """
    import asyncio
    import threading

    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()

    def deliver(outcome: CheckOutcome) -> None:
        if not done.done():
            done.set_result(outcome)

    def work() -> None:
        try:
            outcome = run_check(run, state)
        except BaseException as exc:  # noqa: BLE001 -- the loop is waiting on this thread
            outcome = CheckOutcome(
                False, f"check() raised {type(exc).__name__}", graded=False
            )
        try:
            loop.call_soon_threadsafe(deliver, outcome)
        except RuntimeError:  # the loop closed while an abandoned hook ran on
            pass

    threading.Thread(target=work, name="skillgauge-check", daemon=True).start()
    try:
        return await asyncio.wait_for(done, CHECK_TIMEOUT_S)
    except asyncio.TimeoutError:
        return CheckOutcome(
            False,
            f"check() ran for more than {CHECK_TIMEOUT_S} seconds and was "
            "abandoned; keep a check quick",
            graded=False,
        )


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
    `setup`, `teardown` or `check` gets one case at a time unless the caller
    asked for a positive number.
    """
    if module is None:
        return False
    return any(
        callable(getattr(module, name, None)) for name in ("setup", "teardown", "check")
    )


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
        "defines setup, teardown or check, which run in this process and may "
        "share state between cases",
        flush=True,
    )
    return 1


def unsupported_entry_points(
    module: ModuleType | None, *, host: bool = False
) -> list[str]:
    """Which of `UNSUPPORTED` this module actually defines.

    `host` is true for the engine that runs the agent on this machine, where
    `check` is supported: the directory the agent worked in is one this process
    can read. Under a container engine it is not, so `check` stays refused.

    Pure, and the whole of the refusal rule: a hook that defines none of them
    runs here unchanged, and one that defines any is refused by name rather than
    by the file existing -- except `check`, which `host` lets through. The old guard refused any skill that shipped a hook
    at all, which grounded a skill whose hook this engine could have run.
    """
    if module is None:
        return []
    refused = tuple(name for name in UNSUPPORTED if not (host and name == "check"))
    return [name for name in refused if callable(getattr(module, name, None))]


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
    """`Task.cleanup` for this skill's hook, or `None` if it defines none of
    `setup`, `teardown` and `check`.

    Returned rather than wrapped in a solver because inspect runs `cleanup` in
    a `finally` under a shielded cancel scope, and a solver would not run at
    all once the agent had raised.

    Returned whenever the skill defines `teardown`, even with no `setup`: the
    scratch directory is created on demand, so `teardown` gets a real one
    either way, and it is removed afterwards rather than left behind.

    Also returned for a hook with `check` and nothing else, where it drops the
    case's `ctx` and its recorded run; and for a hook with `setup` and no
    `teardown`, where it only removes the directory. `setup` is handed a real
    path now, so something has to delete it; without this a run of N cases left
    N temp directories on the runner, which on a shared one is a leak that
    outlives the job.
    """
    if module is None:
        return None
    teardown = getattr(module, "teardown", None)
    if not any(
        callable(getattr(module, name, None)) for name in ("setup", "teardown", "check")
    ):
        return None

    async def _cleanup(state) -> None:
        try:
            if callable(teardown):
                teardown(case_workspace(), _case_for(state, cases), _ctx_for(state))
        finally:
            _discard_workspace()
            _discard_ctx(state)
            _runs.pop(_key(state), None)

    return _cleanup
