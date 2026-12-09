# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""One skill's three tiers, on one page, from the JSON already on disk.

A skill author who wants to know what is wrong with their skill reads terminal
output, or downloads a run artifact and reads the JSON by hand. The JSON is
not the problem: it carries far more than anything displays. Routing's alone
holds a confusion matrix, per-skill precision and recall,
``lost_to_other_skill`` and ``fired_when_not_expected``, and
``routing.render_markdown`` shows none of it.

So this renders, and does not run. ``skillgauge report`` reads run JSON and
writes HTML, which keeps rendering a pure function of the data: a report can
be rebuilt from a run that happened last month, on a laptop with no API key,
and the page is the same page. Nothing here spends a token or touches a model.

Three things this module is careful about:

**A tier that did not run is said out loud.** The three statuses a tier can
have are not pass, fail, and nothing: they are pass, fail, and *absent*, and
absent splits again into :data:`NO_RUN`, :data:`NOT_IN_RUN` and
:data:`ERRORED`. A page that silently omits a tier reads exactly like a page
whose tier passed, which is the one way a green report can lie. Every absence
carries the sentence that says which kind it is and what would fix it.

**The data is in the markup.** The page is finished HTML, not a JSON blob and
a renderer: no page here is one stripped ``<script>`` away from blank. That
also means the output can be asserted on from a unit test, which is why the
tests in ``tests/test_skillgauge.py`` read the HTML rather than a browser.

**No dependency, no network.** The stylesheet is package data read at render
time and inlined; the script is a couple of dozen lines for folding and tab
selection, and the page is complete without it.
"""

from __future__ import annotations

import html
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

# What `staleness` calls a check that forbids something. Named here because
# the roll-up in `guards_with` answers for the whole installed side, and the
# per-attempt copy of the same guard in `checks_with` does not.
GUARD_KIND = "unexpected_behavior"

STRUCTURAL = "structural"
ROUTING = "routing"
BEHAVIORAL = "behavioral"

#: The tiers, in the order they run and the order the page shows them.
TIERS = (STRUCTURAL, ROUTING, BEHAVIORAL)

TITLES = {STRUCTURAL: "Structural", ROUTING: "Routing", BEHAVIORAL: "Behavioral"}

# What each tier costs to obtain, which is the thing an author weighs when
# deciding whether an absence is worth fixing today.
KINDS = {STRUCTURAL: "Static", ROUTING: "Graded", BEHAVIORAL: "Graded"}

WHAT = {
    STRUCTURAL: "every check the format and this repo's policy ask of a skill",
    ROUTING: "whether this skill fires when it should, and stays quiet when it should not",
    BEHAVIORAL: "what the skill does once it has fired",
}

# How to get the tier that is missing. Printed beside an absence, because an
# absence a reader cannot act on is just a blank.
COMMANDS = {
    STRUCTURAL: "skillgauge structural",
    ROUTING: "skillgauge routing --skill {skill}",
    BEHAVIORAL: "skillgauge behavioral --skill {skill}",
}

# Why a tier has nothing to show. Three reasons, rendered three ways: an
# author who never ran it, an author whose run passed this skill by, and an
# author whose run reached the skill and could not measure it are three
# different situations, and only the first is fixed by running the command.
NO_RUN = "no_run"
NOT_IN_RUN = "not_in_run"
ERRORED = "errored"

# What a finding cost the run. Deliberately not a severity: skillgauge is a
# gate, a check passes or it does not, and a scale invites arguing about the
# threshold instead of fixing the finding. These three say what happened --
# it stopped everything, it failed, or nobody asked -- and sort on that.
BLOCKED = "blocked"
FAILED = "failed"
UNMEASURED = "unmeasured"

RANK = {BLOCKED: 0, FAILED: 1, UNMEASURED: 2}
WORD = {BLOCKED: "BLOCKED", FAILED: "FAILED", UNMEASURED: "NOT MEASURED"}
KLASS = {BLOCKED: "fail", FAILED: "fail", UNMEASURED: "skip"}

PASS, FAIL, SKIP = "pass", "fail", "skip"

_STAMP = re.compile(r"(\d{8})-(\d{6})")


@dataclass
class Finding:
    """One thing worth reading, with what it cost the run."""

    rank: str
    tier: str
    title: str
    detail: str
    where: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.where)


@dataclass
class Tier:
    """One tier's answer about one skill, ready to render.

    ``absent`` is the field the whole page turns on. Empty means the tier
    measured this skill and the numbers below it mean something; set, it names
    which kind of absence this is and ``detail`` says it in a sentence.
    """

    name: str
    source: str = ""
    when: str = ""
    summary: dict = field(default_factory=dict)
    absent: str = ""
    detail: str = ""
    cases: list = field(default_factory=list)
    stats: list = field(default_factory=list)
    kpis: list = field(default_factory=list)
    body: str = ""
    verdict: str = ""
    klass: str = SKIP
    prov: str = ""

    @property
    def measured(self) -> bool:
        return not self.absent


def identify(summary: object) -> str | None:
    """Which tier wrote this JSON, read off the shape of the summary.

    By shape rather than by filename, because ``--output`` lets a run be
    written anywhere under any name, and a report built from the wrong tier's
    numbers is worse than one that declines to guess.
    """
    if not isinstance(summary, dict):
        return None
    if "by_check" in summary:
        return STRUCTURAL
    if "confusion" in summary:
        return ROUTING
    totals = summary.get("totals") or {}
    if not isinstance(totals, dict):
        return None
    if "checks" in totals:
        return BEHAVIORAL
    # A staleness run: the same cases graded with the skill and without it.
    # Its installed arm *is* a behavioral run, with a baseline beside it, so
    # it answers for the behavioral tier and carries one extra verdict.
    #
    # Keyed off `totals`, which `staleness.summarize` always fills, rather
    # than off a field on a case: a run of nothing still has to be
    # recognisable as the run it was.
    if "discriminating" in totals or "guard_checks" in totals:
        return BEHAVIORAL
    return None


def load(path: Path) -> dict | None:
    """Read one run file, or ``None`` if it is not one."""
    try:
        summary = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return summary if isinstance(summary, dict) else None


def collect(paths: list[Path]) -> dict[str, tuple[Path, dict]]:
    """The newest run of each tier among ``paths``.

    Newest by the stamp in the filename where there is one, and by mtime
    otherwise: a run written with ``--output`` keeps whatever name it was
    given, and copying a file forward should not make it the latest word.
    """
    best: dict[str, tuple[str, Path, dict]] = {}
    for path in paths:
        summary = load(path)
        tier = identify(summary)
        if tier is None or summary is None:
            continue
        key = _age(path)
        if tier not in best or key > best[tier][0]:
            best[tier] = (key, path, summary)
    return {tier: (path, summary) for tier, (_, path, summary) in best.items()}


def discover(runs_dir: Path) -> list[Path]:
    """Every run file under ``runs_dir``, newest first."""
    directory = Path(runs_dir)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.json"), key=_age, reverse=True)


def _moment(path: Path) -> time.struct_time | None:
    """When this run happened: its stamp where it has one, else its mtime.

    A filename can carry digits in that shape and still name no date --
    ``…-20261345-996000.json`` matches and is not a time -- so the parse is
    allowed to fail back to the mtime rather than ending the command in a
    traceback from `strptime`.
    """
    stamp = _STAMP.search(Path(path).name)
    if stamp:
        try:
            return time.strptime(stamp.group(1) + stamp.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    try:
        return time.localtime(Path(path).stat().st_mtime)
    except OSError:
        return None


def _age(path: Path) -> str:
    """A sort key where every run is compared on the same scale.

    One key for both kinds. Ranking stamped files above unstamped ones, as
    an earlier cut did, made *having* a stamp beat being recent: a run from
    2020 named by the convention outranked one written seconds ago under
    ``--output``, in a directory where mixing the two is the normal case.
    """
    moment = _moment(path)
    return time.strftime("%Y%m%d%H%M%S", moment) if moment else ""


def _when(path: Path) -> str:
    moment = _moment(path)
    return time.strftime("%d %b %Y, %H:%M", moment) if moment else ""


def skills_in(runs: dict[str, tuple[Path, dict]]) -> list[str]:
    """Every skill these runs have anything to say about.

    What ``report`` writes a page for when nobody named a skill. Drawn from
    the runs rather than from the repo on purpose: a page can be built from
    an artifact downloaded on a machine that has no skills checked out.
    """
    names: set[str] = set()
    for tier, (_, summary) in runs.items():
        # `per_skill` gets the same filter the case fields get. An empty key
        # in one of them wrote a file called `.html`, hidden, and reported
        # success -- these names come out of JSON that may not be ours.
        names |= {
            key
            for key in (summary.get("per_skill") or {})
            if isinstance(key, str) and key.strip()
        }
        for case in summary.get("cases") or []:
            if not isinstance(case, dict):
                continue
            for key in ("skill", "expect", "observed"):
                value = case.get(key)
                if isinstance(value, str) and value.strip() and not value.startswith("other:"):
                    names.add(value)
    return sorted(names)


# ---------------------------------------------------------------------------
# One tier's answer about one skill
# ---------------------------------------------------------------------------


def tier_for(name: str, runs: dict[str, tuple[Path, dict]], skill: str) -> Tier:
    """Narrow one tier's run to one skill, or say why it cannot be."""
    if name not in runs:
        return Tier(
            name=name,
            absent=NO_RUN,
            verdict="NOT RUN",
            detail=(
                f"No {name} run was found. `{COMMANDS[name].format(skill=skill)}` "
                "writes one, and this page renders it without running anything again."
            ),
        )
    path, summary = runs[name]
    tier = Tier(
        name=name,
        source=Path(path).name,
        when=_when(Path(path)),
        summary=summary,
    )
    builder = {STRUCTURAL: _structural, ROUTING: _routing, BEHAVIORAL: _behavioral}[name]
    builder(tier, skill)
    return tier


def _absent(tier: Tier, why: str, detail: str) -> None:
    tier.absent = why
    tier.detail = detail
    tier.verdict = "NOT MEASURED" if why == ERRORED else "NOT IN RUN"
    tier.klass = SKIP


def _structural(tier: Tier, skill: str) -> None:
    records = [r for r in tier.summary.get("cases") or [] if isinstance(r, dict)]
    mine = [r for r in records if r.get("skill") == skill]
    # Repo-wide checks are nobody's and everybody's: `dataset.case_ids_unique`
    # is asked once of the repository, and a skill's page that dropped it
    # would be missing a check that can fail the skill's own merge.
    repo = [r for r in records if r.get("skill") is None]
    tier.cases = mine + repo

    if not mine and not repo:
        _absent(
            tier,
            NOT_IN_RUN,
            f"`{tier.source}` is a structural run, but it recorded nothing about "
            f"`{skill}` -- neither the skill's own checks nor the repo's.",
        )
        return
    if not mine:
        _absent(
            tier,
            NOT_IN_RUN,
            f"`{tier.source}` checked the repository but no skill called `{skill}`. "
            "A run narrowed with `--skill` records only the skills it was given.",
        )
        return

    failed = [r for r in tier.cases if r.get("status") == "failed"]
    incomplete = [r for r in tier.cases if r.get("status") == "incomplete"]
    passed = [r for r in tier.cases if r.get("status") == "passed"]
    tier.klass = FAIL if failed else PASS
    tier.verdict = "FAILED" if failed else "PASSED"
    # Said on the card, not only in the findings table's `where` column. One
    # repo-wide check failing -- a dead link anywhere, two *other* skills
    # colliding on a case id -- turns every skill's page red, and the card is
    # where a reader forms the impression that it was this skill's doing.
    repo_failed = sum(1 for r in failed if r.get("skill") is None)
    # The same split the findings table makes, in the two places that
    # summarise the tier. Counting every `incomplete` as "not requested"
    # here left the card and the tile contradicting the findings below them
    # about a check this run was asked for and could not answer.
    unasked = [r for r in incomplete if _never_asked(r)]
    unanswerable = [r for r in incomplete if not _never_asked(r)]
    if repo_failed:
        whose = f"<b>{len(failed)}</b> failed, {repo_failed} of them the repo's"
    elif unanswerable:
        whose = f"<b>{len(unanswerable)}</b> could not be answered"
    else:
        whose = f"<b>{len(unasked)}</b> not requested"
    tier.stats = [f"<b>{len(passed)}</b> of {len(tier.cases)} checks passed", whose]
    tier.kpis = [
        (
            str(len(tier.cases)),
            f"checks in scope<br>({len(mine)} on the skill, {len(repo)} on the repo)",
            "",
        ),
        (str(len(passed)), "passed", ""),
        (str(len(failed)), "failed", "bad" if failed else ""),
        (str(len(unasked)), "not requested", "warn" if unasked else ""),
        (str(len(unanswerable)), "could not be answered", "warn" if unanswerable else ""),
    ]
    meta = tier.summary.get("meta") or {}
    globs = ", ".join(meta.get("skill_globs") or []) or "the repo default"
    bar = f"{meta.get('min_positive', 0)}/{meta.get('min_negative', 0)}"
    tier.prov = f"{tier.source} · dataset bar {bar} · globs {globs}"
    tier.body = _structural_body(tier)


def _routing(tier: Tier, skill: str) -> None:
    cases = [
        c
        for c in tier.summary.get("cases") or []
        if isinstance(c, dict) and skill in (c.get("expect"), c.get("observed"))
    ]
    tier.cases = cases
    stats = (tier.summary.get("per_skill") or {}).get(skill)
    room = (tier.summary.get("meta") or {}).get("skills") or []

    if stats is None and not cases:
        _absent(
            tier,
            NOT_IN_RUN,
            f"`{tier.source}` graded {len(tier.summary.get('cases') or [])} prompts, and "
            f"`{skill}` was not in the room for any of them. Nothing here is evidence "
            f"about it either way.",
        )
        return
    stats = stats or {}

    graded = [c for c in cases if c.get("verdict") != "error"]
    if cases and not graded:
        _absent(
            tier,
            ERRORED,
            f"All {len(cases)} prompts touching `{skill}` errored, so the run measured "
            "the provider rather than the skill.",
        )
        return

    expected = _count(stats.get("expected"))
    correct = _count(stats.get("correct"))
    false_fires = _count(stats.get("fired_when_not_expected"))
    recall = stats.get("recall")
    # Expecting nothing is not passing. A skill nobody wrote a positive case
    # for scores 0/0, and reporting that as PASSED is the report telling an
    # author their coverage is fine when there is none.
    #
    # A false fire still fails it, though. Recall and precision are measured
    # by different cases: nobody wrote a prompt this skill owns, so recall is
    # unknown, but it answered somebody else's prompt and that was observed.
    # Calling the tier NOT MEASURED with a false fire in it would contradict
    # the finding table two sections below.
    if expected == 0 and false_fires:
        tier.klass = FAIL
        tier.verdict = "FAILED"
    elif expected == 0:
        tier.klass = SKIP
        tier.verdict = "NOT MEASURED"
    else:
        tier.klass = PASS if correct == expected and not false_fires else FAIL
        tier.verdict = "PASSED" if tier.klass == PASS else "FAILED"
    tier.stats = [
        (
            "<b>0</b> of its own prompts graded"
            if expected == 0
            else f"<b>{correct}</b> of {expected} own prompts correct"
        ),
        f"<b>{false_fires}</b> false fire{'' if false_fires == 1 else 's'}",
    ]
    tier.kpis = [
        (str(expected), "own prompts graded", "warn" if expected == 0 else ""),
        ("n/a" if recall is None else str(recall), "recall", ""),
        (str(false_fires), "fired when not wanted", "bad" if false_fires else ""),
        (str(_count((tier.summary.get("totals") or {}).get("cases"))),
         "prompts in the run", ""),
    ]
    meta = tier.summary.get("meta") or {}
    model = meta.get("model") or "unrecorded model"
    effort = f" effort {meta['effort']}" if meta.get("effort") else ""
    tier.prov = f"{tier.source} · {model}{effort} · room: {', '.join(room) or 'unrecorded'}"
    tier.body = _routing_body(tier, skill, expected, room)


def _staleness_checks(case: dict) -> list[dict]:
    """The installed side's checks, with the whole-side guard verdict winning.

    `checks_with` is one attempt's evidence -- `staleness._decisive` picks it
    on the positive claims, knowing nothing about guards -- and it already
    carries that attempt's guard rows. `guards_with` is the separate roll-up
    over every attempt, failed if *any* of them broke the guard. Appending
    one to the other showed each guard twice, and with ``--attempts`` above
    one the two rows could disagree: the same expectation rendered as held on
    the decisive attempt and broken on another, with nothing to say which
    answered for the side. The roll-up is the one that does.
    """
    guards = {g.get("expectation"): g for g in case.get("guards_with") or []}
    # What to show for a guard the roll-up does not cover, which happens when
    # every attempt with the skill errored. Collapsing those by text has to
    # keep the *worst* copy, the way `staleness._worst_guards` does: keeping
    # whichever came first in the list is the same "dropped behind a passing
    # twin" fault the positive claims are protected from below,
    # decided by nothing but list order.
    fallback: dict = {}
    for check in case.get("checks_with") or []:
        if check.get("kind") != GUARD_KIND:
            continue
        key = check.get("expectation")
        prior = fallback.get(key)
        if prior is None or (prior.get("passed") and not check.get("passed")):
            fallback[key] = check

    rows: list[dict] = []
    seen: set = set()
    for check in case.get("checks_with") or []:
        if check.get("kind") != GUARD_KIND:
            # Positive claims are kept as they came, every one of them. Two
            # can carry the same text -- the dataset schema does not forbid
            # it, and the judge grades each statement separately -- so
            # collapsing them by text can drop a failing claim behind a
            # passing twin.
            rows.append(check)
            continue
        key = check.get("expectation")
        if key in seen:
            continue
        seen.add(key)
        rows.append(guards[key] if key in guards else fallback[key])
    for key, guard in guards.items():
        if key not in seen:
            rows.append(guard)
    return rows


def _from_staleness(case: dict) -> dict:
    """One `staleness.Comparison`, read as the behavioral case inside it.

    A staleness run grades every case twice. The installed side is a
    behavioral run, and the baseline is the extra thing it knows. So the page
    reads the installed side as the tier, and keeps `verdict` for the one
    claim a behavioral run cannot make: whether the outcome needed the skill.

    What the field names do not tell you, and what reading them as the
    behavioral ones got wrong three times over:

    * ``passes_with`` is **not** this case's pass. `staleness._met` counts
      positive claims and excludes guards on purpose, because a guard that
      holds either way is not evidence about the skill. A behavioral run
      grades guards like anything else, so a skill that ran the forbidden
      thing scored `passes_with == attempts_with` and rendered as a pass with
      nothing on the page to say otherwise -- and a case that forbids things
      and claims nothing scored 0 however well it did, and rendered FAILED.
      The checks decide it here, the way `engine.behavioral` decides it.

    * ``error`` is **either side's**. `staleness.pair` fills it from the
      first attempt that errored, baseline included, so a baseline that fell
      over reported this skill's case as unmeasured.
    """
    attempts = case.get("attempts_with") or 0
    checks = _staleness_checks(case)
    return {
        "id": case.get("id"),
        "skill": case.get("skill"),
        # The rule `engine.behavioral` applies, over the same rows: graded,
        # something was asserted, and all of it held.
        "passed": bool(attempts) and bool(checks) and all(c.get("passed") for c in checks),
        "checks": checks,
        # The installed side's own silence, not the pair's. A baseline that
        # errored says nothing about whether this skill was measured.
        "error": None if attempts else (case.get("error") or "no graded attempt with the skill"),
        "verdict": case.get("verdict"),
        # Whether the installed side did something the case forbids. Kept on
        # the case because the verdict cannot show it: `staleness.classify`
        # reads positive claims only, so a case whose single difference is a
        # broken guard comes back `no_signal`.
        "broke_guard": any(
            c.get("kind") == GUARD_KIND and not c.get("passed") for c in checks
        ),
        # Deliberately absent. `BehaviorOutcome.degraded` says whether the
        # provider caused the failure; `staleness.Comparison` does not carry
        # it, and `errored_with` counts attempts that errored for any reason
        # -- a failed sandbox build among them. `None` is "nobody recorded
        # it", which is what the page then declines to claim.
        "degraded": None,
    }


def _behavioral(tier: Tier, skill: str) -> None:
    everything = [c for c in tier.summary.get("cases") or [] if isinstance(c, dict)]
    stale = any("checks_with" in c or "passes_with" in c for c in everything)
    if stale:
        everything = [_from_staleness(case) for case in everything]
    # By the name on the case, and by nothing else. Falling back to "every
    # case in the file" when a skill is not among them attributes another
    # skill's results to this one, and the page cannot show the difference.
    cases = [c for c in everything if c.get("skill") == skill]
    tier.cases = cases

    if not cases:
        others = sorted({str(c.get("skill")) for c in everything if c.get("skill")})
        whose = f" It covers {', '.join(others)}." if others else ""
        _absent(
            tier,
            NOT_IN_RUN,
            f"`{tier.source}` ran {len(everything)} case(s), none of them `{skill}`'s."
            f"{whose} A behavioral run installs one skill at a time.",
        )
        return
    errored = [c for c in cases if c.get("error")]
    graded = [c for c in cases if not c.get("error")]
    if not graded:
        known = [c for c in cases if c.get("degraded") is not None]
        degraded = sum(1 for c in known if c.get("degraded"))
        tail = (
            " All of them were the provider's failures, not the skill's."
            if degraded == len(cases)
            else ""
        )
        _absent(
            tier,
            ERRORED,
            f"All {len(cases)} of `{skill}`'s cases errored before they were graded.{tail}",
        )
        return

    passed = [c for c in graded if c.get("passed")]
    checks = [k for c in cases for k in c.get("checks") or []]
    met = [k for k in checks if k.get("passed")]
    # Only a staleness run carries these: a case that passes with the skill
    # and without it is no evidence the skill did the work.
    verdicts = [c.get("verdict") for c in cases if c.get("verdict")]
    earns = sum(1 for c in cases if c.get("verdict") == "earns_it" and c.get("passed"))
    no_signal = [c for c in cases if _no_signal(c)]

    # Graded cases only, the way routing scores its own: a case the provider
    # failed measured nothing, and counting it as a failure of the skill is
    # the error-is-not-a-failure rule broken in the one tier that states it.
    tier.klass = PASS if len(passed) == len(graded) else FAIL
    tier.verdict = "PASSED" if tier.klass == PASS else "FAILED"
    tier.stats = [
        f"<b>{len(passed)}</b> of {len(graded)} graded cases passed",
        (
            f"<b>{earns}</b> of {len(cases)} earned the skill"
            if verdicts
            else f"<b>{len(met)}</b> of {len(checks)} expectations met"
        ),
    ]
    tier.kpis = [
        (str(len(cases)), "cases run", ""),
        (f"{len(passed)}/{len(graded)}", "graded cases passed", ""),
        (f"{len(met)}/{len(checks)}", "expectations met", ""),
        (
            (str(earns) if verdicts else str(len(errored))),
            ("earned the skill" if verdicts else "errored"),
            ("warn" if (no_signal if verdicts else errored) else ""),
        ),
    ]
    meta = tier.summary.get("meta") or {}
    model = meta.get("model") or "unrecorded model"
    engine = meta.get("engine") or meta.get("harness") or "default engine"
    arm = " · the installed arm of a staleness run" if stale else ""
    tier.prov = f"{tier.source} · {model} · {engine}{arm}"
    tier.body = _behavioral_body(tier, no_signal, earns, verdicts)


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------


# How a record that nobody asked for is told apart from one that could not be
# answered. Both are `incomplete` and both can be repo-wide, and they mean
# opposite things: the first is a bar this repo declined to set, the second is
# a bar it set and this run could not measure. `checks.not_requested` is the
# only producer of the first, and this is the sentence it writes;
# `TestACheckNobodyCouldAnswerIsNotACheckNobodyRequired` builds a record
# through it so this cannot drift unnoticed.
NOT_REQUESTED = ": not requested. "


def _never_asked(record: dict) -> bool:
    """Whether this record is `checks.not_requested`'s, rather than a check
    that was asked for and could not be answered."""
    return NOT_REQUESTED in str(record.get("message") or "")


def _no_signal(case: dict) -> bool:
    """A case that came out the same way with the skill and without it.

    One definition, read from both the tier and the findings, which had a
    copy each with the reasoning attached to only one of them. Not the same
    predicate as `flat` below, which asks the opposite about `passed` and
    excludes a broken guard as well; that one is deliberately separate and
    says so where it is built.
    """
    return bool(case.get("verdict") == "no_signal" and case.get("passed"))


def _count(value: object) -> int:
    """A tally a run recorded, as a number.

    The one path where a value out of the JSON is *trusted* rather than
    escaped. Two raw sites: `tier.stats`, which `_card` renders raw so the
    figures can carry their `<b>`, and the sentence `_routing_body` writes
    when recall was never measured. The kpi tile escapes its own number.
    The invariant `_card`'s comment states --
    built out of literals and ints, never out of anything a run wrote -- was
    true of the structural and behavioral tiers, which count their own rows,
    and false of routing, which reads `per_skill` straight out of the file.
    So it is made a number here instead of being hoped to be one.

    `findings()` compares `expected` against 0 as well, and a string loses
    that comparison silently, taking the "no prompt this skill owns was
    graded" row off the page with it.

    A float is not a tally either, and is refused for the same reason. Note
    that `harness.copilot._count` has this name and signature and answers
    differently -- it truncates a float, because a token count may arrive as
    one. The dicts read here carry `recall`, `precision` and `accuracy`
    beside the tallies, and those are floats that belong in `_kpis`, which
    escapes them; putting one through here would silently make it 0.
    """
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _check_name(record: dict) -> str:
    """A check id, saying so when the check was asked of the repo.

    A skill's page carries the repo-wide checks too, because one of them
    failing fails that skill's merge. But `dataset.case_ids_unique` can fail
    over two *other* skills colliding, and a row naming it on this skill's
    page with nothing else said reads as this skill's fault.
    """
    name = str(record.get("check") or "?")
    return name if record.get("skill") else f"{name} (repo-wide)"


def findings(tiers: dict[str, Tier], skill: str) -> list[Finding]:
    """What is worth reading first, ranked by what it cost the run."""
    found: list[Finding] = []
    structural = tiers[STRUCTURAL]
    routing = tiers[ROUTING]
    behavioral = tiers[BEHAVIORAL]

    if structural.measured:
        failed = [r for r in structural.cases if r.get("status") == "failed"]
        if failed:
            # First, and as BLOCKED rather than FAILED: the structural gate
            # runs in front of the paid tiers, so these did not merely fail,
            # they are why there may be nothing else on the page.
            found.append(
                Finding(
                    BLOCKED,
                    TITLES[STRUCTURAL],
                    "Structural checks failed, which stops the runs that cost money",
                    "The gate runs before a token is spent, so anything below may be "
                    "missing because of this rather than on its own account.",
                    [_check_name(r) for r in failed],
                )
            )
        # Two families of `incomplete` that mean opposite things, and used to
        # be reported as one. A repo-wide record (`skill is None`) is a check
        # this repo never asked for; a per-skill one is a check that *is*
        # required and could not be answered, because something earlier in
        # the chain failed. Telling an author that `skill.name_present` "was
        # never a bar to meet" because their frontmatter will not parse is
        # the report excusing the very thing it is there to catch.
        unrequested = [
            r
            for r in structural.cases
            if r.get("status") == "incomplete"
            and _never_asked(r)
            and str(r.get("check", "")).startswith("skill.required_")
        ]
        if unrequested:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[STRUCTURAL],
                    "This repo asks nothing of a skill beyond the format",
                    "No `skill_files` or `skill_sections` policy is set, so these checks "
                    "were never a bar to meet.",
                    [str(r.get("check") or "?") for r in unrequested],
                )
            )
        # Everything else the repo switched off. The first cut of this
        # filter asked for `skill.required_*` and left `skill.body_length`
        # with the limit off, and the dataset checks with the bar off,
        # matching no bucket at all -- so a repo that turned one off got an
        # empty findings table while the evidence fold below still carried
        # the records.
        switched_off = [
            r
            for r in structural.cases
            if r.get("status") == "incomplete"
            and _never_asked(r)
            and not str(r.get("check", "")).startswith("skill.required_")
            and r.get("check") != "reference.external_url"
        ]
        if switched_off:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[STRUCTURAL],
                    "Checks this repo has switched off",
                    "A record of a question nobody asked, which is not the same as an "
                    "answer. Each is a bar this repo chose not to hold its skills to.",
                    [str(r.get("check") or "?") for r in switched_off],
                )
            )
        # Everything else that came back `incomplete`: asked for, and
        # unanswerable. Repo-wide ones land here too -- a dataset file that
        # would not parse leaves `dataset.case_ids_unique` unanswerable for
        # the whole repo, and filing that under "switched off" told the
        # author their broken file was a bar nobody had set.
        unanswerable = [
            r
            for r in structural.cases
            if r.get("status") == "incomplete"
            and not _never_asked(r)
            and r.get("check") != "reference.external_url"
        ]
        if unanswerable:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[STRUCTURAL],
                    "Checks that could not be answered at all",
                    "These were asked for, and something earlier left nothing to check "
                    "them against. Fix what failed above and they become answerable.",
                    [_check_name(r) for r in unanswerable],
                )
            )
        external = [
            r
            for r in structural.cases
            if r.get("check") == "reference.external_url" and r.get("status") == "incomplete"
        ]
        if external:
            # The reason comes off the record rather than being asserted
            # here. Three producers write this one -- nobody asked for
            # `--external`, a URL was withdrawn by `--exclude-url`, or the
            # offline checks failed so the sweep never ran -- and two of them
            # fire *with* `--external` given, where "not asked for" is wrong.
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[STRUCTURAL],
                    "Links to other sites were not fetched",
                    " ".join(str(r.get("message") or "").strip() for r in external)
                    or "Not answered, which is not the same as answered and fine.",
                    [_check_name(r) for r in external],
                )
            )

    if routing.measured:
        stats = (routing.summary.get("per_skill") or {}).get(skill) or {}
        expected_for = _count(stats.get("expected"))
        # Graded only. An errored outcome has `observed is None` exactly like
        # a prompt the skill ignored, and `routing.summarize` leaves it out of
        # `per_skill` -- so reading one as a miss puts a FAILED row under a
        # tier card that scored the run without it.
        graded = [c for c in routing.cases if c.get("verdict") != "error"]
        errored = [c for c in routing.cases if c.get("verdict") == "error"]
        false_fires = [
            c for c in graded if c.get("observed") == skill and c.get("expect") != skill
        ]
        if false_fires:
            found.append(
                Finding(
                    FAILED,
                    TITLES[ROUTING],
                    "Fired on a prompt it does not own",
                    "Every false fire is a prompt some other skill should have had, or "
                    "that nothing should have answered.",
                    [str(c.get("id") or "?") for c in false_fires],
                )
            )
        missed = [c for c in graded if c.get("expect") == skill and c.get("observed") is None]
        if missed:
            found.append(
                Finding(
                    FAILED,
                    TITLES[ROUTING],
                    "Did not fire on a prompt it owns",
                    "The skill was installed and the prompt was its own; nothing "
                    "activated.",
                    [str(c.get("id") or "?") for c in missed],
                )
            )
        if errored:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[ROUTING],
                    "Prompt errored before the router answered",
                    "An error is not a miss: nobody found out what this skill would "
                    "have done with these.",
                    [str(c.get("id") or "?") for c in errored],
                )
            )
        lost = [
            c
            for c in graded
            if c.get("expect") == skill
            and c.get("observed") is not None
            and c.get("observed") != skill
        ]
        if lost:
            found.append(
                Finding(
                    FAILED,
                    TITLES[ROUTING],
                    "Lost its own prompt to another skill",
                    "A description that overlaps a neighbour's costs the prompt to "
                    "whichever one reads as the better match.",
                    [f"{c.get('id')} → {c.get('observed')}" for c in lost],
                )
            )
        if expected_for == 0:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[ROUTING],
                    "No prompt this skill owns was graded",
                    f"{_count((routing.summary.get('totals') or {}).get('cases'))} prompts ran "
                    "and none expected this skill, so recall is unknown rather than good.",
                    [routing.source or "the run"],
                )
            )

    if behavioral.measured:
        # `flat` is reported on its own terms below, and is a subset of
        # these: listing it in both put the same case id under a FAILED row
        # and an UNMEASURED one, which no other bucket on this page does.
        # "Neither side managed it" is only true when the failure is a
        # positive claim both sides missed. A case that failed because the
        # skill ran the forbidden thing did not come out the same way -- the
        # baseline may have behaved perfectly -- and belongs under the row
        # that says it failed, whatever the verdict says.
        flat = [
            c
            for c in behavioral.cases
            if c.get("verdict") == "no_signal"
            and not c.get("passed")
            and not c.get("error")
            and not c.get("broke_guard")
        ]
        # One predicate, read twice. Written as two, the bucket and the
        # exclusion drifted apart on the first edit and the same case was
        # reported under both rows again.
        flat_ids = {id(c) for c in flat}
        failed = [
            c
            for c in behavioral.cases
            if not c.get("passed") and not c.get("error") and id(c) not in flat_ids
        ]
        if failed:
            found.append(
                Finding(
                    FAILED,
                    TITLES[BEHAVIORAL],
                    "Case did not meet its expectations",
                    "The skill fired and what it did afterwards was graded against what "
                    "the dataset asked for.",
                    [str(c.get("id") or "?") for c in failed],
                )
            )
        if flat:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[BEHAVIORAL],
                    "Case failed with the skill and without it",
                    "Neither side managed it, so the case says nothing about the skill "
                    "either way: a broken case, or a hard one.",
                    [str(c.get("id") or "?") for c in flat],
                )
            )
        errored = [c for c in behavioral.cases if c.get("error")]
        if errored:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[BEHAVIORAL],
                    "Case errored before it was graded",
                    "An error is not a failure: nobody measured the skill on these.",
                    [str(c.get("id") or "?") for c in errored],
                )
            )
        # Gated on the case having passed, by `_no_signal`. The verdict only
        # says the two sides agreed, and they agree when both of them failed
        # too -- for which "passes with the skill and without it" is the
        # opposite of what happened, printed beside the row saying it failed.
        no_signal = [c for c in behavioral.cases if _no_signal(c)]
        if no_signal:
            found.append(
                Finding(
                    UNMEASURED,
                    TITLES[BEHAVIORAL],
                    "Case passes with the skill and without it",
                    "The outcome is the same either way, so the case is no evidence that "
                    "the skill did the work.",
                    [str(c.get("id") or "?") for c in no_signal],
                )
            )

    # The absences last in construction and first in nobody's mind: a tier
    # that never ran outranks a cosmetic finding in a tier that did, and
    # sorting by rank puts it where it belongs without special-casing.
    for name in TIERS:
        tier = tiers[name]
        if tier.measured:
            continue
        found.append(
            Finding(
                UNMEASURED,
                TITLES[name],
                f"{TITLES[name]} results are absent, not passing",
                tier.detail,
                [tier.source or COMMANDS[name].format(skill=skill)],
            )
        )

    found.sort(key=lambda f: (RANK[f.rank], -f.count))
    return found


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _chip(klass: str, text: str) -> str:
    return f'<span class="chip {klass}">{_esc(text)}</span>'


def _glyph(ok: bool) -> str:
    # A shape, not a colour: `.g-pass` is a circle and `.g-fail` a square, so
    # the two are still distinguishable to a reader who cannot tell green from
    # red.
    return f'<i class="g g-{PASS if ok else FAIL}" aria-hidden="true"></i>'


def _kpis(kpis: list) -> str:
    # `label` is interpolated raw so a `<br>` can split a long one. Every
    # caller passes a literal from this module; nothing a run wrote may reach
    # it. The number beside it is escaped.
    cells = "".join(
        f'<div class="kpi {klass}"><div class="n">{_esc(number)}</div>'
        f'<div class="k">{label}</div></div>'
        for number, label, klass in kpis
    )
    return f'<div class="kpis">{cells}</div>'


def _fold(uid: str, title: str, inner: str, open_: bool = True) -> str:
    return f"""
      <div class="box">
        <button class="box-head" aria-expanded="{str(open_).lower()}" data-fold="{uid}">
          <span class="caret" aria-hidden="true">&#9660;</span>
          <span class="box-title">{_esc(title)}</span>
        </button>
        <div id="{uid}"{"" if open_ else " hidden"}>{inner}</div>
      </div>"""


def _table(headers: list[str], rows: list[str]) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    return (
        f'<div class="tscroll"><table class="t"><thead><tr>{head}</tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def _check_rows(records: list[dict]) -> str:
    rows = []
    for record in records:
        status = str(record.get("status") or "")
        klass = {"passed": PASS, "failed": FAIL}.get(status, SKIP)
        where = record.get("skill") or "the repo"
        message = record.get("message") or ""
        place = ""
        if record.get("file"):
            line = f":{record['line']}" if record.get("line") else ""
            place = f'<span class="id">{_esc(record["file"])}{_esc(line)}</span>'
        rows.append(
            f'<tr><td class="c-title">{_esc(record.get("check") or "?")}{place}</td>'
            f'<td class="c-nowrap">{_chip(klass, status.upper() or "?")}</td>'
            f'<td class="c-nowrap">{_esc(where)}</td>'
            f"<td>{_esc(message)}</td></tr>"
        )
    return _table(["Check", "Result", "Asked of", "What it says"], rows)


def _structural_body(tier: Tier) -> str:
    unread = [r for r in tier.cases if r.get("status") != "passed"]
    passed = [r for r in tier.cases if r.get("status") == "passed"]
    return (
        _fold("st-open", f"Needs reading · {len(unread)}", _check_rows(unread))
        + _fold("st-passed", f"Passed · {len(passed)}", _check_rows(passed), open_=False)
        + '<p class="note">Collapsed because they passed, not because they were skipped. '
        "Every one is written into the JSON whether a person opens it or not.</p>"
    )


def _routing_body(tier: Tier, skill: str, expected: int, room: list) -> str:
    rows = []
    for case in tier.cases:
        verdict = str(case.get("verdict") or "").replace("_", " ").upper() or "?"
        rows.append(
            f'<tr><td class="c-title">{_esc(case.get("prompt") or "")}'
            f'<span class="id">{_esc(case.get("id") or "?")}</span></td>'
            f'<td class="c-nowrap">{_esc(case.get("expect") or "nothing")}</td>'
            f'<td class="c-nowrap">{_esc(case.get("observed") or "nothing")}</td>'
            f'<td class="c-nowrap">{_chip(_routing_klass(case), verdict)}</td></tr>'
        )
    note = ""
    if expected == 0:
        note = (
            '<p class="note warnline"><b>Recall was never measured.</b> This run graded '
            f"{_count((tier.summary.get('totals') or {}).get('cases'))} prompts across "
            f"{len(room) or '?'} skills and none of them expected <code>{_esc(skill)}</code>. "
            "That is not a pass.</p>"
        )
    return note + _fold(
        "ro-cases",
        f"Prompts touching this skill · {len(tier.cases)}",
        _table(["Prompt", "Expected", "Observed", "Verdict"], rows),
    )


def _routing_klass(case: dict) -> str:
    """Pass, fail, or neither. An error is the third thing."""
    if case.get("verdict") == "error":
        return SKIP
    return PASS if case.get("passed") else FAIL


def _behavioral_body(tier: Tier, no_signal: list, earns: int, verdicts: list) -> str:
    blocks = []
    for case in tier.cases:
        checks = case.get("checks") or []
        met = sum(1 for k in checks if k.get("passed"))
        verdict = str(case.get("verdict") or "").replace("_", " ").upper()
        earned = case.get("verdict") == "earns_it" and case.get("passed")
        chip = _chip(PASS if earned else "plain", verdict) if verdict else ""
        detail = "".join(
            f'<div class="check">{_glyph(bool(check.get("passed")))}<div>'
            f'<div class="check-kind">{_esc(str(check.get("kind") or "").replace("_", " "))}</div>'
            f'<div class="check-exp">{_esc(check.get("expectation") or "")}</div>'
            + (
                f'<div class="check-why">{_esc(check["detail"])}</div>'
                if check.get("detail")
                else ""
            )
            + "</div></div>"
            for check in checks
        )
        if case.get("error"):
            detail += f'<div class="check-why">{_esc(case["error"])}</div>'
        shut = case.get("passed") and case.get("verdict") != "no_signal"
        blocks.append(
            f'<details class="case"{"" if shut else " open"}><summary>'
            f'{_glyph(bool(case.get("passed")))}'
            f'<span class="row-main"><span class="row-id">{_esc(case.get("id") or "?")}</span>'
            f'<span class="row-sub">{met} of {len(checks)} expectations met</span></span>'
            f"{chip}</summary>"
            f'<div class="case-body">{detail}</div></details>'
        )
    note = ""
    if verdicts:
        rest = len(tier.cases) - earns - len(no_signal)
        tail = (
            f" The other {rest} came out some way the comparison cannot credit the skill "
            "for: failed both ways, failed with it and passed without, broke something "
            "the case forbids, or were never graded."
            if rest > 0
            else ""
        )
        note = (
            f'<p class="note">{earns} of {len(tier.cases)} cases passed with the skill and '
            f"failed without it, which is the only evidence the skill did the work. "
            f"{len(no_signal)} passed either way and prove nothing.{tail}</p>"
        )
    return note + _fold("be-cases", f"Cases · {len(tier.cases)}", "".join(blocks))


def _absence_body(tier: Tier, skill: str) -> str:
    command = COMMANDS[tier.name].format(skill=skill)
    return (
        f'<p class="note warnline"><b>{_esc(TITLES[tier.name])} is absent, which is not a '
        f"pass.</b> {_esc(tier.detail)}</p>"
        f'<p class="note">What it would have answered: {_esc(WHAT[tier.name])}. '
        f"To get it: <code>{_esc(command)}</code>, then re-render this page.</p>"
    )


def _card(tier: Tier, selected: bool) -> str:
    # Raw for the same reason: `tier.stats` holds `<b>` around the figures.
    # They are built in `_structural`/`_routing`/`_behavioral` out of
    # literals and ints -- never out of a name or a message a run recorded.
    stats = "".join(f"<span>{stat}</span>" for stat in tier.stats) or (
        f"<span>{_esc(tier.detail[:120])}</span>" if tier.detail else ""
    )
    when = f"{tier.source} · {tier.when}" if tier.source else "no run found"
    # The card has to look like something that can be pressed. `cursor:
    # pointer` on its own is a cue only the mouse gets, and only once it is
    # already on top of the card; this is the line that says so while the
    # pointer is somewhere else, and says which card is the open one.
    go = "Showing below" if selected else "See the evidence"
    return f"""
    <a class="card {tier.klass}" role="tab" id="tab-{tier.name}" href="#panel-{tier.name}"
       aria-controls="panel-{tier.name}" aria-selected="{str(selected).lower()}"
       data-mode="{tier.name}">
      <div class="card-head"><span class="card-label">{_esc(KINDS[tier.name])}</span>
        {_chip(tier.klass, tier.verdict)}</div>
      <div class="card-title">{_esc(TITLES[tier.name])}</div>
      <div class="card-stats">{stats}</div>
      <div class="card-when">{_esc(when)}</div>
      <div class="card-go"><span class="card-go-text">{go}</span>
        <span class="card-go-mark" aria-hidden="true">&#8595;</span></div>
    </a>"""


def _findings_table(found: list[Finding]) -> str:
    rows = []
    for finding in found:
        where = "".join(f"<span>{_esc(w)}</span>" for w in dict.fromkeys(finding.where))
        rows.append(
            f'<tr><td class="c-title">{_esc(finding.title)}'
            f'<span class="sub">{_esc(finding.detail)}</span></td>'
            f'<td class="c-nowrap">{_esc(finding.tier)}</td>'
            f'<td class="c-nowrap">{_chip(KLASS[finding.rank], WORD[finding.rank])}</td>'
            f'<td class="c-mono">{where}</td>'
            f'<td class="c-num"><span class="bubble {KLASS[finding.rank]}">'
            f"{finding.count}</span></td></tr>"
        )
    if not rows:
        rows = [
            '<tr><td colspan="5">Nothing to read: every tier ran, and every check '
            "in them passed.</td></tr>"
        ]
    return _table(["Finding", "Run", "Consequence", "Where", "Occurrences"], rows)


SCRIPT = """
// Progressive only. Every panel is in the markup and visible without this;
// all it adds is one-at-a-time selection and folding.
(function () {
  var panels = Array.prototype.slice.call(document.querySelectorAll(".panel"));
  var cards = Array.prototype.slice.call(document.querySelectorAll(".card"));
  function show(mode) {
    panels.forEach(function (p) { p.hidden = p.dataset.mode !== mode; });
    cards.forEach(function (c) {
      c.setAttribute("aria-selected", String(c.dataset.mode === mode));
    });
  }
  cards.forEach(function (card) {
    card.addEventListener("click", function (event) {
      event.preventDefault();
      show(card.dataset.mode);
    });
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-fold]");
    if (!button) return;
    var open = button.getAttribute("aria-expanded") === "true";
    button.setAttribute("aria-expanded", String(!open));
    document.getElementById(button.dataset.fold).hidden = open;
  });
  if (cards.length) show(cards[0].dataset.mode);
})();
"""


def stylesheet() -> str:
    """The CSS inlined into every page, read from package data."""
    return (Path(__file__).parent / "data" / "report.css").read_text(encoding="utf-8")


def render(skill: str, tiers: dict[str, Tier], repo: str = "") -> str:
    """The whole page, as one self-contained string."""
    found = findings(tiers, skill)
    measured = [t for t in tiers.values() if t.measured]
    failing = [t for t in tiers.values() if t.klass == FAIL]
    # PASSED is the claim that has to be earned: every tier ran, and every one
    # of them came out green. A tier that ran but measured nothing -- routing
    # with no prompt of its own -- leaves the page INCOMPLETE, because the
    # alternative is a report that says PASSED over a card saying NOT
    # MEASURED.
    if failing:
        overall, overall_klass = "FAILED", FAIL
    elif len(measured) == len(TIERS) and all(t.klass == PASS for t in tiers.values()):
        overall, overall_klass = "PASSED", PASS
    else:
        overall, overall_klass = "INCOMPLETE", SKIP

    counts = []
    for name in TIERS:
        tier = tiers[name]
        one, many = {
            STRUCTURAL: ("structural check", "structural checks"),
            ROUTING: ("routing prompt", "routing prompts"),
        }.get(name, ("behavioral case", "behavioral cases"))
        if not tier.measured:
            counts.append(f"no {many}")
        else:
            counts.append(f"{len(tier.cases)} {one if len(tier.cases) == 1 else many}")

    # The counter reads as a sentence in the header rather than as a chip of
    # its own: the three cards below say the same thing at a glance, and a
    # second verdict beside the first one only asks a reader which to believe.
    #
    # "Measured" has to mean what the cards mean by it. A tier can run and
    # still measure nothing -- routing that graded no prompt this skill owns
    # -- and counting that one as measured put "All three tiers measured" in
    # the header over a card reading NOT MEASURED.
    absent = [TITLES[n].lower() for n in TIERS if not tiers[n].measured]
    blank = [TITLES[n].lower() for n in TIERS if tiers[n].measured and tiers[n].klass == SKIP]
    if not absent and not blank:
        tally = "All three tiers measured"
    else:
        said = []
        if absent:
            said.append(f"{' and '.join(absent)} absent")
        if blank:
            said.append(f"{' and '.join(blank)} ran but measured nothing")
        tally = (
            f"{len(TIERS) - len(absent) - len(blank)} of {len(TIERS)} tiers measured, "
            + ", ".join(said)
        )

    cards = "".join(_card(tiers[name], i == 0) for i, name in enumerate(TIERS))
    panels = ""
    for name in TIERS:
        tier = tiers[name]
        inner = tier.body if tier.measured else _absence_body(tier, skill)
        prov = f'<p class="prov">{_esc(tier.prov)}</p>' if tier.prov else ""
        kpis = _kpis(tier.kpis) if tier.kpis else ""
        panels += (
            f'<section class="panel" id="panel-{name}" data-mode="{name}" role="tabpanel"'
            f' aria-labelledby="tab-{name}" tabindex="-1">'
            f'<div class="panel-head"><p class="panel-kicker">Evidence</p>'
            f'<h2 class="panel-title">{_esc(TITLES[name])}</h2></div>'
            f"{prov}{kpis}{inner}</section>"
        )

    occurrences = sum(f.count for f in found)
    # The repo alone. A breadcrumb that ends in the name of the heading
    # underneath it is the name said twice, which is what the header was
    # doing three times over before the skill row went.
    crumb = f'<p class="crumb">{_esc(repo)}</p>' if repo else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Skill Report: {_esc(skill)}</title>
<style>
{stylesheet()}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero surface">
    {crumb}
    <div class="hero-top">
      <h1><code>{_esc(skill)}</code></h1>
      {_chip(overall_klass, overall)}
    </div>
    <p class="lede">Structural gates the two tiers that cost money, routing asks whether
    this skill fires when it should, behavioral what it does once it has. A tier that did
    not run says so here rather than going quiet.</p>
    <p class="tally">{_esc(tally)} &middot; {_esc(" · ".join(counts))}</p>
  </header>

  <section aria-label="Run modes">
    <div class="cards" role="tablist">{cards}</div>
  </section>

  {panels}

  <section class="box" aria-label="Findings">
    <button class="box-head" aria-expanded="true" data-fold="find-body">
      <span class="caret" aria-hidden="true">&#9660;</span>
      <span class="box-title">Findings · {len(found)}, most consequential first</span>
    </button>
    <div id="find-body">
      {_findings_table(found)}
      <p class="box-note">{len(found)} finding(s) across {occurrences} occurrence(s),
      ranked by what each cost the run &mdash; whether it stopped everything, whether it
      failed, or whether nobody asked. <b>Nothing here carries a severity</b>: a check
      passes or it does not, and a scale would invite arguing about the threshold instead
      of fixing the finding.</p>
    </div>
  </section>
</div>
<script>{SCRIPT}</script>
</body>
</html>
"""


def build(skill: str, runs: dict[str, tuple[Path, dict]], repo: str = "") -> str:
    """One skill's page, from whichever runs were found."""
    tiers = {name: tier_for(name, runs, skill) for name in TIERS}
    return render(skill, tiers, repo=repo)
