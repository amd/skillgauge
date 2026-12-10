# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""Behavioral evals: once the skill has fired, does it do the job?

One skill is installed, one prompt runs to completion, and what the agent
actually did is graded against the case's ``expected_behavior`` /
``unexpected_behavior`` / ``logs_contain`` / ``files_exist``. Only evaluations
that assert something beyond the routing decision run here; the trigger
decision itself belongs to ``routing``, which installs several skills at once.

The CLI lives in ``skillgauge/cli.py``; this module is the engine.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class BehaviorOutcome:
    """One behavioral case: what was asserted and what happened."""

    id: str
    skill: str
    prompt: str
    passed: bool
    elapsed_s: float
    checks: list[dict] = field(default_factory=list)
    error: str | None = None
    # The skill the agent actually reached for, if any. A behavioral run
    # installs a skill but cannot make the agent use it, and until this was
    # recorded a case that passed was credited to a skill that may never have
    # fired. `skillgauge staleness` is what the distinction is for: "installed
    # and the outcome differed" is a weaker claim than "the skill fired and the
    # outcome differed", and only the second is evidence about the skill.
    activated: str | None = None
    # Why this run was not the room it claimed to be: another skill fired, or
    # the agent read the skill's own source off disk. Harmless noise in a
    # behavioral run, which grades what the agent produced. Fatal to a
    # staleness baseline, whose whole claim is that nothing was available.
    contaminated: str | None = None
    # Set when the failure was the model provider's rather than the skill's.
    # A behavioral case that failed on a gateway 504 is a skill nobody
    # measured, and reporting it beside one that genuinely failed its
    # expectations invites exactly the wrong conclusion.
    degraded: bool = False
    # Which run of this case this is, where `skillgauge staleness --attempts`
    # asked for more than one. Always 1 elsewhere. It exists so two answers to
    # the same case can be told apart: `staleness` groups a side's attempts by
    # case id, and the guard that refuses a case two logs both claim to answer
    # has to know a repeat from a collision.
    attempt: int = 1


# --------------------------------------------------------------------------
# Hooks: the escape hatch for setup a JSON file cannot express.
# --------------------------------------------------------------------------




def expand(text: str, ctx: dict) -> str:
    """Substitute ``{name}`` placeholders from `ctx`.

    Plain replacement rather than ``str.format`` because prompts routinely
    contain literal braces (JSON snippets, regex quantifiers) that would
    otherwise raise or be swallowed.
    """
    for key, value in ctx.items():
        text = text.replace("{" + key + "}", str(value))
    return text


# --------------------------------------------------------------------------
# Running and grading
# --------------------------------------------------------------------------






def _single(outcomes: list[BehaviorOutcome]) -> bool:
    """Whether every case here was attempted exactly once.

    The question `passed` is only answerable on. One attempt per case is one
    sample, and a sample either met the case's claims or did not. Several
    attempts raise a question this run does not answer -- is two of three a
    pass? -- so the number is reported and the verdict is left out rather
    than decided by whichever comparison happens to be in the caller.
    """
    seen: set = set()
    for outcome in outcomes:
        key = (outcome.skill, outcome.id)
        if key in seen:
            return False
        seen.add(key)
    return True


def summarize(outcomes: list[BehaviorOutcome], meta: dict) -> dict:
    """What a behavioral run leaves behind.

    `cases` counts the cases; `attempts` counts the runs of them. They are
    equal unless `--attempts` asked for repeats, and keeping them apart is
    the point of this shape: counting one case run three times as three
    cases is how a repeated run reads as a bigger suite that mostly passed.
    """
    single = _single(outcomes)
    per_skill: dict[str, dict] = {}
    for skill in sorted({o.skill for o in outcomes}):
        subset = [o for o in outcomes if o.skill == skill]
        per_skill[skill] = {
            "cases": len({o.id for o in subset}),
            "attempts": len(subset),
            "attempts_passed": sum(1 for o in subset if o.passed),
            "checks": sum(len(o.checks) for o in subset),
            "checks_passed": sum(1 for o in subset for c in o.checks if c["passed"]),
        }
        if single:
            per_skill[skill]["passed"] = sum(1 for o in subset if o.passed)

    # One row per case, in the order the cases were first attempted, saying
    # how many of its attempts passed. This is the whole of what repeats
    # report: a count, with nothing concluded from it.
    per_case: dict[str, dict] = {}
    for outcome in outcomes:
        row = per_case.setdefault(
            outcome.id, {"skill": outcome.skill, "attempts": 0, "passed": 0, "errors": 0}
        )
        row["attempts"] += 1
        row["passed"] += 1 if outcome.passed else 0
        row["errors"] += 1 if outcome.error else 0

    totals = {
        "cases": len(per_case),
        "attempts": len(outcomes),
        "attempts_passed": sum(1 for o in outcomes if o.passed),
        "checks": sum(len(o.checks) for o in outcomes),
        "checks_passed": sum(1 for o in outcomes for c in o.checks if c["passed"]),
        "errors": sum(1 for o in outcomes if o.error),
        # Of those errors, the ones the provider caused. A behavioral run
        # with these in it has not measured the skills it names.
        "degraded": sum(1 for o in outcomes if o.degraded),
    }
    if single:
        # Kept where it has always been, and meaning what it has always
        # meant, so a run without repeats reports exactly as it did before
        # they existed -- and so nothing downstream can read a verdict off a
        # run that did not reach one.
        totals["passed"] = sum(1 for o in outcomes if o.passed)

    return {
        "meta": meta,
        "totals": totals,
        "per_skill": per_skill,
        "per_case": per_case,
        "cases": [asdict(o) for o in outcomes],
    }




def _isolation_note(meta: dict) -> str:
    """One line saying whether the agent was contained while it worked.

    Behavioral runs the agent to completion with permissions bypassed, so
    whether it was isolated changes what the numbers cost to obtain. A report
    that omits it reads as though it were, and the answer differs per platform:
    the Windows legs have no sandbox available at all.
    """
    where = meta.get("sandbox")
    if where is None:
        return ""
    if meta.get("sandbox_isolated"):
        return f"Cases ran isolated, in `{where}`."
    return (
        f"**Cases ran unsandboxed** (`{where}`): the agent worked directly in "
        "the harness's own filesystem, with permissions bypassed."
    )


def render_markdown(summary: dict) -> str:
    totals = summary["totals"]
    meta = summary["meta"]
    repeated = "passed" not in totals
    if repeated:
        # No headline verdict, because this run did not reach one. The
        # sentence says what was run and what came back, and the table
        # below says it case by case.
        headline = (
            f"**{totals['attempts_passed']}/{totals['attempts']} attempts passed** "
            f"across {totals['cases']} case(s) "
            f"({totals['checks_passed']}/{totals['checks']} individual expectations) "
            f"on `{meta['model']}` (effort `{meta['effort']}`)."
        )
    else:
        headline = (
            f"**{totals['passed']}/{totals['cases']} cases passed** "
            f"({totals['checks_passed']}/{totals['checks']} individual expectations) "
            f"on `{meta['model']}` (effort `{meta['effort']}`)."
        )
    lines = [
        "## Skill behavioral",
        "",
        headline,
        "",
        _isolation_note(meta),
        "",
    ]
    if repeated:
        lines += [
            "Each case was run more than once. How many of its attempts passed is "
            "reported below and nothing is concluded from it: this command does not "
            "decide whether two of three is a pass, and does not gate on a repeated "
            "run.",
            "",
            "| Case | Skill | Attempts | Passed | Errored |",
            "| --- | --- | --- | --- | --- |",
        ]
        for case_id, row in summary["per_case"].items():
            lines.append(
                f"| `{case_id}` | `{row['skill']}` | {row['attempts']} | "
                f"{row['passed']} | {row['errors']} |"
            )
        lines += ["", "| Skill | Cases | Attempts | Passed | Expectations | Met |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for skill, stats in summary["per_skill"].items():
            lines.append(
                f"| `{skill}` | {stats['cases']} | {stats['attempts']} | "
                f"{stats['attempts_passed']} | {stats['checks']} | "
                f"{stats['checks_passed']} |"
            )
    else:
        lines += ["| Skill | Cases | Passed | Expectations | Met |",
                  "| --- | --- | --- | --- | --- |"]
        for skill, stats in summary["per_skill"].items():
            lines.append(
                f"| `{skill}` | {stats['cases']} | {stats['passed']} | "
                f"{stats['checks']} | {stats['checks_passed']} |"
            )

    failures = [c for c in summary["cases"] if not c["passed"]]
    lines += ["", "### Unmet expectations", ""]
    if not failures:
        lines.append("None. Every behavioral case met every expectation.")
    else:
        lines += ["| Case | Kind | Expectation | Detail |", "| --- | --- | --- | --- |"]
        for case in failures:
            if case["error"]:
                detail = case["error"].replace("|", "\\|").replace("\n", " ")
                lines.append(f"| `{case['id']}` | error | (run failed) | {detail[:160]} |")
            for check in case["checks"]:
                if check["passed"]:
                    continue
                expectation = check["expectation"].replace("|", "\\|")
                detail = (check["detail"] or "").replace("|", "\\|").replace("\n", " ")
                lines.append(
                    f"| `{case['id']}` | {check['kind']} | {expectation[:120]} | {detail[:160]} |"
                )
    return "\n".join(lines) + "\n"
